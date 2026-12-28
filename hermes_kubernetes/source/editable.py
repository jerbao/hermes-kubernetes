"""Keep editable code aligned with the lock without destroying work or a live runtime."""

import datetime
import errno
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    import msvcrt

    fcntl = None

from hermes_kubernetes.source.tree import fingerprint, is_source_path, source_files
from hermes_kubernetes.source.upstream import (
    checkout,
    commit_locked_patches,
    ensure_release_tag,
    git,
    has_locked_base,
    inputs_digest,
    locked_tree,
    record_checkout,
    specification,
)


def lock(handle):
    if fcntl:
        fcntl.flock(handle, fcntl.LOCK_EX)
    else:
        while True:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError as error:
                # LK_LOCK gives up with EDEADLK after ten one-second attempts; flock would wait.
                if error.errno != errno.EDEADLK:
                    raise


RETRY_SECONDS = 3600
ARCHIVE_NAME = re.compile(r"\d{8}T\d{6}\.\d{6}Z-[0-9a-f]{12}")
DISCARDED = ".discarded-"


class SourceUpdateError(ValueError):
    pass


class Terminated(BaseException):
    """Not an Exception, so no handler on the way can swallow a termination request."""


def terminate(*_):
    # systemd can signal the group again while the rollback is still running.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Terminated("The service stopped the update before it finished")


def windows_processes(source):
    """Windows has no ps and hides other processes' cwd: match the source path in command lines."""
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "[Console]::OutputEncoding = [Text.Encoding]::UTF8; ConvertTo-Json -Compress @("
            "Get-CimInstance Win32_Process -ErrorAction Stop | "
            "Select-Object ProcessId, ParentProcessId, ExecutablePath, CommandLine)",
        ],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    rows = {row["ProcessId"]: row for row in json.loads(result.stdout)}
    ancestors, pid = set(), os.getpid()
    while pid and pid not in ancestors:
        ancestors.add(pid)
        pid = rows.get(pid, {}).get("ParentProcessId")
    path = re.escape(str(source).replace("/", "\\").lower())
    pattern = re.compile(rf"(?<![^\s\"'=]){path}(?![^\\\s\"'])")
    return [
        pid
        for pid, row in rows.items()
        if pid not in ancestors
        and any(
            pattern.search((row[key] or "").replace("/", "\\").lower())
            for key in ("ExecutablePath", "CommandLine")
        )
    ]


def is_inside(argument, source):
    """Compare the path as written and resolved: venv or venv/bin/python can link outside."""
    if not argument.startswith("/"):
        return False
    folder, name = os.path.split(argument)
    return any(
        Path(path).is_relative_to(source)
        for path in (
            os.path.normpath(argument),
            os.path.realpath(argument),
            os.path.join(os.path.realpath(folder), name),
        )
    )


