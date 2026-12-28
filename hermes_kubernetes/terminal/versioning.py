"""Reconcile native customizations with Git and publish safe changes without discarding work."""

from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

if __name__ == "__main__" and "__file__" in globals():
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import tempfile
import threading
import uuid

ROOT = Path(__file__).resolve().parents[2]
from hermes_kubernetes.operations.protocol import Client, OperationError
from hermes_kubernetes.project.files import allowed, layout, project_edits
from hermes_kubernetes.state.versioning import (
    atomic,
    capture,
    apply,
    check_content,
    check_settings,
    digest,
    dump,
    environment_secrets,
)


class PendingRuntime(ValueError):
    pass


class SocketRuntime:
    def __init__(self, root, socket, bundle=None):
        self.root, self.bundle, self.client = (
            root,
            Path(bundle or root),
            Client(str(socket), timeout=300),
        )

    def run(self, operation, changes=None):
        (self.root / ".local/versioning").mkdir(mode=0o700, parents=True, exist_ok=True)
        if operation == "capture":
            changes = {name: item["sha256"] for name, item in projection(self.root).items()}
        self.client.task("fixture-mkdir", {"path": "state/versioning"})
        # Native state snapshots already exclude *.tmp. A short-lived
        # transport payload must not race the durable-state backup walker.
        request = "state/versioning/request-" + uuid.uuid4().hex + ".tmp"
        with tempfile.NamedTemporaryFile(dir=self.root / ".local/versioning") as pending:
            pending.write(dump(changes))
            pending.flush()
            self.client.upload(pending.name, request, expected="absent")
        stderr = io.BytesIO()
        try:
            return self.client.task("versioning-" + operation, {"request": request}, stderr=stderr)
        except OperationError as error:
            private = self.root / ".local/versioning/runtime-error.log"
            atomic(private, stderr.getvalue())
            raise RuntimeError(
                "Native projection failed; private diagnostics in " + str(private)
            ) from error

    def capture(self):
        from hermes_kubernetes.source.prepare import project_revision
        from hermes_kubernetes.source.upstream import inputs_digest
        from hermes_kubernetes.state.skills import distribution_digest

        provenance = self.client.request("info").get("provenance") or {}
        expected_distribution = distribution_digest(
            self.bundle / "skills", layout(self.bundle)["skills"]
        )
        if (
            provenance.get("source_inputs_sha256") != inputs_digest(self.bundle)
            or provenance.get("distribution_skills_sha256") != expected_distribution
            # The image's own exporter runs now; never pair it with another revision's reconcile.
            or provenance.get("project_revision") != project_revision(self.bundle)
        ):
            raise PendingRuntime("Waiting for the image matching managed skill sources")
        return self.run("capture")

    def apply(self, changes):
        return self.run("apply", changes)


class LocalRuntime:
    """Same reconciliation logic for offline restoration and isolated tests."""

    def __init__(self, home, source=Path("/opt/hermes")):
        self.home, self.source = home, source

    def capture(self):
        return capture(self.home, self.source)

    def apply(self, changes):
        return apply(self.home, changes)


def projection(root):
    result = {}
    directory = root / "customizations"
    if directory.is_symlink():
        raise ValueError("Customization directory cannot be a symlink")
    if directory.is_dir() and (root / ".git").exists():
        return git_projection(root)
    if directory.is_dir():
        for path in sorted(directory.rglob("*")):
            if path.is_symlink():
                raise ValueError("Customization files cannot be symlinks")
            if path.is_file():
                data = path.read_bytes()
                check_content(data)
                result[path.relative_to(root).as_posix()] = {
                    "data": base64.b64encode(data).decode(),
                    "sha256": digest(data),
                    "mode": 0o700 if path.stat().st_mode & 0o111 else 0o600,
                }
    return result


