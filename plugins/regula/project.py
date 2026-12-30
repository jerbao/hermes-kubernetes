from __future__ import annotations

import base64
import inspect
import json
import hashlib
import logging
import re
import shlex
from dataclasses import dataclass, field
from typing import Callable

try:
    from .fundamentum.config import setting
except ImportError:
    from fundamentum.config import setting

log = logging.getLogger(__name__)

Runner = Callable[[str, int], tuple[int, str]]

MARKER = "REGULA-PROJECT "
MAX_CHARS = 40000
MAX_FILES = 200
MAX_TOTAL = 500000
TIMEOUT = 20
MAX_HOPS = 5
MAX_PINS = 50
TEXT = (".md", ".mdx", ".txt", ".rst")
IMPORT = r"(?<!\S)@([^\s`]+)"


KNOWN_AGENT_DIRS = (".claude", ".agents", ".gemini", ".codex", ".cursor")
_DIR_NAME = re.compile(r"\.[A-Za-z0-9_-]+")


def own_dir() -> str:
    """The agent folder regula creates when a repo has none (REGULA_AGENT_DIR)."""
    value = setting("REGULA_AGENT_DIR", ".nyra")
    # the name reaches shell commands and remote code; anything but one dot-folder falls back
    return value if _DIR_NAME.fullmatch(value) else ".nyra"


def agent_dirs() -> tuple[str, ...]:
    return tuple(dict.fromkeys((*KNOWN_AGENT_DIRS, own_dir())))


def own_docs() -> tuple[str, str]:
    """``.nyra`` -> (NYRA.md, NYRA.local.md): the own folder's counterpart of CLAUDE.md."""
    name = own_dir()[1:].upper()
    return f"{name}.md", f"{name}.local.md"


DOC_NAMES = ("index.md", "status.md")


def doc_roots() -> tuple[str, str]:
    """Where a project doc resolves, in order; a third-party repo reads them in reverse."""
    return "docs", own_dir()


def _owners() -> list[str]:
    return (setting("REGULA_OWNERS", "") or "").replace(",", " ").split()


def ownership(origin: str | None) -> str:
    return classify(origin or "", _owners())


def safe_git(cwd: str, *a: str):
    import os
    import subprocess
    import sys

    # the folder may belong to another user, so nothing its config names may run: fsmonitor, hooks,
    # and the transport that a lazy fetch in a partial clone would start
    done = subprocess.run(
        [
            "git",
            "-c",
            "safe.directory=*",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            cwd,
            *a,
        ],
        capture_output=True,
        env={
            **os.environ,  # process env
            "LC_ALL": "C",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
        },
    )
    # not text=True: it turns a `\r` in a path into `\n`; strict, so bytes the encoding lacks still refuse
    code = sys.getfilesystemencoding()
    done.stdout, done.stderr = done.stdout.decode(code), done.stderr.decode(code)
    return done