def running_processes(source):
    """Only inspect command paths; never read process environments or print arguments."""
    source = source.resolve()
    if os.name == "nt":
        return windows_processes(source)
    result = subprocess.run(
        ["ps", "-axww", "-o", "pid=,ppid=,command="],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    rows = {}
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3:
            rows[int(fields[0])] = (int(fields[1]), fields[2])
    ancestors, pid = set(), os.getpid()
    while pid and pid not in ancestors:
        ancestors.add(pid)
        pid = rows.get(pid, (0, ""))[0]
    active = []
    for pid, (_, command) in rows.items():
        if pid in ancestors:
            continue
        try:
            arguments = shlex.split(command)
        except ValueError:
            arguments = command.split()
        referenced = any(is_inside(arg, source) for arg in arguments)
        proc_cwd = Path(f"/proc/{pid}/cwd")
        try:
            referenced = referenced or proc_cwd.resolve(strict=True).is_relative_to(source)
        except (OSError, RuntimeError):
            pass
        if referenced:
            active.append(pid)
    return active


def matches_lock(root, source):
    """Reconstruct the expected patch tree using a disposable index, not the real one."""
    tree = locked_tree(root, source)
    changed = (
        git(source, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", tree)
        .decode()
        .split("\0")
    )
    if any(name and is_source_path(name) for name in changed):
        return False
    expected = {
        name
        for name in git(source, "ls-tree", "-r", "--name-only", "-z", tree).decode().split("\0")
        if name and is_source_path(name)
    }
    return {name.as_posix() for name in source_files(source)} == expected


def status(root, source=None):
    root = Path(root).resolve()
    source = Path(source or root / "hermes-agent").absolute()
    value = specification(root)
    report = {
        "source": str(source),
        "expected_revision": value["revision"],
        "expected_release": value.get("release", {}).get("tag"),
        "source_inputs_sha256": inputs_digest(root),
        "state": "missing",
    }
    if source.is_symlink():
        raise SourceUpdateError("Source must be an independent directory, not a symlink")
    if not source.exists():
        return report
    if (
        not (source / ".git").is_dir()
        or Path(git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        != source.resolve()
    ):
        raise SourceUpdateError("Source must have its own independent Git repository")
    head = git(source, "rev-parse", "HEAD").decode().strip()
    record_path = source / ".git/hermes-personal-source.json"
    record = json.loads(record_path.read_text()) if record_path.exists() else None
    if record is not None and (not isinstance(record, dict) or record.get("schema") != 1):
        raise SourceUpdateError("Unsupported editable-source metadata; source was preserved")
    actual = fingerprint(source)
    report.update(
        actual_revision=head,
        actual_tree_sha256=actual,
        actual_release=value.get("release", {}).get("tag")
        if head == value["revision"]
        else (record or {}).get("upstream_release"),
        recorded_inputs_sha256=record.get("source_inputs_sha256") if record else None,
        recorded_revision=(record.get("derived_revision") or record.get("upstream_revision"))
        if record
        else None,
        recorded_tree_sha256=record.get("source_tree_sha256") if record else None,
        branch=git(source, "branch", "--show-current").decode().strip(),
        managed=bool(record),
    )
    base_matches = has_locked_base(root, source)
    tree_matches = base_matches and matches_lock(root, source) and fingerprint(source) == actual
    report["source_tree_matches_lock"] = tree_matches
    derived = bool(record and record.get("derived_revision") == head)
    if derived:
        changes = git(source, "diff", "--name-only", "-z", "HEAD") + git(
            source, "diff", "--cached", "--name-only", "-z", "HEAD"
        )
        derived = not any(name and is_source_path(name) for name in changes.decode().split("\0"))
    if not base_matches:
        report["state"] = "outdated"
    elif tree_matches:
        report["state"] = "current" if head == value["revision"] or derived else "local-edits"
    elif record and record.get("source_inputs_sha256") == report["source_inputs_sha256"]:
        report["state"] = "local-edits"
    else:
        report["state"] = "patches-outdated"
    if value.get("release"):
        tag = subprocess.run(
            [
                "git",
                "-C",
                str(source),
                "rev-parse",
                "--verify",
                "refs/tags/" + value["release"]["tag"] + "^{commit}",
            ],
            capture_output=True,
            timeout=30,
        )
        report["release_tag_matches"] = (
            tag.returncode == 0 and tag.stdout.decode().strip() == value["revision"]
        )
        if report["state"] == "current" and not report["release_tag_matches"]:
            report["state"] = "release-tag-missing" if tag.returncode else "release-tag-mismatch"
    return report


def has_local_git_state(source):
    """Branches, stashes, notes and linked worktrees live only in this repository's .git."""
    if git(source, "for-each-ref", "refs/heads", "refs/stash", "refs/notes").strip():
        return True
    entries = git(source, "worktree", "list", "--porcelain").splitlines()
    return sum(line.startswith(b"worktree ") for line in entries) > 1


def install_candidate(candidate, source, archive):
    if archive is None:
        candidate.rename(source)
        return
    # Keep the source directory inode: Kubernetes subPath mounts used by
    # Codegraph would otherwise remain attached to the archived directory.
    retained, installed = [], []
    try:
        archive.mkdir(mode=0o700)
        # Recorded before each rename: a signal can arrive between the two statements.
        for child in list(source.iterdir()):
            retained.append(child.name)
            child.rename(archive / child.name)
        for child in list(candidate.iterdir()):
            installed.append(child.name)
            child.rename(source / child.name)
        if signal.getsignal(signal.SIGTERM) is terminate:
            # Inside the try: a stop request either rolls back or finds the switch complete.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
    except BaseException:
        for name in reversed(installed):
            if not os.path.lexists(candidate / name):
                (source / name).rename(candidate / name)
        for name in reversed(retained):
            if os.path.lexists(archive / name):
                (archive / name).rename(source / name)
        if archive.is_dir():
            archive.rmdir()
        raise


@contextmanager
def exclusive(folder):
    """Serialize distributions that share one source; each has its own private lock file."""
    if not fcntl:
        yield
        return
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def ensure(
    root, source=None, *, allow_local_edits=False, preserve_existing=False, unattended=False
):
    root = Path(root).resolve()
    source = Path(source or root / "hermes-agent").absolute()
    if source.resolve() == root or root.is_relative_to(source.resolve()):
        raise SourceUpdateError("Source cannot contain the project root")
    private = root / ".local"
    if private.is_symlink():
        raise SourceUpdateError("Private source metadata must not be a symlink")
    private.mkdir(exist_ok=True, mode=0o700)
    source.parent.mkdir(parents=True, exist_ok=True)
    with (private / "source-update.lock").open("a") as guard, exclusive(source.parent):
        os.chmod(guard.name, 0o600)
        lock(guard)
        before = status(root, source)
        if source.exists() and has_locked_base(root, source) and before.get("expected_release"):
            try:
                ensure_release_tag(root, source)
            except ValueError as error:
                raise SourceUpdateError(str(error)) from error
            before = status(root, source)
        if before["state"] == "current":
            try:
                derived = commit_locked_patches(root, source)
            except ValueError as error:
                raise SourceUpdateError(str(error)) from error
            record_checkout(root, source, before["actual_tree_sha256"], derived_revision=derived)
            return status(root, source) if derived else before
        if before["state"] == "local-edits" and allow_local_edits:
            if before["source_tree_matches_lock"]:
                record_checkout(root, source, before["actual_tree_sha256"])
            return before
        if source.exists():
            active = running_processes(source)
            if active:
                raise SourceUpdateError(
                    f"Source is in use by PIDs {active}; prepare a separate --output directory. "
                    f"Expected {before['expected_revision']}; installed {before['actual_revision']}"
                )
            reproducible = (
                before["managed"]
                and not before["branch"]
                and not has_local_git_state(source)
                and before["actual_revision"] == before["recorded_revision"]
                and before["actual_tree_sha256"] == before["recorded_tree_sha256"]
            )
            if not reproducible and not preserve_existing:
                raise SourceUpdateError(
                    f"Source {before['state']}: expected {before['expected_revision']}, "
                    f"installed {before['actual_revision']}. Local work or an unmanaged checkout "
                    "is preserved; a branch, stash, note or linked worktree counts as local work, and "
                    "`git worktree prune` forgets deleted worktrees. Use a separate --output, or explicitly --preserve-existing to archive it before switching."
                )
            if unattended and has_local_work(source):
                raise SourceUpdateError(
                    "Source has local work that the timer does not move: a nested repository, a staged "
                    "or unpublished change, a ref, tag or Git hook of your own, a `.env`, or an incomplete "
                    "HEAD reflog. Run `python3 hermes.py source` to archive it and switch."
                )
        with tempfile.TemporaryDirectory(prefix=".hermes-source-", dir=source.parent) as temporary:
            candidate = Path(temporary) / "checkout"
            checkout(root, candidate)
            if inputs_digest(root) != before["source_inputs_sha256"]:
                raise SourceUpdateError(
                    "The lock or patches changed during preparation; no source was switched"
                )
            archive = None
            if source.exists():
                if (
                    fingerprint(source) != before["actual_tree_sha256"]
                    or git(source, "rev-parse", "HEAD").decode().strip()
                    != before["actual_revision"]
                    or running_processes(source)
                    or (has_local_git_state(source) and not preserve_existing)
                    or (unattended and has_local_work(source))
                ):
                    raise SourceUpdateError(
                        "Source changed or entered use during preparation; no source was switched"
                    )
                history = private / "source-history"
                if history.is_symlink():
                    raise SourceUpdateError("Source history must not be a symlink")
                history.mkdir(exist_ok=True, mode=0o700)
                archive = history / (
                    datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
                    + "-"
                    + before["actual_revision"][:12]
                )
            install_candidate(candidate, source, archive)
        after = status(root, source)
        if after["state"] != "current":
            raise SourceUpdateError(
                "Installed source changed during validation; previous files are retained and execution was blocked"
            )
        after.update(
            action="updated" if archive else "created",
            previous_source=str(archive) if archive else None,
        )
        return after


def has_unpublished_commits(archive):
    # Tags do not tell: fetched ones also point outside the remote branches.
    # The first entry of a complete reflog has no previous commit; Git expires old entries.
    reflog = archive / ".git/logs/HEAD"
    if not reflog.is_file() or not reflog.read_bytes().startswith(b"0" * 40):
        return True
    visited = git(archive, "log", "--walk-reflogs", "--format=%H", "HEAD").decode().split()
    return bool(git(archive, "rev-list", *visited, "--not", "HEAD", "--remotes").strip())


def has_environment_file(archive):
    ignored = ("ls-files", "--others", "--ignored", "--exclude-standard", "--")
    dependencies = [f":(exclude,glob)**/{name}/**" for name in ("node_modules", ".venv", "venv")]
    return bool(git(archive, *ignored, ":(glob)**/.env", *dependencies).strip())


LEFTHOOK_START = b"""#!/bin/sh

if [ "$LEFTHOOK_VERBOSE" = "1" -o "$LEFTHOOK_VERBOSE" = "true" ]; then
  set -x
fi

if [ "$LEFTHOOK" = "0" ]; then
  exit 0
fi

call_lefthook()
{
"""


def is_generated_hook(path):
    """Installing the core's dependencies writes these hooks."""
    # shortcut: an edit inside call_lefthook() is not seen, compare the body if someone edits it there
    end = b'}\n\ncall_lefthook run "' + path.name.encode() + b'" "$@"'
    shape = re.escape(LEFTHOOK_START) + rb"(?:  .*\n)+" + re.escape(end) + rb"\s*"
    return path.is_file() and re.fullmatch(shape, path.read_bytes()) is not None


def has_own_hook(source):
    settings = git(source, "config", "--show-scope", "--includes", "--name-only", "--list")
    for line in settings.splitlines():
        scope, _, name = line.partition(b"\t")
        # An include, conditional or not, can stop resolving once the copy is archived elsewhere.
        if scope in (b"local", b"worktree") and name.startswith((b"core.hookspath", b"include")):
            return True
    hooks = source / ".git/hooks"
    return hooks.is_dir() and any(
        path.suffix != ".sample" and not is_generated_hook(path) for path in hooks.iterdir()
    )


def has_own_tag(source):
    """Only tags on HEAD can be told apart: other ones may have been fetched."""
    # shortcut: a second release of one revision leaves the first tag here and the timer refuses, record the tag object if upstream does that
    # shortcut: the release tag is known by name, so one rewritten on HEAD is not seen, same upgrade
    record = json.loads((source / ".git/hermes-personal-source.json").read_text())
    tags = git(source, "for-each-ref", "--points-at", "HEAD", "--format=%(refname)", "refs/tags")
    return bool(set(tags.decode().split()) - {f"refs/tags/{record.get('upstream_release')}"})


def has_own_ref(source):
    refs = git(source, "for-each-ref", "--format=%(refname)").decode().split()
    return any(not ref.startswith(("refs/tags/", "refs/remotes/")) for ref in refs)


def has_local_work(source):
    """What the source fingerprint does not see and the lock cannot rebuild."""
    return (
        has_local_git_state(source)
        or has_unpublished_commits(source)
        or bool(git(source, "status", "--porcelain", "--untracked-files=all").strip())
        or has_environment_file(source)
        or has_own_hook(source)
        or has_own_tag(source)
        or has_own_ref(source)
    )


def is_disposable(archive):
    """Only a copy that the lock can rebuild; anything unreadable or edited is kept."""
    try:
        record = json.loads((archive / ".git/hermes-personal-source.json").read_text())
        revision = record.get("derived_revision") or record["upstream_revision"]
        return (
            git(archive, "rev-parse", "HEAD").decode().strip() == revision
            and not has_local_work(archive)
            and fingerprint(archive) == record["source_tree_sha256"]
            and not running_processes(archive)
        )
    except (AttributeError, KeyError, TypeError, OSError, ValueError, subprocess.SubprocessError):
        return False


def prune_history(instance, latest):
    """Keep the newest archived source; every distribution of the instance has its own history."""
    platform = instance / ".local/platform"
    histories = [
        path
        for path in platform.glob("*/.local/source-history")
        if path.resolve() == platform.resolve() / path.relative_to(platform)
    ]
    discarded, errors = 0, []
    with ExitStack() as guards:
        # A manual update of another --output archives here under its distribution lock only.
        for history in sorted(histories):
            lock(guards.enter_context((history.parent / "source-update.lock").open("a")))
        entries = [
            path for history in histories for path in history.iterdir() if not path.is_symlink()
        ]
        archives = sorted(path.name for path in entries if ARCHIVE_NAME.fullmatch(path.name))
        # The clock can go back, and another distribution can switch before this cleanup.
        kept = {latest, *archives[-1:]}
        for path in entries:
            leftover = path.name.startswith(DISCARDED)
            if not leftover and (
                path.name in kept or path.name not in archives or not is_disposable(path)
            ):
                continue
            try:
                if not leftover:
                    # Renamed first: an interrupted removal must not look like local edits.
                    path = path.rename(path.with_name(DISCARDED + path.name))
                shutil.rmtree(path)
                discarded += 1
            except OSError as error:
                errors.append(str(error))
    return {"discarded": discarded, **({"history_error": "; ".join(errors)} if errors else {})}


def refresh(root, source, marker):
    """Follow a changed lock from the timer without scanning the whole tree on every run."""
    record = source / ".git/hermes-personal-source.json"
    if not record.is_file():
        return {"state": "not-managed"}
    try:
        expected = inputs_digest(root)
        if json.loads(record.read_text()).get("source_inputs_sha256") == expected:
            return {"state": "unchanged"}
        if running_processes(source):
            return {"state": "in-use"}
        if marker.exists():
            attempted, _, reason = marker.read_text().partition("\n")
            if attempted == expected and time.time() - marker.stat().st_mtime < RETRY_SECONDS:
                return {"state": "retry-later", "error": reason or "The last attempt was killed"}
        # Written before the attempt: SIGKILL ends the process without raising.
        marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker.write_text(expected)
        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            after = ensure(root, source, unattended=True)
        except (OSError, ValueError, subprocess.SubprocessError, Terminated) as error:
            marker.write_text(f"{expected}\n{error}")
            return {"state": "failed", "error": str(error)}
        finally:
            signal.signal(signal.SIGTERM, previous)
        marker.unlink(missing_ok=True)
    except (AttributeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return {"state": "failed", "error": str(error)}
    result = {"state": after.get("action", "unchanged"), "release": after["expected_release"]}
    if result["state"] == "updated":
        try:
            with exclusive(source.parent):
                latest = Path(after["previous_source"]).name
                result.update(prune_history(source.parent, latest))
        except OSError as error:
            result["history_error"] = str(error)
    return result
