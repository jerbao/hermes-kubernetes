"""Facts about files on the machine where the agent's commands run, gathered in one pass.

With the local terminal backend this runs in-process. With a remote one (ssh, docker, ...) the
gateway's disk is not where the files are, so ``terminal`` sends this module's source to the
terminal host and runs it there with ``python3``. Standard library only, no package imports, and
every input arrives in one JSON request.

Request keys (all optional):
  cwd        directory that relative paths are joined to
  paths      file or directory paths: realpath, exists, dir, and for a directory whether it
             holds existing source (tracked source inside a repo)
  globs      patterns to expand; each hit is also described under ``paths``
  repos      directories whose git top level is wanted
  tops       also answer ``repos`` for the folders of the source found in ``paths`` and ``globs``
  physical   resolve the links of ``cwd`` before anything is read from it
  roots      paths where the agent looked: is the path a CodeGraph root, and which enclosing
             git repo without an index does it belong to
  folders    directories to look for; those that cannot be entered come back under ``gone``
  scratch    scratch directories, returned as realpaths
  snapshot   a directory: fingerprints of the modified and untracked source files of its repo
  suffixes, names, max_files, max_hash_bytes, max_globs   what counts as source, and the bounds
"""

import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import time

GIT_TIMEOUT = 5.0
MAX_TOPS = 20  # each one runs git; the caller asks again for what is missing
TOPS_BUDGET = 2.0  # chosen, not measured: seconds after which no other git starts for ``tops``


def _git(cwd, *args):
    try:
        # '*' because git only trusts the exact directory named, and cwd is often a subfolder.
        # Read-only commands in this one process; nothing is written to any config.
        run = subprocess.run(
            ["git", "-c", "safe.directory=*", "-C", cwd, *args],
            capture_output=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return run.stdout if run.returncode == 0 else None


def _toplevel(directory):
    out = _git(directory, "rev-parse", "--show-toplevel") if os.path.isdir(directory) else None
    return os.path.realpath(out.decode("utf-8", "replace").strip()) if out else None


def _gone(directory):
    return not (os.path.isdir(directory) and os.access(directory, os.X_OK))


def _is_source(path, suffixes, names):
    return os.path.splitext(path)[1].lower() in suffixes or os.path.basename(path) in names


def _under(path, dirs):
    return any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


def _fingerprint(path, max_bytes):
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):  # opening a FIFO waits for a writer, maybe forever
            return "special:%o:%d" % (stat.S_IFMT(info.st_mode), info.st_rdev)
        if info.st_size > max_bytes:
            return "big:%d:%d" % (info.st_size, info.st_mtime_ns)
        with open(path, "rb") as fh:
            return hashlib.sha1(fh.read()).hexdigest()
    except OSError:
        return None


def _snapshot(directory, suffixes, names, scratch, max_files, max_bytes, track=()):
    top = _toplevel(directory)
    if not top:
        return None
    # staged changes count too: `git apply --3way` (agent_integrate) leaves its files in the index
    changes = _git(top, "diff", "--name-only", "-z", "HEAD") or _git(top, "ls-files", "-m", "-z")
    untracked = _git(top, "ls-files", "-o", "--exclude-standard", "-z")
    if changes is None or untracked is None:
        return None
    listed = changes + b"\0" + untracked
    # a file that left the list may be committed (same content) or reverted (new content): hash it
    out = {path: _fingerprint(path, max_bytes) for path in track}
    for raw in listed.split(b"\0"):
        if not raw:
            continue
        path = os.path.join(top, os.fsdecode(raw))
        if _is_source(path, suffixes, names) and not _under(path, scratch):
            out[path] = _fingerprint(path, max_bytes)
            if len(out) > max_files:
                return None  # too big to fingerprint in time: say nothing rather than guess
    return out


def _has_source(directory, suffixes, names, max_dirs=500):
    """Whether rewriting everything under ``directory`` would touch code that already exists."""
    listed = _git(directory, "ls-files", "-z", "--", ".")
    if listed is not None:  # in a repo only tracked files count: untracked ones are new work
        return any(
            raw and _is_source(os.fsdecode(raw), suffixes, names) for raw in listed.split(b"\0")
        )
    for seen, (_, dirs, files) in enumerate(os.walk(directory)):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
        if any(_is_source(f, suffixes, names) for f in files) or seen >= max_dirs:
            return True  # too big to tell: assume it holds code
    return False


def _codegraph_root(path):
    """The index CodeGraph finds walking up from projectPath, within the path's own git repo:
    an index above a nested repo does not hold that repo's code."""
    for parent in [path, *_parents(path)]:
        if os.path.isdir(os.path.join(parent, ".codegraph")):
            return parent
        if os.path.exists(os.path.join(parent, ".git")):
            return None
    return None


def _search_root(path):
    """The nearest enclosing git repo that has no CodeGraph index (searching it counts as looking)."""
    for parent in [path, *_parents(path)]:
        if not os.path.isdir(os.path.join(parent, ".codegraph")) and os.path.exists(
            os.path.join(parent, ".git")
        ):
            return parent
    return None