def git_projection(root):
    """Git's parallel stat refresh detects edits; cache validated blob contents.

    Clean paths are identified by index blob, rather than by HEAD alone, so
    fast-forwards, staged edits, deletes and new files are all observed.
    """
    cache_path = root / ".local/versioning/projection-cache.json.gz"
    try:
        previous = json.loads(gzip.decompress(cache_path.read_bytes()))
    except (OSError, ValueError, EOFError):
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    indexed = {}
    for entry in git(root, "ls-files", "--stage", "-z", "--", "customizations").split("\0"):
        if not entry:
            continue
        metadata, name = entry.split("\t", 1)
        mode, blob, stage = metadata.split()
        if stage != "0":
            raise ValueError("Resolve Git index conflicts before projecting customizations")
        if mode not in {"100644", "100755"}:
            raise ValueError("Customization index contains a symlink or submodule")
        indexed[name] = (mode, blob)
    for entry in git(root, "ls-files", "-v", "-z", "--", "customizations").split("\0"):
        if entry and (entry[0].islower() or entry[0] == "S"):
            raise ValueError("Customizations cannot use assume-unchanged or skip-worktree")
    changed = set(git(root, "diff-files", "--name-only", "-z", "--", "customizations").split("\0"))
    untracked = set(
        git(
            root,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            "customizations",
        ).split("\0")
    ) - {""}
    result, cache, read = {}, {}, []

    def blob_id(data, expected=""):
        content = b"blob " + str(len(data)).encode() + b"\0" + data
        hash_function = hashlib.sha256 if len(expected) == 64 else hashlib.sha1
        return hash_function(content).hexdigest()

    for name in sorted(set(indexed) | untracked):
        old = previous.get(name)
        valid = False
        if name not in changed and name in indexed and isinstance(old, dict):
            try:
                data = base64.b64decode(old["item"]["data"], validate=True)
                check_content(data)
                valid = (
                    old["blob"] == indexed[name][1] == blob_id(data, indexed[name][1])
                    and old["mode"] == indexed[name][0]
                    and old["item"]["sha256"] == digest(data)
                    and old["item"]["mode"] == (0o700 if indexed[name][0] == "100755" else 0o600)
                )
            except (ValueError, KeyError, TypeError):
                pass
        if valid:
            result[name] = old["item"]
            cache[name] = old
        else:
            read.append(name)

    def load(name):
        path = root / name
        if any(
            p.is_symlink()
            for p in [path, *path.parents]
            if p != root.parent and p.is_relative_to(root)
        ):
            raise ValueError("Symlink in customization source")
        if not path.is_file():
            return name, None
        data = path.read_bytes()
        check_content(data)
        executable = bool(path.stat().st_mode & 0o111)
        item = {
            "data": base64.b64encode(data).decode(),
            "sha256": digest(data),
            "mode": 0o700 if executable else 0o600,
        }
        return name, {
            "blob": blob_id(data, indexed.get(name, ("", ""))[1]),
            "mode": "100755" if executable else "100644",
            "item": item,
        }

    with ThreadPoolExecutor(max_workers=8) as executor:
        for name, entry in executor.map(load, read):
            if entry is not None:
                cache[name] = entry
                result[name] = entry["item"]
    if cache != previous:
        atomic(cache_path, gzip.compress(dump(cache), compresslevel=3))
    return result


def git_bytes(root, *args):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, timeout=90, check=False
        )
    except subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None


