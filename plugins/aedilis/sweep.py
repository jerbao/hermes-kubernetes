"""Runs on the terminal host (standard library only): reclaim disk from what a build or a download rebuilds.

Sent there by the plugin as a base64 program, like sysone's probe. One JSON request in, one JSON line out.

Request keys:
  root          the mount to watch (its usage decides whether anything is removed)
  threshold     percent used at which cleanup starts
  max_age_days  a candidate is removed only when nothing in it changed for this long
  roots         directories searched for build outputs
  scratch       throwaway workbenches: each entry directly inside goes once nothing in it changed for max_age_days
  caches        cache directories removed as a whole when the disk is still above threshold
  uv            run ``uv cache clean`` when the disk is still above threshold
  apply         false: only report what would go
  max_depth     how deep build outputs are searched under each root
"""
import json
import os
import shutil
import subprocess
import sys
import time

MARKER = "AEDILIS "
CACHEDIR_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"
# names a build tool recreates; only taken when the enclosing git repo ignores them. dist/ and build/ are out:
# they hold deliverables (a cross-compiled agent.exe) as often as rebuildable output
BUILD_NAMES = ("target", "node_modules", ".venv")
TRASH = ".aedilis-trash"
SKIP = (".git", ".codegraph")


def _usage(path):
    total, used, _ = shutil.disk_usage(path)
    return round(100.0 * used / total, 1) if total else 0.0


def _tagged(path):
    try:
        with open(os.path.join(path, "CACHEDIR.TAG"), encoding="ascii", errors="replace") as fh:
            return fh.read(len(CACHEDIR_SIGNATURE)) == CACHEDIR_SIGNATURE
    except OSError:
        return False