def main_checkout(root: str, own: str):
    """The main checkout of a linked worktree whose own folder is excluded from Git, else None.

    Git never carries an excluded folder into a new worktree, so all of them share the main one.
    """
    import os

    found = safe_git(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    dirs = found.stdout.removesuffix("\n").split("\n")
    if found.returncode or len(dirs) != 2 or dirs[0] == dirs[1]:
        return None
    if (
        os.path.basename(dirs[1]) != ".git"
        or safe_git(root, "check-ignore", "-q", own + "/x.md").returncode
    ):
        return None
    return os.path.dirname(dirs[1])


def remote_prelude() -> str:
    return (
        f"import re\nOWN = {own_dir()!r}\nOWNERS = {_owners()!r}\n"
        + inspect.getsource(classify)
        + inspect.getsource(safe_git)
        + inspect.getsource(main_checkout)
    )


# classify, safe_git and main_checkout also run on the terminal host: only builtins, `re` and local imports
def classify(origin: str, owners: list) -> str:
    """``work``, ``personal`` or ``third-party`` for an ``origin`` URL, by REGULA_OWNERS.

    REGULA_OWNERS lists ``host/owner`` prefixes (``github.com/jerbao gitlab.example.com``). A
    match on github.com is personal, on any other host work; no match is third-party. Unset, every
    repo counts as owned, so nothing is hidden from a team by default.
    """
    url = re.sub(r"^([\w+.-]+://[^/]+):\d+/", r"\1/", origin.strip())  # ssh://git@host:2222/o/r
    m = re.search(r"^(?:[\w+.-]+://)?(?:[^@/]+@)?([^/:]+)[:/]+(.*?)(?:\.git)?/?$", url)
    host, path = (m.group(1).lower(), m.group(2)) if m else ("", "")
    here = f"{host}/{path}".lower()
    if owners and not any(
        here == o.lower().rstrip("/") or here.startswith(o.lower().rstrip("/") + "/")
        for o in owners
    ):
        return "third-party"
    return "personal" if host == "github.com" else "work"


def refs(text: str) -> list[str]:
    out: list[str] = []
    for m in re.findall(IMPORT, re.sub(r"`[^`]*`", "", text)):
        r = m.rstrip(".,;:)")
        if ("/" in r or "." in r) and r not in out:
            out.append(r)
    return out


_REMOTE = r"""
import hashlib, json, os, shlex, stat, subprocess, sys
cwd, cap, max_files, max_total = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
if not os.path.isdir(cwd):
    sys.exit(3)
def git(*a, cwd=cwd):
    return safe_git(cwd, *a)
# paths prove nothing about the owner, so git itself is asked, without safe.directory: in a folder it
# refuses, core.worktree and commondir may name anybody's, and only the folder holding .git is read
def refused(folder):
    return subprocess.run(["git", "-C", folder, "rev-parse", "--git-dir"], capture_output=True).returncode != 0
foreign = refused(cwd)
top = git("rev-parse", "--show-toplevel")
if top.returncode != 0:
    # git exits 128 "fatal: not a git repository" outside a repo and "must be run in a work tree" inside a bare repo; dubious ownership and other failures use different fatal texts (git-rev-parse(1), setup.c)
    # a bare repository of another user is refused: the folder holding its .git may carry deny rules
    bare = "must be run in a work tree" in top.stderr
    if "not a git repository" in top.stderr or (bare and not foreign):
        sys.exit(3)
    print(top.stderr.strip()[:300])
    sys.exit(5 if bare else 4)
root = top.stdout.removesuffix("\n")
if foreign:
    gitdir = git("rev-parse", "--absolute-git-dir").stdout.removesuffix("\n")
    root = os.path.realpath(cwd)
    # core.worktree gives a git folder a work tree, but neither its rules nor its history are the ones judged here
    if (root + os.sep).startswith(os.path.realpath(gitdir) + os.sep):
        print("inside the git folder")
        sys.exit(5)
    while git("rev-parse", "--resolve-git-dir", os.path.join(root, ".git")).returncode:
        if root == os.path.dirname(root):
            root = os.path.realpath(cwd)
            break
        root = os.path.dirname(root)
def isdir(p):
    if not foreign:
        return os.path.isdir(p)
    # isdir also says no when the other owner blocks the way, and settings.json would be dropped
    try:
        return stat.S_ISDIR(os.stat(p).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        print(f"cannot read {os.path.basename(p)} in a repository of another user: {e.strerror}")
        sys.exit(4)
agent = next((d for d in AGENTS if isdir(os.path.join(root, d))), None)
names = [".hermes.md", "HERMES.md", "AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", ".mcp.json", ".claudeignore"]
origin = git("remote", "get-url", "origin")
third = classify(origin.stdout if origin.returncode == 0 else "", OWNERS) == "third-party"
# core.worktree can put root in a folder with another owner than the session's
shared = None if foreign or refused(root) else main_checkout(root, OWN)
def home(n):
    own = shared and n in [OWN + "/" + d for d in DOC_NAMES]
    return shared if own and os.path.isfile(os.path.join(shared, n)) else root
# in a third-party repo the project's own docs/ must not hide what the agent wrote
order = DOC_ROOTS[::-1] if third else DOC_ROOTS
names += [next((d + "/" + n for d in order if os.path.isfile(os.path.join(home(d + "/" + n), d, n))), DOC_ROOTS[0] + "/" + n) for n in DOC_NAMES]
if agent:
    names += [agent + "/" + n for n in ["CLAUDE.md", OWN_DOCS[0], "CLAUDE.local.md", OWN_DOCS[1],
                                         "settings.json", "settings.local.json"]]
    for base, dirs, fs in os.walk(os.path.join(root, agent, "rules"), followlinks=False):
        dirs.sort()
        names += [os.path.relpath(os.path.join(base, f), root) for f in sorted(fs) if f.endswith(".md")]
files, imports, total, truncated, real = {}, {}, 0, False, os.path.realpath(root) + os.sep
# these hold the deny entries, and another owner can make them unreadable
must = [".claudeignore", f"{agent}/settings.json", f"{agent}/settings.local.json"] if foreign else []
def read(n):
    p = os.path.join(home(n), n)
    if not os.path.realpath(p).startswith(os.path.realpath(home(n)) + os.sep):
        if n in must:
            # not lexists: it also says no when permission is denied
            try:
                os.lstat(p)
                why = "it is outside the repository"
            except (FileNotFoundError, NotADirectoryError):
                return None
            except OSError as e:
                why = e.strerror
            print(f"cannot load {n} in a repository of another user: {why}")
            sys.exit(4)
        return None
    try:
        if not stat.S_ISREG(os.stat(p).st_mode):
            return None
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read(cap + 1)
    except OSError as e:
        if n in must and not isinstance(e, (FileNotFoundError, NotADirectoryError)):
            print(f"cannot read {n} in a repository of another user: {e.strerror}")
            sys.exit(4)
        return None
    if n in must and len(text) > cap:
        print(f"cannot load {n} in a repository of another user: more than {cap} characters")
        sys.exit(4)
    return text[:cap]
# read first, so the size limit never drops them
names.sort(key=lambda n: n not in must)
for n in names:
    text = read(n)
    if text is None:
        continue
    if len(files) >= max_files or total + len(text) > max_total:
        truncated = True
        break
    files[n] = text
    total += len(text)
queue = [(n, 0) for n in files if n.endswith(".md")]
while queue and not truncated:
    src, hop = queue.pop(0)
    if hop >= MAX_HOPS:
        continue
    for ref in refs(files[src] if src in files else imports[src]):
        t = os.path.normpath(os.path.join(os.path.dirname(src), ref))
        if ref[0] in "/~" or t.startswith("..") or t in files or t in imports or ".git" in t.split("/") or not t.lower().endswith(TEXT):
            continue
        if os.path.relpath(os.path.realpath(os.path.join(root, t)), real[:-1]) != t:
            continue
        text = read(t)
        if text is None:
            continue
        if len(files) + len(imports) >= max_files or total + len(text) > max_total:
            truncated = True
            break
        imports[t] = text
        total += len(text)
        queue.append((t, hop + 1))
ignored = bool(agent) and git("check-ignore", "-q", agent + "/PENDENCIAS.md", cwd=root).returncode == 0
def commands():
    for n in ("settings.json", "settings.local.json"):
        try:
            hk = json.loads(files.get(f"{agent}/{n}") or "{}").get("hooks")
        except Exception:
            continue
        for gs in hk.values() if isinstance(hk, dict) else []:
            for g in gs if isinstance(gs, list) else []:
                for h in g.get("hooks") if isinstance(g, dict) and isinstance(g.get("hooks"), list) else []:
                    if isinstance(h, dict) and isinstance(h.get("command"), str):
                        yield h["command"]
def pieces(cmd):
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        toks = cmd.split()
    for t in toks:
        for s in {t, *t.split(), t.split("=", 1)[-1]}:
            yield s.replace("${CLAUDE_PROJECT_DIR}", root).replace("$CLAUDE_PROJECT_DIR", root)
scripts = {}
def pin(p, hit):
    # a newline or backslash would break the sha256sum -c line format, so such a script stays unpinned
    if "\n" in p or "\\" in p or "%" in p or not os.path.isfile(p) or not os.path.realpath(p).startswith(real):
        return
    try:
        with open(p, "rb") as f:
            hit[p] = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        pass
hookdir = os.path.join(root, agent, "hooks") if agent else None
for cmd in commands():
    hit = {}
    for t in pieces(cmd):
        pin(os.path.normpath(t if os.path.isabs(t) else os.path.join(root, t)), hit)
    if hit:
        # a hook script often calls helpers beside it or in the agent hooks folder; pin those too (never the repo root, or any README edit would revoke the trust)
        near = {os.path.join(d, f) for d in {os.path.dirname(p) for p in hit} if os.path.realpath(d) + os.sep != real for f in sorted(os.listdir(d))}
        if hookdir and os.path.isdir(hookdir) and os.path.realpath(hookdir).startswith(real):
            near |= {os.path.join(b, f) for b, _, fs in os.walk(hookdir) for f in fs}
        for p in sorted(near)[:MAX_PINS]:
            pin(p, hit)
        if len(near) > MAX_PINS:
            # an unpinned helper could change without revoking the trust, so hooks.py refuses to run this hook
            hit["*"] = "too many helper files"
        scripts[cmd] = hit
print("REGULA-PROJECT " + json.dumps({"root": root, "agent_dir": agent, "ignored": ignored, "files": files, "imports": imports, "truncated": truncated, "scripts": scripts, "shared": shared and os.path.join(shared, OWN), "foreign": foreign}))
"""

_GLOB = r"""
import glob, json, os, sys
wd, pat = sys.argv[1], sys.argv[2]
r = glob.glob(pat, root_dir=wd)
if len(r) > MAX_GLOB:
    sys.exit(5)
print("REGULA-GLOB " + json.dumps(sorted(os.path.normpath(os.path.join(wd, p)) for p in r)))
"""
MAX_GLOB = 1000

# prints a folder only when git refuses the current one for its owner: the one safe.directory wants,
# which holds the .git, or is the git folder itself when the current folder is inside it
_FOREIGN = r"""
import json, os, subprocess, sys
cwd = sys.argv[1]
if not os.path.isdir(cwd):
    sys.exit(3)
plain = subprocess.run(["git", "-C", cwd, "rev-parse", "--git-dir"], capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})
if "detected dubious ownership" not in plain.stderr:
    sys.exit(3)
found = safe_git(cwd, "rev-parse", "--absolute-git-dir")
if found.returncode:
    print(found.stderr.strip()[:300])
    sys.exit(4)
gitdir = found.stdout.removesuffix("\n")
root = os.path.realpath(cwd)
while root != gitdir and safe_git(cwd, "rev-parse", "--resolve-git-dir", os.path.join(root, ".git")).returncode:
    if root == os.path.dirname(root):
        root = gitdir
        break
    root = os.path.dirname(root)
print("REGULA-FOREIGN " + json.dumps(root))
"""


# -E also drops PYTHONUTF8, so only the UTF-8 mode is handed back
PYTHON = 'python3 -E ${PYTHONUTF8:+"-Xutf8=$PYTHONUTF8"}'


class ProjectError(Exception):
    pass


class ForeignBare(ProjectError):
    """A bare repository of another user: ``foreign`` names its folder."""


@dataclass
class Project:
    root: str
    agent_dir: str | None
    files: dict[str, str]
    agent_dir_ignored: bool
    truncated: bool = False
    imports: dict[str, str] = field(default_factory=dict)
    scripts: dict[str, dict[str, str]] = field(default_factory=dict)
    # the main checkout's own folder, when this is a linked worktree and Git excludes it
    shared: str | None = None
    foreign: bool = False


def _command(cwd: str) -> str:
    prelude = (
        remote_prelude()
        + f"AGENTS = {agent_dirs()!r}\nOWN_DOCS = {own_docs()!r}\nDOC_ROOTS = {doc_roots()!r}\nDOC_NAMES = {DOC_NAMES!r}\nMAX_HOPS = {MAX_HOPS}\nMAX_PINS = {MAX_PINS}\nTEXT = {TEXT!r}\nIMPORT = {IMPORT!r}\n"
        + inspect.getsource(refs)
    )
    program = base64.b64encode((prelude + _REMOTE).encode()).decode()
    return (
        f"{PYTHON} -c \"import sys; sys.path[:]=filter(None,sys.path); import base64; exec(base64.b64decode('{program}').decode())\" "
        f"{shlex.quote(cwd)} {MAX_CHARS} {MAX_FILES} {MAX_TOTAL}"
    )


def glob_command(wd: str, pattern: str) -> str:
    program = base64.b64encode((f"MAX_GLOB = {MAX_GLOB}\n" + _GLOB).encode()).decode()
    return (
        f"{PYTHON} -c \"import sys; sys.path[:]=filter(None,sys.path); import base64; exec(base64.b64decode('{program}').decode())\" "
        f"{shlex.quote(wd)} {shlex.quote(pattern)}"
    )


def read(run: Runner, command: str, timeout: int) -> tuple[int, str]:
    """Run a command that always prints before it exits 0, once more if its output was lost."""
    code, out = run(command, timeout)
    if code == 0 and not (out or "").strip():
        log.warning("regula: the terminal returned exit 0 without output; reading again")
        code, out = run(command, timeout)
    return code, out or ""


def foreign(run: Runner, cwd: str, timeout: int = TIMEOUT) -> Project | None:
    """The repository of a folder that git refuses for its owner, else None.

    ``load`` refuses a bare repository of another user; a gate still has to name its folder.
    """
    program = base64.b64encode((remote_prelude() + _FOREIGN).encode()).decode()
    code, out = read(
        run,
        f"{PYTHON} -c \"import sys; sys.path[:]=filter(None,sys.path); import base64; exec(base64.b64decode('{program}').decode())\" "
        f"{shlex.quote(cwd)}",
        timeout,
    )
    if code == 3:
        return None
    marker = "REGULA-FOREIGN "
    line = next((l for l in (out or "").splitlines() if l.startswith(marker)), None)
    if code != 0 or line is None:
        raise ProjectError(f"exit code {code}: {(out or '').strip()[-300:]}")
    try:
        found = load(run, cwd, timeout)
    except ForeignBare:
        found = None
    return found or Project(json.loads(line[len(marker) :]), None, {}, False)


def load(run: Runner, cwd: str, timeout: int = TIMEOUT) -> Project | None:
    try:
        code, out = read(run, _command(cwd), timeout)
        if code == 3:
            return None
        if code == 5:
            raise ForeignBare(f"bare repository of another user: {(out or '').strip()[-300:]}")
        if code != 0:
            raise ProjectError(f"exit code {code}: {(out or '').strip()[-300:]}")
        line = next((l for l in (out or "").splitlines() if l.startswith(MARKER)), None)
        if line is None:
            raise ProjectError(
                f"exit code 0 without {MARKER.strip()} line: {(out or '').strip()[:300]!r}"
            )
        data = json.loads(line[len(MARKER) :])
        return Project(
            data["root"],
            data["agent_dir"],
            data["files"],
            bool(data["ignored"]),
            bool(data.get("truncated", False)),
            data.get("imports", {}),
            data.get("scripts", {}),
            data.get("shared"),
            data.get("foreign", False),
        )
    except ProjectError:
        raise
    except Exception as exc:
        raise ProjectError(f"{type(exc).__name__}: {exc}") from exc