def find_blob(root, blobs, wanted):
    """Stream blobs through one cat-file and stop at the first whose digest is wanted.

    None means every blob was read and none matched; a failed read raises.
    """
    proc = subprocess.Popen(
        ["git", "-C", str(root), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    timer = threading.Timer(90, proc.kill)
    timer.start()
    try:
        for blob in blobs:
            proc.stdin.write(blob + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3:
                if header and header[-1] == b"missing":
                    continue
                raise ValueError("cat-file stopped answering")
            data = proc.stdout.read(int(header[2]) + 1)[:-1]
            if len(data) != int(header[2]):
                raise ValueError("cat-file returned a short blob")
            if digest(data) == wanted:
                return data
        return None
    finally:
        timer.cancel()
        proc.kill()
        proc.communicate()


def merge_base(root, name, entry, theirs):
    """Content both sides started from: baseline blob, else a Git version equal to it."""
    if not (root / ".git").exists():
        return None
    if isinstance(entry, dict) and entry.get("blob"):
        data = git_bytes(root, "cat-file", "blob", entry["blob"])
        if data is not None:
            return data
    # Without a recorded blob, a past commit holding the baseline (or, with no
    # baseline, the pod's) content is the version the lagging side still has.
    wanted = sha_of(entry) or theirs
    raw = git_bytes(root, "log", "-m", "--format=", "--raw", "--no-abbrev", "--", name) or b""
    blobs = dict.fromkeys(
        line.split()[3]
        for line in raw.splitlines()
        if line.startswith(b":") and line.split()[3].strip(b"0")
    )
    if not blobs:
        return None
    # The same history and wanted content cannot gain a match, so skip a repeated full scan.
    misses = root / ".local/versioning/no-base.json"
    key = digest(raw) + ":" + wanted
    try:
        known = json.loads(misses.read_text()) if misses.is_file() else {}
    except ValueError:
        known = {}
    if not isinstance(known, dict):
        known = {}
    if known.get(name) == key:
        return None
    try:
        data = find_blob(root, blobs, wanted)
    except (OSError, ValueError):
        return None
    if data is None:
        try:
            atomic(misses, dump({**known, name: key}))
        except (OSError, ValueError):
            pass
    return data


MISSING = object()


def merge_json(base, ours, theirs, path=""):
    if not all(isinstance(v, dict) for v in (base, ours, theirs)):
        return MISSING, [path or "."]
    result, bad = {}, []
    for key in sorted(set(base) | set(ours) | set(theirs)):
        o, a, b = (v.get(key, MISSING) for v in (base, ours, theirs))
        if a == b or b == o:
            value = a
        elif a == o:
            value = b
        else:
            value, sub = merge_json(o, a, b, path + "." + key if path else key)
            bad += sub
        if value is not MISSING:
            result[key] = value
    return result, bad


def merge_text(ours, base, theirs):
    with tempfile.TemporaryDirectory() as directory:
        paths = [Path(directory) / n for n in ("ours", "base", "theirs")]
        for path, data in zip(paths, (ours, base, theirs)):
            path.write_bytes(data)
        try:
            result = subprocess.run(
                ["git", "merge-file", "-p", *map(str, paths)], capture_output=True, timeout=90
            )
        except subprocess.TimeoutExpired:
            return None, "merge-error"
    # git merge-file: 0 clean, 1..127 conflicting hunks, negative (255) error.
    if result.returncode == 0:
        return result.stdout, None
    return None, result.returncode if 0 < result.returncode < 128 else "merge-error"


def three_way(root, name, entry, ours, theirs):
    """Return (merged bytes, None) or (None, conflicting JSON keys / hunk count)."""
    base = merge_base(root, name, entry, theirs["sha256"])
    if base is None:
        return None, "no-base"
    a, b = base64.b64decode(ours["data"]), base64.b64decode(theirs["data"])
    if name.endswith(".json"):
        try:
            merged, bad = merge_json(*(json.loads(x) for x in (base, a, b)))
        except ValueError:
            return None, "invalid-json"
        return (None, bad) if bad else (dump(merged), None)
    return merge_text(a, base, b)


def sha_of(entry):
    return entry.get("sha256") if isinstance(entry, dict) else entry


def reconcile(root, runtime):
    state = root / ".local/versioning/baseline.json"
    previous = json.loads(state.read_text()) if state.is_file() else {}
    try:
        remote = runtime.capture()
    except PendingRuntime:
        return {"status": "waiting-for-runtime", "profiles": {}}
    local = projection(root)
    baseline, changes, copies, conflicts, details = {}, {}, {}, [], {}
    inventories = []
    for name in sorted(set(previous) | set(local) | set(remote["files"])):
        old = sha_of(previous.get(name))
        ours = local.get(name, {}).get("sha256")
        theirs = remote["files"].get(name, {}).get("sha256")
        if ours == theirs:
            baseline[name] = ours
        elif ours == old:
            copies[name] = remote["files"].get(name)
            baseline[name] = theirs
        elif theirs == old:
            changes[name] = {"expected": theirs, **local.get(name, {"data": None})}
            baseline[name] = ours
        elif name in local and name in remote["files"]:
            if name.endswith("/installations.json"):
                inventories.append(name)
                continue
            merged, detail = three_way(
                root, name, previous.get(name), local[name], remote["files"][name]
            )
            if merged is None:
                conflicts.append(name)
                details[name] = detail
                continue
            item = {
                "data": base64.b64encode(merged).decode(),
                "sha256": digest(merged),
                "mode": local[name]["mode"],
            }
            changes[name] = {"expected": theirs, **item}
            copies[name] = item
            baseline[name] = item["sha256"]
        else:
            conflicts.append(name)
            details[name] = "deleted-on-one-side"
    # Installation inventories describe actual installed sources. Rebuilding
    # them after a release is not a competing plugin/link configuration edit.
    derived = {
        "upstream_skills",
        "distribution_skills",
        "upstream_revision",
        "source_mode",
    }
    for name in inventories:
        ours = json.loads(base64.b64decode(local[name]["data"]))
        theirs = json.loads(base64.b64decode(remote["files"][name]["data"]))
        mine = {k: v for k, v in ours.items() if k not in derived}
        desired = json.loads(json.dumps(theirs))
        if mine != {k: v for k, v in theirs.items() if k not in derived}:
            base = merge_base(root, name, previous.get(name), remote["files"][name]["sha256"])
            try:
                base = json.loads(base) if base is not None else None
            except ValueError:
                base = None
            if not isinstance(base, dict):
                conflicts.append(name)
                details[name] = "no-base"
                continue
            merged, bad = merge_json(
                {k: v for k, v in base.items() if k not in derived},
                mine,
                {k: v for k, v in theirs.items() if k not in derived},
            )
            if bad:
                conflicts.append(name)
                details[name] = bad
                continue
            desired = {**merged, **{k: v for k, v in theirs.items() if k in derived}}
        prefix = name.removesuffix("installations.json")
        for path, change in list(changes.items()):
            if path.startswith(prefix + "skills/") and change.get("data") is None:
                relative = path.removeprefix(prefix)
                for field in ["upstream_skills", "distribution_skills"]:
                    if relative in ours.get(field, []):
                        desired[field] = sorted(set(desired.get(field, [])) | {relative})
        data = dump(desired)
        checksum = digest(data)
        item = {
            "data": base64.b64encode(data).decode(),
            "sha256": checksum,
            "mode": 0o600,
        }
        copies[name] = item
        baseline[name] = checksum
        if desired != theirs:
            changes[name] = {"expected": remote["files"][name]["sha256"], **item}
    # A deleted override can mean "use the managed template". Carry that
    # intent even when another inventory field was refreshed from the runtime.
    for path, change in list(changes.items()):
        parts = Path(path).parts
        if len(parts) < 4 or parts[2] != "skills" or change.get("data") is not None:
            continue
        name = "/".join(parts[:2]) + "/installations.json"
        if name not in local or name not in remote["files"]:
            continue
        ours = json.loads(base64.b64decode(local[name]["data"]))
        item = changes.get(name) or copies.get(name) or remote["files"][name]
        if not item.get("data"):
            item = local[name]
        desired = json.loads(base64.b64decode(item["data"]))
        relative = "/".join(parts[2:])
        for field in ["upstream_skills", "distribution_skills"]:
            if relative in ours.get(field, []):
                desired[field] = sorted(set(desired.get(field, [])) | {relative})
        data = dump(desired)
        checksum = digest(data)
        if checksum != remote["files"][name]["sha256"]:
            item = {
                "data": base64.b64encode(data).decode(),
                "sha256": checksum,
                "mode": 0o600,
            }
            changes[name] = {"expected": remote["files"][name]["sha256"], **item}
            copies[name] = item
            baseline[name] = checksum
    if conflicts:
        atomic(
            root / ".local/versioning/conflicts.json",
            dump({"paths": conflicts, "details": {k: v for k, v in details.items() if v}}),
        )
        result = {
            "status": "conflict",
            "conflicts": conflicts,
            "profiles": remote["profiles"],
        }
        notify(root, runtime, {name: details.get(name) for name in conflicts})
        return result
    # Runtime CAS must succeed before changing the Git projection/baseline.
    applied = runtime.apply(changes) if changes else None
    for name, item in copies.items():
        path = root / name
        if item is None:
            path.unlink(missing_ok=True)
        else:
            atomic(path, base64.b64decode(item["data"]), item["mode"])
    atomic(state, dump(with_blobs(root, {k: v for k, v in baseline.items() if v is not None})))
    terminal_config = root / "config.yaml"
    if terminal_config.is_file():
        try:
            terminal_config.chmod(0o444)
        except OSError:
            pass
    (root / ".local/versioning/conflicts.json").unlink(missing_ok=True)
    result = {
        "status": "synchronized",
        "from_runtime": len(copies),
        "to_runtime": len(changes),
        "profiles": remote["profiles"],
    }
    if applied:
        result["runtime_apply"] = applied
        if applied.get("restart_required"):
            atomic(root / ".local/versioning/reload-required.json", dump(applied))
    notify(root, runtime, {})
    return result


def with_blobs(root, baseline):
    """Record each file's Git blob so the next conflict has a merge base."""
    names = [n for n in sorted(baseline) if (root / n).is_file()]
    if not names or not (root / ".git").exists():
        return baseline
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "hash-object", "-w", "--stdin-paths"],
            input="\n".join(names) + "\n",
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        blobs = result.stdout.split()
        if result.returncode or len(blobs) != len(names):
            return baseline
        # Blobs are unreachable from any commit; a ref to a tree of them keeps git gc from pruning them.
        tree = subprocess.run(
            ["git", "-C", str(root), "mktree"],
            input="".join(f"100644 blob {b}\t{b}\n" for b in sorted(set(blobs))),
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        ).stdout.strip()
    except subprocess.TimeoutExpired:
        return baseline
    if tree:
        git_bytes(root, "update-ref", "refs/hermes/baseline", tree)
    return {**baseline, **{n: {"sha256": baseline[n], "blob": b} for n, b in zip(names, blobs)}}


NOTIFY_HOUR = 9


def notify(root, runtime, conflicts, now=None):
    """Queue a notice for a new conflict set to instance.json ``notify_target``; send it
    from NOTIFY_HOUR in the instance timezone.

    Never raises: a failed notice must not change the sync result.
    """
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        path = root / "instance.json"
        instance = json.loads(path.read_text()) if path.is_file() else {}
        target = instance.get("notify_target")
        if not target:
            return
        directory = root / ".local/versioning"
        marker, queue = directory / "notify.json", directory / "notify-queue.jsonl"
        current = None
        if conflicts:
            current = digest(dump(sorted([n, conflicts[n]] for n in conflicts)))
        previous = json.loads(marker.read_text()) if marker.is_file() else {}
        pending = (
            [json.loads(l) for l in queue.read_text().splitlines() if l] if queue.is_file() else []
        )
        if current != previous.get("signature"):
            atomic(marker, dump({"signature": current}))
            if current:
                text = notice_text(conflicts, instance.get("name") or "Hermes")
                pending.append({"signature": current, "text": text})
        # A notice whose conflict set is gone or replaced is stale.
        pending = [p for p in pending if p["signature"] == current]
        now = now or datetime.now(ZoneInfo(instance.get("timezone") or "UTC"))
        client = getattr(runtime, "client", None)
        if pending and client is not None and now.hour >= NOTIFY_HOUR:
            left = []
            for entry in pending:
                try:
                    sent = client.execute(
                        ["hermes", "send", "--json", "-t", target, entry["text"]],
                        io.BytesIO(),
                        io.BytesIO(),
                        timeout=90,
                    )
                    if sent["returncode"] or sent["timed_out"]:
                        left.append(entry)
                except Exception:
                    left.append(entry)
            pending = left
        atomic(queue, "".join(json.dumps(p) + "\n" for p in pending).encode())
    except Exception:
        pass


def notice_text(conflicts, assistant="Hermes"):
    lines = ["[%s] Hermes sync stopped: %d file(s) in real conflict" % (assistant, len(conflicts))]
    for name in sorted(conflicts)[:5]:
        detail = conflicts[name]
        if isinstance(detail, list):
            detail = ", ".join(detail[:3]) + (" +%d" % (len(detail) - 3) if len(detail) > 3 else "")
        elif isinstance(detail, int):
            detail = "%d hunk(s)" % detail
        lines.append("- %s: %s" % (name.removeprefix("customizations/"), detail))
    footer = "Details: <data folder>/.local/versioning/conflicts.json"
    body = "\n".join(lines)[: 600 - len(footer) - 1]
    return body + "\n" + footer


def git(root, *args, check=True):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=600 if args[0] in {"add", "commit", "merge"} else 90,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "Git operation timed out: "
            + args[0]
            + "; preserve the index and inspect the process before retrying"
        ) from None
    if check and result.returncode:
        raise RuntimeError("Git operation failed: " + args[0])
    return result.stdout.strip() if check else result


USAGE_LATEST = {
    "use_count",
    "view_count",
    "patch_count",
    "patch_generation",
    "last_reused_patch_generation",
    "last_used_at",
    "last_viewed_at",
    "last_patched_at",
}
USAGE_EARLIEST = {"created_at", "first_seen_at"}


def merge_usage(root, name):
    """Merge a conflicted .usage.json by field; None when a person has to decide."""
    try:
        stages = [git(root, "show", f":{n}:{name}", check=False) for n in (1, 2, 3)]
        base, ours, theirs = (s.stdout if s.returncode == 0 else None for s in stages)
        if ours is None or theirs is None:
            # Deleted on one side: the surviving file loses nothing, unless it is damaged.
            survivor = theirs if ours is None else ours
            return survivor.encode() if isinstance(json.loads(survivor), dict) else None
        # Only a missing base means no records; an empty file is damage.
        base, ours, theirs = (
            {} if text is None else json.loads(text) for text in (base, ours, theirs)
        )
    except (TypeError, ValueError):  # TypeError: both sides renamed it, only the base is left.
        return None
    if not all(isinstance(data, dict) for data in (base, ours, theirs)):
        return None

    absent = object()

    def pick(old, local, remote, field=None):
        if local == remote or remote == old:
            return local
        if local == old:
            return remote
        if field is None:
            if local is absent or remote is absent:
                return remote if local is absent else local
            if not isinstance(local, dict) or not isinstance(remote, dict):
                raise ValueError("Conflicting usage records")
            old = old if isinstance(old, dict) else {}
            merged = {
                key: pick(
                    old.get(key, absent), local.get(key, absent), remote.get(key, absent), key
                )
                for key in {*local, *remote}
            }
            return {key: value for key, value in merged.items() if value is not absent}
        if field not in USAGE_LATEST | USAGE_EARLIEST:
            raise ValueError("Conflicting usage field: " + field)
        values = [value for value in (local, remote) if value is not absent and value is not None]
        if not values:
            return None
        return max(values) if field in USAGE_LATEST else min(values)

    try:
        merged = {
            key: pick(base.get(key, absent), ours.get(key, absent), theirs.get(key, absent))
            for key in {*ours, *theirs}
        }
        merged = {key: value for key, value in merged.items() if value is not absent}
        return json.dumps(merged, indent=2, sort_keys=True, ensure_ascii=False).encode()
    except (TypeError, ValueError):
        return None


def publish(root, *, quiet_seconds=120, now=None, code_only=False):
    root = root.resolve()
    if git(root, "branch", "--show-current") != "main":
        return {"status": "development-branch"}
    if git(root, "ls-files", "--unmerged"):
        return {
            "status": "git-conflict",
            "paths": git(root, "diff", "--name-only", "--diff-filter=U").splitlines(),
        }
    value = layout(root)
    # Include tracked edits/deletions and eligible new source; never Git-add the home wholesale.
    names = project_edits(
        root,
        git(root, "diff", "--name-only", "HEAD", "-z").split("\0"),
        git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0"),
    )
    if code_only and any(name.startswith("customizations/") for name in names):
        return {"status": "waiting-for-runtime", "files": len(names)}
    if refused := sorted(n for n in names if not allowed(n, value)):
        raise ValueError("Unclassified project change: " + ", ".join(refused))
    # Usage counters change on every skill load, so they ride along with real work
    # instead of filling main with telemetry-only commits. Fetch and merge still run,
    # so a dirty counter never delays what arrives from origin.
    usage_only = bool(names) and all(name.endswith("/skills/.usage.json") for name in names)
    secrets = environment_secrets(root)
    hashes = {}

    def read_source(name):
        path = root / name
        link = next(
            (p for p in (path, *path.parents) if root in p.parents and p.is_symlink()), None
        )
        if link:
            raise ValueError(
                "Source symlink cannot be published: " + link.relative_to(root).as_posix()
            )
        if path.is_file():
            data = path.read_bytes()
            check_content(data, secrets)
            check_settings(name, data)
            return name, digest(data)
        return name, None

    with ThreadPoolExecutor(max_workers=8) as executor:
        hashes.update(executor.map(read_source, sorted(names)))
    now = time.time() if now is None else now
    signature = digest(dump(hashes))
    marker = root / ".local/versioning/pending.json"
    previous = json.loads(marker.read_text()) if marker.is_file() else {}
    if names and previous.get("signature") != signature:
        previous = {"signature": signature, "since": now}
        atomic(marker, dump(previous))
    if names and now - previous["since"] < quiet_seconds:
        return {"status": "waiting-for-stable-files", "files": len(names)}
    git(root, "fetch", "origin", "main")
    head, remote = git(root, "rev-parse", "HEAD"), git(root, "rev-parse", "FETCH_HEAD")
    incoming = (
        head != remote
        and git(root, "merge-base", "--is-ancestor", remote, head, check=False).returncode
    )
    if incoming:
        from hermes_kubernetes.terminal.sync import review_remote

        review = review_remote(root, head, remote)
        if review:
            return {"status": review, "files": len(names)}
    received = set()
    if incoming and usage_only:
        # Git refuses to merge over a dirty file: commit a counter that origin also changed.
        received.update(
            git(root, "diff", "--name-only", "--no-renames", "-z", f"{head}...{remote}").split("\0")
        )
    if names and (not usage_only or names & received):
        git(root, "add", "--", *sorted(names))
        git(root, "commit", "-m", "Sync Hermes code and customizations")
    if incoming:
        merged = git(root, "merge", "--no-edit", remote, check=False)
        if merged.returncode:
            conflicts = git(root, "diff", "--name-only", "--diff-filter=U").splitlines()
            if not conflicts or any(not n.endswith("/skills/.usage.json") for n in conflicts):
                # Keep the local commit, incoming revision and index stages for human review.
                return {"status": "git-conflict", "paths": conflicts}
            resolved = {name: merge_usage(root, name) for name in conflicts}
            if None in resolved.values():
                return {"status": "git-conflict", "paths": conflicts}
            try:
                for name, data in resolved.items():
                    atomic(root / name, data)
                git(root, "add", "--", *conflicts)
                git(root, "commit", "--no-edit")
            except (OSError, RuntimeError):
                git(root, "merge", "--abort", check=False)
                raise
    if git(root, "rev-parse", "HEAD") != remote:
        # Push rejection preserves the local commit for a later review, never force pushes.
        result = git(root, "push", "origin", "HEAD:main", check=False)
        if result.returncode:
            return {"status": "push-pending", "files": len(names)}
        marker.unlink(missing_ok=True)
        return {
            "status": "published",
            "files": len(names),
            "revision": git(root, "rev-parse", "HEAD"),
        }
    if usage_only:
        return {"status": "usage-only", "files": len(names)}
    return {"status": "current", "files": 0}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--socket", type=Path)
    p.add_argument("--offline-home", type=Path)
    p.add_argument("--publish", action="store_true")
    p.add_argument("--quiet-seconds", type=int, default=120)
    a = p.parse_args()
    root = a.root.resolve()
    from hermes_kubernetes.terminal.guard import guard

    with guard(root / "state/workspace-sync.lock", create=True, blocking=False):
        backend = (
            LocalRuntime(a.offline_home)
            if a.offline_home
            else SocketRuntime(root, a.socket or root / ".local/runtime/control.sock")
        )
        result = reconcile(root, backend)
        if a.publish and result["status"] == "synchronized":
            result["git"] = publish(root, quiet_seconds=a.quiet_seconds)
        atomic(root / ".local/versioning/status.json", dump(result))
        print(json.dumps(result))
    return 0 if result["status"] == "synchronized" else 2


if __name__ == "__main__":
    raise SystemExit(main())