def _git(cwd, *args):
    try:
        run = subprocess.run(["git", "-c", "safe.directory=*", "-C", cwd, *args],
                             capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return run


def _ignored(path):
    """True only when git ignores ``path`` itself, its parent is not ignored, and nothing inside is tracked.
    An ignored parent (var/, data/) is a user's working area: a build output by name alone may hold more than
    output there. A CACHEDIR.TAG directory does not ask this: the tag is the tool's own claim it is a cache."""
    parent = os.path.dirname(path)
    ignored = _git(parent, "check-ignore", "-q", "--", os.path.basename(path))
    if ignored is None or ignored.returncode != 0:
        return False
    above = _git(os.path.dirname(parent), "check-ignore", "-q", "--", os.path.basename(parent))
    if above is None or above.returncode == 0:
        return False
    tracked = _git(parent, "ls-files", "--", os.path.basename(path))
    return tracked is not None and tracked.returncode == 0 and not tracked.stdout.strip()


def _environment(path):
    """A virtualenv or node_modules: rebuilt by a sync, but in daily use without its mtime moving."""
    return os.path.basename(path) == "node_modules" or os.path.exists(os.path.join(path, "pyvenv.cfg"))


def _newest(path, deadline, depth=3):
    """Most recent mtime in the top ``depth`` levels; None when it ran out of time (then the tree is kept).
    shortcut: a build touches its top dirs (target/debug, .fingerprint, .cargo-lock), so a full walk of
    millions of files on NFS is not needed; walk deeper if a tool turns up that only writes leaves."""
    newest = os.lstat(path).st_mtime
    base = path.rstrip(os.sep).count(os.sep)
    for top, dirs, files in os.walk(path):
        if time.monotonic() > deadline:
            return None
        for name in files + dirs:
            try:
                newest = max(newest, os.lstat(os.path.join(top, name)).st_mtime)
            except OSError:
                pass
        if top.count(os.sep) - base >= depth - 1:
            dirs[:] = []
    return newest


def _size(path):
    """Disk used, from ``du`` (one C walk is far faster than os.walk on NFS); 0 when it cannot tell."""
    try:
        run = subprocess.run(["du", "-sk", path], capture_output=True, text=True, timeout=300, check=False)
        return int(run.stdout.split()[0]) * 1024
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return 0


def find_builds(roots, max_depth, trash=None):
    """Build outputs: CACHEDIR.TAG directories anywhere, or a known build name git ignores. No nesting.
    Leftovers of an interrupted removal go to ``trash``."""
    found = []
    for root in roots:
        root = os.path.realpath(os.path.expanduser(root))
        if not os.path.isdir(root):
            continue
        base = root.count(os.sep)
        for top, dirs, _ in os.walk(root):
            keep = []
            for name in dirs:
                path = os.path.join(top, name)
                if name in SKIP or os.path.islink(path):
                    continue
                if TRASH in name:
                    if trash is not None:
                        trash.append(path)
                elif _tagged(path) or (name in BUILD_NAMES and _ignored(path)):
                    found.append(path)
                elif path.count(os.sep) - base < max_depth:
                    keep.append(name)
            dirs[:] = keep
    return found


def _remove(path):
    # rename first so a half-removed tree never looks like a usable build to cargo or uv; the pid keeps a
    # leftover from an interrupted run from blocking the next rename of a rebuilt tree
    trash = f"{path.rstrip('/')}{TRASH}-{os.getpid()}"
    os.rename(path, trash)
    shutil.rmtree(trash, ignore_errors=True)


def run(request):
    root = os.path.expanduser(request.get("root") or "~")
    threshold = float(request.get("threshold") or 80)
    max_age = float(request.get("max_age_days") or 3) * 86400
    apply = bool(request.get("apply"))
    before = _usage(root)
    out = {"usage_before": before, "threshold": threshold, "removed": [], "skipped": [], "environments": [],
           "freed": 0}
    now = time.time()
    budget = float(request.get("budget_seconds") or 240)
    deadline = time.monotonic() + budget
    # the workbench sweep gets half: a huge bench must not leave builds without cleanup on a full disk
    bench_deadline = time.monotonic() + budget / 2
    # abandoned workbenches are garbage at any disk usage
    for bench in request.get("scratch") or ():
        bench = os.path.realpath(os.path.expanduser(bench))
        home = os.path.realpath(os.path.expanduser("~"))
        # a mistyped setting ("~", "/", a parent of home) must not turn the sweep on the whole home
        if not os.path.isdir(bench) or bench == home or home.startswith(bench.rstrip("/") + "/"):
            continue
        for name in sorted(os.listdir(bench)):
            path = os.path.join(bench, name)
            if TRASH in name or os.path.islink(path):
                continue
            # the whole tree: work going on deep inside keeps a workbench (the time budget bounds the walk)
            newest = _newest(path, bench_deadline, depth=64) if os.path.isdir(path) else os.lstat(path).st_mtime
            if newest is None:
                out["skipped"].append({"path": path, "why": "time"})
                break
            if now - newest < max_age:
                continue
            size = _size(path)
            if apply:
                try:
                    _remove(path) if os.path.isdir(path) else os.remove(path)
                except OSError as exc:
                    out["skipped"].append({"path": path, "why": type(exc).__name__})
                    continue
            out["removed"].append({"path": path, "bytes": size})
            out["freed"] += size
    if before < threshold and not request.get("force"):
        out["usage_after"] = before
        return out
    # a manual run (force) clears old builds whatever the usage, but caches only go above the threshold
    def below():
        return apply and not request.get("force") and _usage(root) < threshold

    def full():
        return _usage(root) >= threshold

    leftovers = []
    builds = find_builds(request.get("roots") or ["~"], int(request.get("max_depth") or 6), leftovers)
    if apply:
        for path in leftovers:      # an earlier run was cut off mid-rmtree: finish it
            shutil.rmtree(path, ignore_errors=True)
    for path in builds:
        if _environment(path):
            # shortcut: a venv in daily use keeps an old mtime, so age cannot tell it from an abandoned one;
            # listed for the user instead of removed. Use atime or a last-sync marker to automate it.
            out["environments"].append({"path": path})
            continue
        newest = _newest(path, deadline)
        if newest is None:
            out["skipped"].append({"path": path, "why": "time"})
            break
        if now - newest < max_age:
            continue
        size = _size(path)
        if apply:
            try:
                _remove(path)
            except OSError as exc:
                out["skipped"].append({"path": path, "why": type(exc).__name__})
                continue
        out["removed"].append({"path": path, "bytes": size})
        out["freed"] += size
        if below():
            break
    for cache in request.get("caches") or ():
        cache = os.path.expanduser(cache)
        if not full() or not os.path.isdir(cache):
            continue
        size = _size(cache)
        if apply:
            shutil.rmtree(cache, ignore_errors=True)
        out["removed"].append({"path": cache, "bytes": size})
        out["freed"] += size
    if request.get("uv") and full():
        uv = shutil.which("uv") or os.path.expanduser("~/.local/bin/uv")
        cache = subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, timeout=30).stdout.strip() \
            if os.path.exists(uv) else ""
        if cache and os.path.isdir(cache):
            size = _size(cache)
            ok = True
            if apply:
                # no --force: a running uv keeps its cache and the cleanup waits for the next turn
                ok = subprocess.run([uv, "cache", "clean"], capture_output=True, timeout=600).returncode == 0
            if ok:
                out["removed"].append({"path": cache, "bytes": size})
                out["freed"] += size
            else:
                out["skipped"].append({"path": cache, "why": "uv busy"})
    out["usage_after"] = _usage(root) if apply else before
    return out


def main(encoded):
    import base64
    request = json.loads(base64.b64decode(encoded).decode("utf-8"))
    started = time.time()
    try:
        result = run(request)
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    result["started"] = started     # the plugin announces only a result newer than its own launch
    print(MARKER + json.dumps(result))


if __name__ == "__main__" and len(sys.argv) > 1:   # under `python3 -c` the plugin calls main() itself
    main(sys.argv[1])