def _parents(path):
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            return
        yield parent
        path = parent


def _bracket(match):
    text = match[0]
    if text == "[":
        return "[[]"
    # only the `^` that opens the class negates it: in `[[^]` it is a plain character
    return "[!" + text[2:] if text.startswith("[^") else text


def _literal_brackets(name):
    """``name`` as ``glob`` reads it: ``[^x]`` written ``[!x]``, and each ``[`` that opens no class
    written ``[[]``, because ``glob`` looks for its end every time."""
    end = name.rfind("]") + 1
    # the lookahead keeps a first `]` inside the class, as `glob` does: `[]` alone opens none
    head = re.sub(r"\[(?=([!^]?\]?))\1[^\]]*\]|\[", _bracket, name[:end])
    return head + name[end:].replace("[", "[[]")


def _python_glob(pattern):
    """``pattern`` in the syntax of ``glob``, which lacks ``[^x]`` and ``[[:alpha:]]`` (read as ``?``)."""
    if not re.search(r"\[[:.=]", pattern):
        return "/".join(map(_literal_brackets, pattern.split("/")))
    # the searches below are quadratic in a name; `*` does not match a leading dot, so it stays
    pattern = "/".join(
        ("." if name.startswith(".") else "") + "*" if len(name) > 1000 and "[" in name else name
        for name in pattern.split("/")
    )
    # a class mixed in another way (`[][:alpha:]]`, `[a-[:alpha:]]`) is read as any text, from the
    # first `[` of the name: the match may start inside a class already open (`[^[][:alpha:]`)
    mixed = re.compile(r"\[[!^]?\].*\[[:.=]|-\[[:.=]", re.S)
    pattern = "/".join(
        name[: name.index("[")] + "*" if mixed.search(name) else name for name in pattern.split("/")
    )
    pattern = re.sub(
        r"\[[!^]?(?:[^\]\[/]|\[(?![:.=]))*(?:\[([:.=])[^\]/]*\1\][^\]\[/]*)+\]", "?", pattern
    )
    pattern = re.sub(r"\[[^/]*\[[:.=][^/]*", "*", pattern)
    return "/".join(map(_literal_brackets, pattern.split("/")))


def inspect(request):
    home = os.path.expanduser("~")
    cwd = os.path.expanduser(request.get("cwd") or os.getcwd())
    if request.get("physical"):  # `..` starts in the target of a linked folder
        cwd = os.path.realpath(cwd)
    suffixes = set(request.get("suffixes") or ())
    names = set(request.get("names") or ())
    scratch = [os.path.realpath(os.path.expanduser(d)) for d in request.get("scratch") or ()]

    def absolute(path):
        return os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))

    def describe(real):
        info = {"real": real, "exists": os.path.exists(real), "dir": os.path.isdir(real)}
        if info["dir"]:
            info["has_source"] = _has_source(real, suffixes, names)
        return info

    paths = {
        path: describe(os.path.realpath(absolute(path))) for path in request.get("paths") or ()
    }
    limit = int(request.get("max_globs") or 1000)
    globs = {}
    for pattern in request.get("globs") or ():
        hits = glob.glob(_python_glob(absolute(pattern)))
        globs[pattern] = sorted(map(os.path.realpath, hits))[:limit]
        for hit in globs[pattern]:
            paths.setdefault(hit, describe(hit))
    roots = {}
    for path in request.get("roots") or ():
        real = os.path.realpath(absolute(path))
        roots[path] = {"codegraph": _codegraph_root(real), "search": _search_root(real)}
    repos = {d: _toplevel(absolute(d)) for d in request.get("repos") or ()}
    if request.get("tops"):
        near = [
            i["real"] if i["dir"] else os.path.dirname(i["real"])
            for i in paths.values()
            if i.get("has_source") or (i["exists"] and _is_source(i["real"], suffixes, names))
        ]
        near = [d for d in near if not any(d == s or d.startswith(s + "/") for s in scratch)]
        until = time.monotonic() + TOPS_BUDGET
        for folder in list(dict.fromkeys(near))[:MAX_TOPS]:
            if time.monotonic() >= until:
                break
            if folder not in repos:
                repos[folder] = _toplevel(folder)
    snapshot = request.get("snapshot")
    return {
        "home": home,
        "cwd": os.path.realpath(cwd),
        "cwd_gone": _gone(cwd),
        "gone": [d for d in request.get("folders") or () if _gone(os.path.expanduser(d))],
        "paths": paths,
        "globs": globs,
        "repos": repos,
        "roots": roots,
        "scratch": scratch,
        "snapshot": _snapshot(
            absolute(snapshot),
            suffixes,
            names,
            scratch,
            int(request.get("max_files") or 3000),
            int(request.get("max_hash_bytes") or 2_000_000),
            request.get("track") or (),
        )
        if snapshot
        else None,
    }


def main(encoded):
    import base64

    print(
        "FUNDAMENTUM-PROBE "
        + json.dumps(inspect(json.loads(base64.b64decode(encoded).decode("utf-8"))))
    )
