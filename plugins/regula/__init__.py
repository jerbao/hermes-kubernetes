from __future__ import annotations

import contextlib
import fnmatch
import functools
import hashlib
import inspect
import json
import logging
import os
import posixpath
import re
import secrets
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import board_notify, context, gate, hooks, mcp_servers, permissions, project
from .fundamentum import audit, config

try:
    from .fundamentum import shell
except ImportError:
    from fundamentum import shell

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_TOUCHED: dict[tuple[str, str], set[str]] = {}
_SENT: dict[str, str] = {}
_CACHE: dict[str, tuple[str, project.Project]] = {}
_RULES: dict[str, tuple[project.Project, permissions.Rules]] = {}
# keys (`_slot`) whose old rules may only add a block or an ask, after a refused reload of another owner's repository or a lost one where a shared remote terminal stands; trusted hooks of the loaded version still run
_STALE: set[str] = set()
# what was cached when a turn was lost without knowing where the shared remote terminal stood: a session without a recorded folder loads it again
_UNSURE: dict[str, project.Project] = {}
_FAILED: dict[tuple[str, str], tuple[float, str, float]] = {}  # (when, error, window in s)
_COLD_TIMEOUT = 10  # Hermes pre_tool_call limit is plugins.hook_callback_timeout, default 30 s (hermes_cli/plugins_dispatch.py:183)
_FAIL_TTL = 30  # cap of a cached failure's window
# chosen, not measured: a load that failed in under 1 s is cheap to retry, so it is not cached; a slower one is
# blocked for 2x its cost, doubling on each consecutive failure of the same project up to _FAIL_TTL
_FAIL_MIN_COST = 1.0
_PATH_TOOLS = {"read_file", "write_file", "patch"}
_GATED = _PATH_TOOLS | {"terminal", "search_files", "execute_code", "process_manage"}
_SHELL = {"terminal", "execute_code", "process_manage"}
_DEADLINE = 25  # under Hermes' 30 s hook limit (hermes_cli/plugins_dispatch.py:26-44, 299-312)
NOTES_FLOOR = 4000
_GLOB_TIMEOUT = 10
_HOOK_SPARE = (
    10  # chosen, not measured: what the configured folder's check leaves for PreToolUse hooks
)
_ANSWER = "REGULA-PWD"  # the line around the folders `_abs` asks a shared remote terminal for
_RESOLVED: dict[tuple[str, str], str] = {}
_ASKED: dict[tuple[str, str], float | None] = {}  # deadline of the hook call that filled _RESOLVED
_STATE_FILES = ("OFF", "SHADOW", "trust.json")
_META_CMDS = {"chmod", "chown", "chgrp", "chattr", "setfacl", "ln", "link", "mkfifo", "mknod"}
_POD_HOME = (
    "/opt/data"  # root of `runtime exec|put --scope state` (hermes_kubernetes/operations/server.py)
)
_NO_CWD = "/.unknown-cwd"  # relative paths still resolve, so the by-name check sees them
_SSH_VALUED = set("BbcDEeFIiJLlmOoPpQRSWw")
_CODE_WRITE = re.compile(
    r"""['"][wax]b?\+?['"]|\.write_(?:text|bytes)\(|\b(?:touch|unlink|remove|rename|replace|rmtree|mkdir|makedirs|truncate)\("""
)
_INFRA = (
    "regula: project permissions could not be loaded",
    "regula: project hooks failed",
    "regula: could not evaluate permissions",
    gate.INFRA,
)
_FOLDER = "regula: blocked: the folder"  # outside _INFRA: shadow must not lift it
_STAMP = (
    # the same root as project.load; `$c` and `$o` change when safe.directory admits cwd or root
    r"cd {cwd} && c=$(git rev-parse --git-dir >/dev/null 2>&1; echo $?) && "
    r'g=$(git -c "safe.directory=*" rev-parse --absolute-git-dir) && '
    r'r=$(git -c "safe.directory=*" rev-parse --show-toplevel) && '
    r'{{ [ "$c" = 0 ] || '
    r'{{ r=$(pwd -P); while [ ! -e "$r/.git" ] && [ ! -L "$r/.git" ] && [ "$r" != "$g" ] && [ "$r" != / ]; '
    r'do r=$(dirname "$r"); done; [ "$r" != / ] || r=$(pwd -P); }}; }} && cd "$r" && {{ '
    r'o=$(git rev-parse --git-dir >/dev/null 2>&1; echo $?) ; echo "$c $o" ; '
    r'find . -maxdepth 1 \( -name "*.md" -o -name .mcp.json -o -name .claudeignore \) -printf "%p %T@ %s\n" ; '
    r'm=$(dirname "$(git -c "safe.directory=*" rev-parse --path-format=absolute --git-common-dir)") ; '
    r'find {dirs} -type f -printf "%p %T@ %s\n" 2>/dev/null ; }} | sort | cksum'
)
_REPO_VERBS = {
    "gh": {"create", "fork", "rename", "delete"},
    "glab": {"create", "fork", "transfer", "delete"},
}
_API_CREATES = re.compile(
    r"^/?(?:user|orgs/[^/]+)/repos/?$|^/?repos/[^/]+/[^/]+/(?:forks|generate|transfer)/?$"
    r"|^/?(?:api/v4/)?projects(?:/user/[^/]+|/[^/]+/(?:fork|transfer))?/?$"
)
# deleting a GitLab group deletes its projects
_API_REPO = re.compile(r"^/?(?:repos/[^/]+/[^/]+|(?:api/v4/)?(?:projects|groups)/[^/]+)/?$")
_GH_MUTATION = re.compile(
    r"\b(?:createRepository|updateRepository|cloneTemplateRepository|transferRepository)\b"
)
_SKILLS = (
    (
        "brainstorming",
        "Turn an idea into an approved design before any code; spec goes to the project docs root.",
    ),
    (
        "writing-plans",
        "Write a step-by-step implementation plan from an approved spec, before touching code.",
    ),
    (
        "grilling",
        "Stress-test a plan or idea in rounds of clarify questions until no decision is left open.",
    ),
)
# options that take a value, per launcher: (short letters, long names)
_LAUNCHERS = {
    "sudo": (
        "ughpCDRrtTU",
        {
            "--user",
            "--group",
            "--host",
            "--prompt",
            "--chdir",
            "--chroot",
            "--role",
            "--type",
            "--other-user",
            "--close-from",
            "--command-timeout",
        },
    ),
    "doas": ("uC", set()),
    "env": ("uCS", {"--unset", "--chdir", "--split-string"}),
    "xargs": (
        "adEILnPs",
        {
            "--arg-file",
            "--delimiter",
            "--eof",
            "--replace",
            "--max-lines",
            "--max-args",
            "--max-procs",
            "--max-chars",
            "--process-slot-var",
        },
    ),
}
_FORGES = {"gh", "glab"}
# subcommands that post or edit text; `gh pr create` stays with the PR gate (gate._pr)
_POSTS = {
    "gh": {"issue": {"create", "comment", "edit"}, "pr": {"comment", "review", "edit"}},
    "glab": {"issue": {"create", "note", "update"}, "mr": {"note", "update"}},
}
_CONTENT = {
    "issues",
    "pulls",
    "comments",
    "reviews",
    "discussions",
    "notes",
    "merge_requests",
    "events",
    "replies",
}
_CONTENT_MUTATION = re.compile(
    r"\b(?:add|create|update)\w*(?:Comment|Issue|Review|Discussion|PullRequest|Note)\w*\b"
)
_MCP_WRITE = re.compile(r"(?:^|_)(?:create|add|update|edit|post|reply|write|submit|publish)(?:_|$)")
_MCP_CONTENT = re.compile(
    r"(?:^|_)(?:issue|note|comment|discussion|review|thread)s?(?:_|$)|^update_(?:pull|merge)_request$"
)
_REPO_MSG = "Creating, publishing or deleting a repository needs the user: "
_POST_MSG = "Posting or editing text on a forge needs the user: "


def _launched(words: list[str]) -> list[str]:
    words = permissions._strip(words)
    while words and posixpath.basename(words[0]) in _LAUNCHERS:
        short, long = _LAUNCHERS[posixpath.basename(words[0])]
        rest, split = words[1:], []
        while rest and rest[0].startswith("-") and rest[0] != "-":
            flag, rest = rest[0], rest[1:]
            if flag == "--":
                break
            value = None
            if flag.startswith("--"):
                flag, eq, value = flag.partition("=")
                if not eq and flag in long:
                    value, rest = (rest[0], rest[1:]) if rest else ("", rest)
                elif not eq:
                    value = None
            else:
                at = next((i for i, c in enumerate(flag[1:], 1) if c in short), None)
                if at is not None:
                    value = flag[at + 1 :] or None
                    if value is None:
                        value, rest = (rest[0], rest[1:]) if rest else ("", rest)
                    flag = flag[: at + 1]
            if value is not None and (
                flag == "--split-string"
                or posixpath.basename(words[0]) == "env"
                and flag[-1:] == "S"
                and not flag.startswith("--")
            ):
                split = permissions._lex(value, False)
        words = permissions._strip(split + rest)
    return words


def _gh_args(words: list[str]) -> list[str] | None:
    if not words or posixpath.basename(words[0]) not in _FORGES:
        return None
    return gate._gh(words)[0][1:]


def _posts(prog: str, w: list[str]) -> bool:
    if w[:1] != ["api"]:
        return len(w) > 1 and w[1] in _POSTS[prog].get(w[0], ())
    endpoint, writes, fields, unseen, _ = gate._api([prog, *w])
    if endpoint.rstrip("/").split("/")[-1] == "graphql":
        return unseen or any(_CONTENT_MUTATION.search(v) for v in fields)
    # the last named segment says what is written: .../issues/1/comments yes, .../issues/1/labels/x no
    named = [s for s in endpoint.split("?")[0].split("/") if s and not s.isdigit()]
    return writes and bool(named) and named[-1] in _CONTENT


def _publishes(prog: str, w: list[str]) -> bool:
    if w[:1] == ["repo"] or (prog == "glab" and w[:1] == ["project"]):
        if w[1:2] == ["edit"]:
            return any(x.startswith("--visibility") for x in w)
        return len(w) > 1 and w[1] in _REPO_VERBS[prog]
    if w[:1] != ["api"]:
        return False
    endpoint, writes, fields, unseen, method = gate._api([prog, *w])
    endpoint, _, query = endpoint.partition("?")
    fields = fields + query.split("&")  # GitLab also reads the fields of a write from the URL
    if endpoint.rstrip("/").split("/")[-1] == "graphql":
        # a query or body read from a file cannot be inspected, so it is treated as a possible mutation
        return unseen or any(_GH_MUTATION.search(v) or v.startswith("query=@") for v in fields)
    if not writes:
        return False
    if _API_CREATES.search(endpoint):
        return True
    sets_visibility = any(re.match(r"(?:private|visibility)=", v) for v in fields)
    return bool(_API_REPO.search(endpoint) and (sets_visibility or unseen or method == "DELETE"))


def _publication(tool_name: str, args: Any) -> str | None:
    # GitHub never creates a repository on `git push` (a push to a missing repository is refused), so creation,
    # transfer and visibility always go through `gh`
    # shortcut: reads the literal command only (a variable, alias or execute_code subprocess passes); needs an OS sandbox to close
    if tool_name.startswith("mcp__"):
        action = tool_name.rsplit("__", 1)[-1].lower()
        return (
            _POST_MSG + tool_name
            if _MCP_WRITE.search(action) and _MCP_CONTENT.search(action)
            else None
        )
    if not isinstance(args, dict):
        return None
    if tool_name == "terminal":
        text = args.get("command")
    elif tool_name == "process_manage" and args.get("action") in ("write", "submit"):
        text = args.get("data")  # typed into a shell that is already open
    else:
        return None
    parts, current = [], []
    for token in permissions._lex(str(text or ""), True) + [";"]:
        if token and set(token) <= set(";&|()\n"):
            if current:
                parts.append(current)
            current = []
        else:
            current.append(token)
    for part in parts:
        head = _launched(part)
        inner_command = head and permissions._payload(head)
        if inner_command:
            inner = _publication("terminal", {"command": inner_command})
            if inner:
                return inner
            continue
        w = _gh_args(head)
        if w is not None:
            if _publishes(posixpath.basename(head[0]), w):
                return _REPO_MSG + shlex.join(part)
            if _posts(posixpath.basename(head[0]), w):
                return _POST_MSG + shlex.join(part)
            continue
        # an option the launcher table does not know can hide the program, so a publishing forge call anywhere
        # after a launcher asks
        bare = permissions._strip(part)
        if bare and posixpath.basename(bare[0]) in _LAUNCHERS:
            for i in range(1, len(bare)):
                g = _gh_args(bare[i:])
                if g is None:
                    continue
                prog = posixpath.basename(bare[i])
                if _publishes(prog, g):
                    return _REPO_MSG + shlex.join(part)
                if _posts(prog, g):
                    return _POST_MSG + shlex.join(part)
    # an expansion that prints nothing still names a file: `query=$x@q.gql`
    if isinstance(text, str) and gate.unread_query(text):
        # not the command: the rest of it may hold a secret or push `gh` out of the approval card
        return _REPO_MSG + "gh api graphql, with a query this check cannot read"
    return None


def _cwd(task_id: str) -> str | None:
    from tools.terminal_tool import tool_session_cwd

    from .fundamentum.terminal import session_folder

    if not _live(task_id):
        return tool_session_cwd(task_id)
    env = _active_env(task_id)
    folder = session_folder(task_id, env)
    if not _local() or folder.startswith("~") or os.path.isdir(folder):
        return folder
    from tools.environments.local import _resolve_local_initial_cwd, _resolve_safe_cwd
    from tools.terminal_tool import _get_env_config

    if not folder:  # unknown: `_adrift` lets only a lone `cd` get here
        folder = getattr(env, "cwd", None) or _resolve_local_initial_cwd(
            _get_env_config().get("cwd") or ""
        )
    return _resolve_safe_cwd(folder)  # where Hermes runs the command when the folder is gone


_LOST = (
    "regula: the session's folder was deleted or is not a full path, so the project rules for this "
    "call cannot be told; run `cd /a/folder/that/exists` alone in the terminal, then repeat the call"
)
_MOVED = (
    "regula: this terminal stands in another folder, so a relative path here does not start from this "
    "session's folder; pass a full path, or run `cd /the/folder` alone in the terminal first"
)


def _adrift(tool_name: str, args: Any, task_id: str) -> str:
    """Why the rules for this call cannot be told from the session's local folder, else ""."""
    if tool_name not in _GATED or not isinstance(args, dict):
        return ""
    if tool_name == "process_manage" and args.get("action") not in ("write", "submit"):
        return ""
    try:
        if not _local():
            return ""
        from .fundamentum.terminal import session_folder, terminal_moved

        env = _active_env(task_id)
        folder = session_folder(task_id, env)
        moved = terminal_moved(task_id, folder, env)
    except Exception:
        return ""  # `_rules` asks the same question and refuses the call
    workdir = str(args.get("workdir") or "")
    if not folder.startswith("~") and not os.path.isdir(folder):
        # each tool falls back to a different folder, so nothing else is accepted, full paths included
        way_out = (
            tool_name == "terminal"
            and not workdir
            and not args.get("background")
            and re.fullmatch(
                r"""\s*cd[ \t]+(?:~|~?/[\w/~.+@-]*|'/[^'\n]*'|"/[^"$`\\\n]*")\s*""",
                str(args.get("command") or ""),
            )
        )
        return "" if way_out else _LOST
    if not moved:
        return ""
    # these two start from where another session left the shared terminal, not from the session's folder
    if tool_name == "terminal":
        paths = [workdir] if workdir else []
    elif tool_name == "search_files":  # Hermes splits one string into several paths
        paths = re.split(r"[\s,]+", str(args.get("path") or "."))
    else:
        return ""
    return "" if all(p == "~" or p.startswith(("/", "~/")) for p in paths) else _MOVED


def _active_env(task_id: str) -> Any:
    """The terminal already open for this task, or None: asking for the folder must not open one."""
    try:
        from tools.terminal_tool_lifecycle import get_active_env
    except ImportError:
        return None
    return get_active_env(task_id or "default")


def _local() -> bool:
    from tools.terminal_tool import _get_env_config

    return (_get_env_config().get("env_type") or "local") == "local"


def _live(task_id: str) -> bool:
    # creating a remote terminal can take over a minute, past Hermes' 30 s hook limit
    try:
        from tools.terminal_tool_lifecycle import get_active_env
    except ImportError:
        return True
    return _local() or get_active_env(task_id or "default") is not None


def _budget(deadline: float | None, stage: int) -> int:
    if deadline is None:
        return stage
    left = deadline - time.monotonic()
    if left < 1:
        raise project.ProjectError("hook time budget used")
    return int(min(stage, left))


def _bounded(run: project.Runner, deadline: float | None) -> project.Runner:
    return lambda command, timeout: run(command, _budget(deadline, timeout))


# shortcut: the old import path and the local fallback below only matter while the core has no
# without_file_sync (v0.23.6 and main still lack it); drop both, and the ops argument, once
# terminal_backends.file_sync exposes it.
def _without_file_sync(ops=None):
    try:
        from terminal_backends.file_sync import without_file_sync

        return without_file_sync()
    except ImportError:
        pass
    try:
        from tools.environments.file_sync import without_file_sync

        return without_file_sync()
    except ImportError:
        pass
    manager = getattr(getattr(ops, "env", None), "_sync_manager", None)
    if manager is None:
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def _skip():
        real, owner = manager.sync, threading.current_thread()

        def sync(*args, **kwargs):
            if threading.current_thread() is not owner:
                return real(*args, **kwargs)

        manager.sync = sync
        try:
            yield
        finally:
            manager.sync = real

    return _skip()


def _runner(task_id: str, cwd: str | None) -> project.Runner:
    from tools.file_tools import _get_file_ops

    ops = _get_file_ops(task_id or "default")
    local = _local()

    def run(command: str, timeout: int) -> tuple[int, str]:
        if local:
            done = subprocess.run(
                ["sh", "-c", command], capture_output=True, text=True, timeout=timeout, cwd=cwd
            )
            return done.returncode, done.stdout
        with _without_file_sync(ops):  # only reads the repo, no need to sync the data folder first
            # without cwd Hermes runs `cd <env.cwd> || exit 126`, blocking every tool once that dir is gone
            kw = {} if cwd is None else {"cwd": "/"}
            prev = getattr(ops.env, "cwd", None)
            try:
                result = ops._exec(command, timeout=timeout, **kw)
            finally:
                if (
                    kw
                ):  # the cwd marker would move the session's env.cwd to wherever this read ended
                    ops.env.cwd = prev
        return result.exit_code, result.stdout

    return run


def _abs(
    task_id: str,
    cwd: str,
    run: bool = True,
    deadline: float | None = None,
    named: bool = False,
) -> str | None:
    """`named`: the call itself asked for this folder, so no other one can answer for it."""
    from tools.terminal_tool import tool_session_cwd

    full = posixpath.isabs(cwd)
    if full:
        # without a record a remote shell stands in the target of a link, and `..` starts there
        if _local() or not _live(task_id) or tool_session_cwd(task_id) or cwd != _cwd(task_id):
            return cwd
    key = (task_id, cwd)
    # a link can change target while the terminal stands still: the answer serves one hook call
    once = cwd != "~" and not _local() and not tool_session_cwd(task_id)
    with _LOCK:
        hit = _RESOLVED.get(key)
        if run and once and (deadline is None or _ASKED.get(key) != deadline):
            hit = None
    if hit or not run:
        return hit or (cwd if full else None)
    # `~` stays unquoted so the remote shell expands it (tools/terminal_tool.py:752)
    target = (
        "~"
        if cwd == "~"
        else "~/" + shlex.quote(cwd[2:])
        if cwd.startswith("~/")
        else shlex.quote(cwd)
    )
    # a remote ops._exec already cd's into env.cwd (tools/file_operations.py:229-239), so a relative cwd needs `pwd` only
    bare = target == shlex.quote(cwd) and cwd != "~" and not full
    cd = "" if bare and not _local() else f"cd {target} && "
    # a `~` folder the terminal stands in may be gone, and a command cannot start there
    homed = named and target.startswith("~")
    run_pwd = _bounded(_runner(task_id, "/" if full or homed else None), deadline)
    # in a subshell: Hermes adopts the folder a command ends in, and a second read would start there
    pwd = "pwd" if tool_session_cwd(task_id) else "pwd -P"
    # one round trip also caches the home, so a later `~` check costs no extra cold call; a full path
    # does without it, or a missing home would read as a deleted folder
    # the dot keeps a space at the end of the name from being trimmed on the way
    tail = " && echo ." if full else " && cd ~ && pwd"
    # a shared remote terminal may stand in the target of a linked home: both names of it are kept
    both = not full and not _local() and not tool_session_cwd(task_id)
    if both:
        pwd = f"echo {_ANSWER} && {pwd}"
        tail += f" && {{ pwd -P || :; }} && echo {_ANSWER}"
    # a configured folder that is gone or cannot be read leaves where the terminal stands; a full path
    # the call names stands for itself
    at = (cwd if full else None) if named else _stands(task_id) if once else None
    try:
        code, out = project.read(run_pwd, f"({cd}{pwd}{tail})", _COLD_TIMEOUT)
    except Exception:
        if not at:
            raise
        code, out = None, ""
    lines = (out or "").rstrip("\n").split("\n")
    if both and lines.count(_ANSWER) == 2:  # a login shell may print before and after it
        first = lines.index(_ANSWER) + 1
        lines = lines[first : lines.index(_ANSWER, first)]
    real = lines.pop() if both and code == 0 and len(lines) > 2 else ""
    path, home = (lines[-2], lines[-1]) if code == 0 and len(lines) >= 2 else ("", "")
    if real and (len(lines) > 2 or not posixpath.isabs(real)):  # a line break in a name
        path = ""
    if homed and code == 1:  # a deleted folder: where it was
        with _LOCK:
            at = _RESOLVED.get(key)
    if full:
        home = None
        if code == 1:
            path = at or cwd  # exit 1: a deleted folder
    if not posixpath.isabs(path) or home is not None and not posixpath.isabs(home):
        if not at:
            raise project.ProjectError(f"cannot resolve session cwd {cwd!r}")
        path, home = at, None
    with _LOCK:
        _RESOLVED[key] = path
        _ASKED[key] = deadline
        if home:
            _RESOLVED[(task_id, "~")] = home
            if posixpath.isabs(real):
                _RESOLVED[(task_id, "~/.")] = real
    return path


def _entered(task_id: str, workdir: str, deadline: float) -> str:
    """The folder the host enters for a call's `workdir`; its text when the host does not tell."""
    workdir = workdir.strip()  # Hermes trims it too
    try:
        if workdir == "~" or workdir.startswith("~/"):
            return _abs(task_id, workdir, True, deadline, True) or workdir
        if posixpath.isabs(workdir):
            run = _bounded(_runner(task_id, "/"), deadline)
            ask = f"(cd {shlex.quote(workdir)} && pwd -P && echo .)"
            code, out = project.read(run, ask, _COLD_TIMEOUT)
            lines = (out or "").rstrip("\n").split("\n")
            if code == 0 and len(lines) >= 2 and posixpath.isabs(lines[-2]):
                return lines[-2]
    except Exception as exc:
        log.warning("regula: workdir judged by its text: %s", exc)
    return workdir


def _slot(cwd: str, at: str | None) -> str:
    """Key of `cwd` in _CACHE, _RULES, _STALE and _FAILED. What was read of the configured folder with a
    shared remote terminal elsewhere has its own, so it never answers for a call that runs there.
    `at`: what `_stands` said when the hook began; another session may move the terminal meanwhile."""
    return cwd if at in (None, cwd) else f"configured:{cwd}"


def _keep(slot: str, stamp: str, found: project.Project) -> None:
    """Cache what was just read; the caller holds `_LOCK`."""
    # a link gives one repository two names: the other one must not answer with older rules
    if posixpath.isabs(slot):
        for k, v in list(_CACHE.items()):
            if posixpath.isabs(k) and v[1].root == found.root and v[1] != found:
                _CACHE[k] = ("", found)
    _CACHE[slot] = (stamp, found)
    _STALE.discard(slot)
    _UNSURE.pop(slot, None)


def _load(run: project.Runner, cwd: str, slot: str = "") -> project.Project | None:
    slot = slot or cwd
    docs = (f"{d}/{n}" for d in project.doc_roots() for n in project.DOC_NAMES)
    # a linked worktree reads an excluded own folder from the main checkout, `$m` in _STAMP
    main = (f'"$m"/{project.own_dir()}/{n}' for n in project.DOC_NAMES)
    watched = " ".join((*project.agent_dirs(), *docs, *main))
    with _LOCK:
        hit = _CACHE.get(slot)
    stamp = ""
    # the stamp does not follow links, so another owner's repository is loaded again every turn
    if not (hit and hit[1].foreign):
        code, out = run(_STAMP.format(cwd=shlex.quote(cwd), dirs=watched), project.TIMEOUT)
        stamp = out.strip() if code == 0 else ""
    if hit and stamp and hit[0] == stamp:
        with _LOCK:
            _STALE.discard(slot)
            _UNSURE.pop(slot, None)
        return hit[1]
    try:
        found = project.load(run, cwd)
    except project.ProjectError:
        # old rules would miss what another owner added; the next call loads again or refuses
        if hit and hit[1].foreign:
            with _LOCK:
                _STALE.add(slot)
        raise
    if found is None:
        if slot != cwd:
            # the configured folder is no longer a repository: its old rules must not refuse from outside
            with _LOCK:
                _CACHE.pop(slot, None)
                _STALE.discard(slot)
        return None
    with _LOCK:
        _keep(slot, stamp, found)
    return found


def _fire(
    event: str,
    task_id: str,
    session_id: str,
    cold: bool = False,
    deadline: float | None = None,
    stands: str | None = None,
    **extra: Any,
) -> dict[str, str] | None:
    """`stands`: what `_stands` already said for this call."""
    with _LOCK:
        if not _CACHE:
            return None
    if not _live(task_id):
        return None
    stands = stands or _stands(task_id, cold, deadline)
    cwd = _cwd(task_id)
    cwd = cwd and _abs(task_id, cwd, cold, deadline)
    slot = cwd and _slot(cwd, stands)
    found: dict[str, tuple[str, project.Project]] = {}
    with _LOCK:
        for folder, key in ((stands, stands), (cwd, slot)):
            if folder and (hit := _CACHE.get(key)):
                # one repository runs its hooks once
                found.setdefault(hit[1].root, (folder, hit[1]))
    ask, notes = None, []
    if event != "PreToolUse":
        # both repositories share the time one had
        end = time.monotonic() + hooks.BUDGET
        deadline = end if deadline is None else min(end, deadline)
    for root, (folder, loaded) in found.items():
        payload = {"session_id": session_id, "cwd": folder, **extra}
        got = hooks.run(event, payload, loaded, lambda at=folder: _runner(task_id, at), deadline)
        # a pinned script changed: reload so the new hashes show up as untrusted
        if root in hooks.STALE:
            hooks.STALE.discard(root)
            with _LOCK:
                for at in [k for k, hit in _CACHE.items() if hit[1].root == root]:
                    if _CACHE[at][1].foreign:
                        _STALE.add(at)
                    else:
                        _CACHE.pop(at)
        if not got:
            continue
        asked = got.pop("asked", None)
        if got.get("action") == "block":
            if got.pop("unfinished", None) and stands and folder != stands:
                # the configured folder only adds refusals: no answer from it leaves the first one
                log.warning("regula: configured folder's hooks not finished: %s", got["message"])
                ask = ask or asked
                continue
            return got
        if "action" in got:
            ask = ask or got
        elif "context" in got:
            notes.append(got["context"])
    return ask or ({"context": "\n".join(notes)} if notes else None)


def post_tool_call(
    tool_name: str = "",
    args: Any = None,
    task_id: str = "",
    status: str | None = None,
    session_id: str = "",
    result: Any = None,
    **_: Any,
) -> None:
    try:
        _fire(
            "PostToolUse",
            task_id,
            session_id,
            tool_name=hooks.claude_name(tool_name),
            tool_input=args,
            tool_response=result,
        )
    except Exception as exc:
        log.debug("regula: PostToolUse skipped: %s", exc)
    board_notify.on_tool_call(tool_name, args, status, result)
    path = args.get("path") if isinstance(args, dict) else None
    if status != "ok" or tool_name not in _PATH_TOOLS or not isinstance(path, str) or not path:
        return
    with _LOCK:
        if not _CACHE:
            return
    try:
        cwd = _stands(task_id) or _abs(task_id, _cwd(task_id) or "", False)
        with _LOCK:
            root = _CACHE[cwd][1].root if cwd in _CACHE else None
        if not root:
            return
        if path.startswith("~"):
            home = _abs(task_id, "~", False)
            if not home or path != "~" and not path.startswith("~/"):
                return
            path = home + path[1:]
        full = posixpath.normpath(posixpath.join(cwd, path))
        rel = posixpath.relpath(full, root)
        if not rel.startswith(".."):
            with _LOCK:
                _TOUCHED.setdefault((session_id or task_id, root), set()).add(rel)
    except Exception as exc:
        log.debug("regula: touch skipped: %s", exc)


def pre_llm_call(
    session_id: str = "", task_id: str = "", user_message: Any = "", **_: Any
) -> dict[str, str] | None:
    deadline = time.monotonic() + _DEADLINE
    try:
        if not _live(task_id):
            return None
        raw = _cwd(task_id)
        at = ""
        try:
            at = _stands(task_id, True, deadline)
            cwd = at or (raw and _abs(task_id, raw, True, deadline))
            found = _load(_bounded(_runner(task_id, cwd), deadline), cwd) if cwd else None
        except Exception:
            unexplained = at == ""
            at = at or _stands(task_id)  # the host did not explain `~/x`: its last answer
            # old rules would miss a deny added there; the next call loads again or refuses
            with _LOCK:
                if at:
                    _STALE.add(at)
                if unexplained:  # a link may have a new target: it can be any folder already read
                    _UNSURE.update((k, v[1]) for k, v in _CACHE.items() if posixpath.isabs(k))
            raise
        finally:
            if at and raw:
                # the configured folder gives only rules, so a rule added there must be seen too
                until = deadline - _HOOK_SPARE
                try:
                    other = _abs(task_id, raw, True, until)
                    if other and other != at:
                        run = _bounded(_runner(task_id, other), until)
                        _load(run, other, _slot(other, at))
                except Exception as exc:
                    log.warning("regula: rules of the configured folder not refreshed: %s", exc)
        if found is None:
            return None
        with _LOCK:
            touched = set(_TOUCHED.get((session_id or task_id, found.root), ()))
        text = context.build(found, touched)
        with _LOCK:
            key = session_id or task_id
            first = not key or key not in _SENT
            digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
            same = bool(key) and _SENT.get(key) == digest
            if key:
                _SENT[key] = digest
        outs = []
        for event, extra in (
            ("SessionStart", {"source": "startup"}),
            ("UserPromptSubmit", {"prompt": user_message}),
        ):
            if (event != "SessionStart" or first) and deadline - time.monotonic() >= 1:
                got = hooks.run(
                    event,
                    {"session_id": session_id, "cwd": cwd, **extra},
                    found,
                    lambda: _runner(task_id, cwd),
                    deadline,
                )
                outs += [got["context"]] if got and "context" in got else []
        outs += mcp_servers.sync(found) + (mcp_servers.listing(found) if first else [])
        # hook notes get what the project text leaves, never less than NOTES_FLOOR so a pending trust is always shown;
        # output_spill.max_chars must cover MAX_CHARS + NOTES_FLOOR
        room = max(NOTES_FLOOR, context.MAX_CHARS - len(text) - 2)
        note = hooks.section(found, outs, first, room)
        return (
            None
            if same and not note
            else {"context": text + "\n\n" + note if note and not same else note or text}
        )
    except Exception as exc:
        log.debug("regula: context skipped: %s", exc)
        return None


def _stands(task_id: str, run: bool = False, deadline: float | None = None) -> str | None:
    """Where a shared remote terminal is, when this session has no recorded folder: its calls may run
    there, so the rules of that folder hold too. `run`: ask the host where `~` or `~/x` is, once per hook;
    without it, its last answer."""
    from tools.terminal_tool import tool_session_cwd

    if _local() or tool_session_cwd(task_id):
        return None
    at = getattr(_active_env(task_id), "cwd", None)
    if not isinstance(at, str):
        return None
    if at == "~" or at.startswith("~/"):
        # `~/.`: the key `~` holds the home as the shell names it, which a link makes another path
        got = _abs(task_id, "~/." if at == "~" else at, run, deadline, True)
        if at != "~" or run:
            return got
        # not asked now: of the two names of the home, the one whose rules were read
        home = _abs(task_id, "~", False)
        with _LOCK:
            return home if home in _CACHE and got not in _CACHE else got or home
    return at if posixpath.isabs(at) else None


def _rules(
    task_id: str,
    cold_load: bool,
    deadline: float | None = None,
    folder: str | None = None,
    at: str | None = None,
) -> tuple[permissions.Rules, str] | None:
    """`folder`: the one to read, else the session's. `at`: what `_stands` said for this call."""
    raw = folder or _cwd(task_id)
    if not raw:
        return None
    key = (task_id, _slot(raw, at))
    with _LOCK:
        failed = _FAILED.get(key)
    if cold_load and failed and (left := failed[2] - (time.monotonic() - failed[0])) > 0:
        raise project.ProjectError(f"{failed[1]}; retry in {int(left) + 1}s")
    began = time.monotonic()
    try:
        cwd = folder or _abs(task_id, raw, cold_load, deadline)
        if not cwd:
            return None
        slot = _slot(cwd, at)
        with _LOCK:
            hit = _CACHE.get(slot)
            # a session with a recorded folder keeps its old rules, whoever lost the reload
            if cold_load and hit:
                unsure = at and _UNSURE.get(slot) is hit[1]
                if unsure or slot in _STALE and (at or hit[1].foreign):
                    hit = None
        found = hit[1] if hit else None
        if found is None and cold_load:
            # one load, no stamp call: stamp + load could pass Hermes' pre_tool_call limit
            found = project.load(_bounded(_runner(task_id, cwd), deadline), cwd, _COLD_TIMEOUT)
    except Exception as exc:
        cost = time.monotonic() - began
        if cost < _FAIL_MIN_COST:
            raise project.ProjectError(f"{exc}; retry now") from exc
        with _LOCK:
            last = _FAILED.get(key)
            if last and time.monotonic() - last[0] > last[2] + _FAIL_TTL:
                last = None  # an old failure is not a repeat
            window = min(_FAIL_TTL, max(2 * cost, 2 * last[2] if last else 0))
            _FAILED[key] = (time.monotonic(), str(exc), window)
        raise project.ProjectError(f"{exc}; retry in {int(window) + 1}s") from exc
    if found is not None and not hit:
        with _LOCK:
            _keep(slot, "", found)
            _FAILED.pop(key, None)
    if found is None:
        return None
    with _LOCK:
        cached = _RULES.get(slot)
        if not cached or cached[0] is not found:
            cached = _RULES[slot] = (found, permissions.Rules.from_project(found))
    return cached[1], cwd


def _expander(task_id: str, deadline: float | None, optional: bool = False):
    """`optional`: a glob that cannot be expanded matches nothing, and the other rules still apply."""

    def expand(pattern: str, wd: str) -> list[str]:
        try:
            run = _bounded(_runner(task_id, wd), deadline)
            code, out = project.read(run, project.glob_command(wd, pattern), _GLOB_TIMEOUT)
            line = next((x for x in (out or "").splitlines() if x.startswith("REGULA-GLOB ")), None)
            if code != 0 or line is None:
                raise project.ProjectError(f"cannot expand glob {pattern!r} (exit {code})")
            return json.loads(line[len("REGULA-GLOB ") :])
        except Exception as exc:
            if not optional:
                raise
            log.warning("regula: glob not checked in the configured folder: %s", exc)
            return []

    return expand


def _hooks(
    tool_name: str,
    args: Any,
    task_id: str,
    session_id: str,
    deadline: float | None = None,
    stands: str | None = None,
) -> dict[str, str] | None:
    try:
        return _fire(
            "PreToolUse",
            task_id,
            session_id,
            deadline=deadline,
            stands=stands,
            tool_name=hooks.claude_name(tool_name),
            tool_input=args,
        )
    except Exception as exc:
        if (
            tool_name not in _GATED
        ):  # no rules to enforce here; a cwd lookup failure must not stop every tool
            log.debug("regula: PreToolUse skipped: %s", exc)
            return None
        return {"action": "block", "message": f"regula: project hooks failed ({exc})"}


def _observe(event: str, task_id: str, session_id: str, **extra: Any) -> None:
    try:
        _fire(event, task_id, session_id, **extra)
    except Exception as exc:
        log.debug("regula: %s skipped: %s", event, exc)


def post_llm_call(session_id: str = "", task_id: str = "", **_: Any) -> None:
    _observe("Stop", task_id, session_id, stop_hook_active=False)


def on_session_finalize(session_id: str = "", task_id: str = "", **_: Any) -> None:
    _observe("SessionEnd", task_id, session_id, reason="other")
    key = session_id or task_id
    with _LOCK:
        _SENT.pop(key, None)
        for k in [k for k in _TOUCHED if k[0] == key]:
            del _TOUCHED[k]


def _ledgers() -> tuple[str, ...]:
    return (
        tuple(f"/{d}/pending.md" for d in project.doc_roots())
        + tuple(f"/{d}/PENDENCIAS.md" for d in project.agent_dirs())
        + ("/docs/MEMORIA.md",)
    )


# the core shows the reply written after this nudge in place of the one above it
REWRITE_WHOLE_REPLY = (
    "Your next reply replaces the one above on the user's screen: write the whole reply again, "
    "with this settled in it, never only the part about this note."
)


def pre_verify(
    final_response: Any = "", changed_paths: Any = (), attempt: int = 0, **_: Any
) -> dict[str, Any] | None:
    # one nudge per turn: a reply that only mentions the words in passing is not trapped
    if attempt or not isinstance(final_response, str):
        return None
    said = gate.PENDING_REPLY.search(final_response)
    if not said or any(("/" + str(p)).endswith(_ledgers()) for p in changed_paths or ()):
        return None
    return {
        "action": "continue",
        "replaces_reply": True,
        "message": (
            f"regula: your reply names a pending item ({said.group(0)!r}) but this turn wrote no ledger "
            f"line. Record each one now: {gate.LEDGER_LINE} in the repo's pending.md "
            "(docs/ or the agent folder), plus a Kanban card. "
            "If nothing is actually pending, finish without changes. "
            f"{REWRITE_WHOLE_REPLY}"
        ),
    }


def _gate(
    tool_name: str,
    args: Any,
    task_id: str,
    deadline: float,
    folder: str | None = None,
    look: Any = None,
) -> dict[str, str] | None:
    """`look`: the `_stands` of this call, so the gate and the rules judge the same folder."""
    a = args if isinstance(args, dict) else {}
    if tool_name.startswith("mcp__") and tool_name.endswith("create_commit_status"):
        got = gate.signed(json.dumps(a, default=str))
        return {"action": "block", "message": got} if got else None
    if tool_name not in _SHELL:
        return None
    text = a.get({"terminal": "command", "execute_code": "code"}.get(tool_name, "data"))
    if not isinstance(text, str):
        return None
    commands = gate.code_commands(text) if tool_name == "execute_code" else []
    if any(gate.unread_query(c) for c in commands):
        # in the terminal the same call asks the user (`_publication`)
        return {
            "action": "block",
            "message": (
                "regula: this GraphQL query is in a file or stdin, so a merge in it cannot be checked; "
                "pass it inline (`-f query='...'`) or run the call in the terminal. "
                "If it is only text for a file, use write_file"
            ),
        }
    read = {"execute_code": gate.code_kinds, "process_manage": gate.typed_kinds}
    found_kinds = read.get(tool_name, gate.kinds)(text)
    unread = gate.unreadable(text) if found_kinds and tool_name != "execute_code" else None
    if not found_kinds:
        return None
    if (
        tool_name == "execute_code"
        and "pr" in found_kinds
        and re.search(r"([\"'])GH_(?:HOST|REPO)\1|\bGH_(?:HOST|REPO)\s*=", text)
    ):
        return {
            "action": "block",
            "message": (
                "regula: this code creates or merges a PR and sets GH_HOST or GH_REPO, so the PR cannot "
                "be told; run the command in the terminal with `-R <owner/repo>`"
            ),
        }
    if "status" in found_kinds and (
        gate.signed(text) if tool_name == "execute_code" else gate.check("status", text, None, None)
    ):
        return {"action": "block", "message": gate.sign_message()}
    if found_kinds == ["status"]:
        return None
    if unread:
        return {"action": "block", "message": unread}
    if not _live(task_id):
        # opening the remote terminal here can outlast the 30 s hook limit
        return {
            "action": "block",
            "message": "regula: the terminal is not open yet; run `pwd` first, then repeat the command",
        }
    try:
        workdir = a.get("workdir") if tool_name == "terminal" else None
        if workdir and not _local() and not re.match(r"/|~(?:/|$)", workdir):
            # the remote shell enters it from its home, not from the session's folder
            return {
                "action": "block",
                "message": f"{_FOLDER} {workdir} is relative; pass `workdir` as an absolute path",
            }
        base = None if workdir else folder or (look or _stands)(task_id, True, deadline)
        if not base:
            raw = workdir or _cwd(task_id) or "."
            base = _abs(task_id, raw, _live(task_id), deadline, bool(workdir))
        for k in (k for k in found_kinds if k != "status"):
            for folder in gate.where(text, base, k) if tool_name == "terminal" else [None]:
                if folder and re.search(r"[$`]", folder.removeprefix(base)):
                    return {
                        "action": "block",
                        "message": f"{_FOLDER} {folder} is only known when the shell runs; write its path out",
                    }
                where = base if folder is None else folder
                if where.startswith("~"):
                    # only the home: a missing folder under it must reach the folder check below
                    where = _abs(task_id, "~", True, deadline) + where[1:]
                run = _bounded(_runner(task_id, where), deadline)
                # the local runner cannot start in a missing folder
                gone = where != base and _local() and not os.path.isdir(where)
                try:
                    found = None if gone else project.load(run, where, _COLD_TIMEOUT)
                except project.ForeignBare:
                    found = None  # project.foreign names the folder below
                if found is None:
                    # over ssh a missing folder also reads as one without a project: `cd wor*`, a `cd` that fails
                    code = gone or (
                        where != base and run(f"test -d {shlex.quote(where)}", _COLD_TIMEOUT)[0]
                    )
                    if code == 1:
                        return {
                            "action": "block",
                            "message": (
                                f"{_FOLDER} {where} does not exist on the terminal; write its path out, "
                                "or create it in an earlier command"
                            ),
                        }
                    if code:
                        raise ValueError(f"test -d {where}: exit code {code}")
                    found = project.foreign(run, where, _COLD_TIMEOUT)
                if found is None:
                    continue
                # each PR command in the code names its own PR, repository and host
                named = [c for c in commands if k == "pr" and "pr" in gate.typed_kinds(c)]
                if k == "pr" and tool_name == "execute_code" and not named:
                    # the terminal's Python can be newer than the one running this hook
                    raise ValueError(
                        "this code does not parse here, so its PR command cannot be read; "
                        "run the command in the terminal"
                    )
                for command in named or [text]:
                    if k == "pr" and tool_name == "execute_code":
                        gate.code_pr(command)
                    got = gate.check(k, command, run, found, where)
                    if got:
                        return {"action": "block", "message": got}
    except Exception as exc:
        return {"action": "block", "message": f"{gate.INFRA} ({exc})"}
    return None


def _ask(tool_name: str, args: Any, published: str, task_id: str) -> dict[str, str]:
    # without a rule_key the core uses the tool name, and one "always" would release every later request;
    # an MCP tool is released by name, a shell command only with the same arguments in the same folder
    scope = published
    if not tool_name.startswith("mcp__"):
        try:
            folder = _cwd(task_id)
        except Exception as exc:  # the request must reach the user even without a folder
            log.warning("regula: session folder unknown: %s", exc)
            folder = None
        scope = json.dumps([folder, args], sort_keys=True, default=str)
    digest = hashlib.sha256(f"{tool_name}\n{scope}".encode()).hexdigest()[:16]
    return {"action": "approve", "message": published, "rule_key": f"regula:publish:{digest}"}


def pre_tool_call(
    tool_name: str = "", args: Any = None, task_id: str = "", session_id: str = "", **_: Any
) -> dict[str, str] | None:
    deadline = time.monotonic() + _DEADLINE
    gated = tool_name in _GATED
    if adrift := _adrift(tool_name, args, task_id):
        return {"action": "block", "message": adrift}
    look = functools.cache(_stands)  # another session may move the terminal during this call
    blocked = _gate(tool_name, args, task_id, deadline, None, look)
    if blocked:
        return blocked
    mcp = tool_name.startswith("mcp__")
    if not gated and not mcp:
        return _hooks(tool_name, args, task_id, session_id, deadline)
    live, at = False, None
    try:
        live = _live(task_id)
        # shortcut: without a terminal, uncached rules are not checked (it is born on this call); fixed once a hook can wait for it
        expands = "expand" in inspect.signature(permissions.Rules.decide).parameters

        def decide(
            got: tuple[permissions.Rules, str] | None, until: float, optional: bool = False
        ) -> tuple[str, str] | None:
            expand = _expander(task_id, until, optional) if live else None
            extra = {"expand": expand} if expands else {}
            # `~` needs the terminal home only when a deny/ask rule could match; without rules it never calls the terminal
            ruled = bool(got and (got[0].deny or got[0].ask))
            # `~/` rules need the terminal home for every path; resolving it fails closed like any `~` path
            needs_home = ruled and gated and ("~" in str(args) or got[0].homed)
            # without a terminal only a home already resolved is used; an unresolvable `~` path or glob fails closed
            home = _abs(task_id, "~", live, until) if needs_home else None
            return got and got[0].decide(
                tool_name, args if isinstance(args, dict) else {}, cwd=got[1], home=home, **extra
            )

        at = look(task_id, True, deadline) if live else None
        rules = _rules(task_id, live, deadline, at, at)
        verdict = decide(rules, deadline)
        if at and not (verdict and verdict[0] == "block"):
            # the configured folder only adds refusals: one that cannot be read leaves the first answer
            until = deadline - _HOOK_SPARE
            try:
                other = _abs(task_id, _cwd(task_id) or at, True, until)
                if other and other != at:
                    there = _rules(task_id, True, until, other, at)
                    # the other tools ignore a `workdir`
                    named = (
                        args.get("workdir")
                        if tool_name == "terminal" and isinstance(args, dict)
                        else None
                    )
                    held = there and there[0]
                    if (
                        held
                        and isinstance(named, str)
                        and named.strip()
                        and any(r[1] == "Bash" for r in held.deny + held.ask)
                    ):
                        folder = _entered(task_id, named, until)
                        held = held.for_workdir(folder, args.get("command"))
                    second = decide(there and (held, there[1]), until, True)
                    if second and second[1].startswith("regula: could not evaluate"):
                        second = None
                    if second and (not verdict or second[0] == "block"):
                        verdict = second
                    if not named:
                        blocked = _gate(tool_name, args, task_id, until, other)
                        if blocked and not blocked["message"].startswith(gate.INFRA):
                            return blocked
            except Exception as exc:
                log.warning("regula: configured folder not checked: %s", exc)
    except Exception as exc:
        log.warning("regula: permissions failed: %s", exc)
        verdict = rules = None
        try:
            at = at or (_stands(task_id) if live else None)
            if old := _rules(task_id, False, None, at):
                verdict = old[0].decide(
                    tool_name,
                    args if isinstance(args, dict) else {},
                    cwd=old[1],
                    home=_abs(task_id, "~", False),
                    expand=_expander(task_id, deadline) if live else None,
                )
        except Exception as again:
            log.warning("regula: earlier rules failed: %s", again)
        # like other non-path tools, a load error must not stop every MCP call
        if (
            verdict
            and verdict[0] == "block"
            and not verdict[1].startswith("Blocked by project rule")
        ):
            verdict = None  # an unresolved path or glob here is part of the load failure
        if verdict and verdict[0] == "block":
            verdict = ("block", f"{verdict[1]} (project permissions could not be loaded: {exc})")
        elif not mcp:
            return {
                "action": "block",
                "message": f"regula: project permissions could not be loaded ({exc})",
            }
    action, text = verdict or (None, "")
    if action == "block":
        if not live and "cannot " in text:
            text += " (no terminal yet: run a command without ~ or globs first, e.g. `pwd`)"
        return {"action": "block", "message": text}
    published = _publication(tool_name, args)
    # shortcut: on an ask rule PreToolUse hooks run before the user answers, so their side effects happen even if the call is then denied; move hooks after approval if Hermes exposes a post-approval hook
    got = _hooks(tool_name, args, task_id, session_id, deadline, at)
    if got and got["action"] == "block":
        return got
    if published:
        return _ask(tool_name, args, published, task_id)
    if not verdict:
        if rules and not mcp and rules[0].broken:
            # last: the readable rules, and the user's say on this call, come first
            return {
                "action": "block",
                "message": f"regula: project permissions could not be loaded ({rules[0].broken})",
            }
        return got
    return {
        "action": "approve",
        "message": f"Project rule {text.removeprefix('regula:')} asks before {tool_name}",
        "rule_key": text,
    }


def _hidden(rules: permissions.Rules, cwd: str, task_id: str = ""):
    # cached home only (no terminal call here); without it `~/` rules do not filter search results
    home = _abs(task_id, "~", False) if rules.homed else None

    def denied(path: Any) -> bool:
        verdict = (
            rules.decide("read_file", {"path": path}, cwd=cwd, home=home)
            if isinstance(path, str)
            else None
        )
        return bool(verdict) and verdict[0] == "block"

    return denied


def transform_tool_result(
    tool_name: str = "", args: Any = None, result: Any = None, task_id: str = "", **_: Any
) -> str | None:
    if tool_name != "search_files" or not isinstance(result, str):
        return None
    try:
        at = _stands(task_id)
        data = json.loads(result)
        checks = []
        for folder in (None, at) if at else (None,):
            try:
                if got := _rules(task_id, False, None, folder, at):
                    checks.append(_hidden(*got, task_id))
            except Exception as exc:  # the other folder's rules still hide their results
                log.debug("regula: search filter of one folder skipped: %s", exc)
        if not checks or not isinstance(data, dict):
            return None
        hidden = 0

        def denied(path: Any) -> bool:
            for check in checks:
                try:
                    if check(path):
                        return True
                except Exception as exc:  # the other folder's rules still hide this result
                    log.debug("regula: search filter of one folder failed: %s", exc)
            return False

        if isinstance(data.get("matches"), list):
            keep = [
                m
                for m in data["matches"]
                if not denied(m.get("path") if isinstance(m, dict) else None)
            ]
            hidden += len(data["matches"]) - len(keep)
            data["matches"] = keep
        if isinstance(data.get("matches_text"), str):
            kept, skip = [], False
            for line in data["matches_text"].split("\n"):
                if not line.startswith(" "):
                    skip = denied(line)
                if not skip:
                    kept.append(line)
                elif line.startswith(" "):
                    hidden += 1
            data["matches_text"] = "\n".join(kept)
        if isinstance(data.get("files"), list):
            keep = [f for f in data["files"] if not denied(f)]
            hidden += len(data["files"]) - len(keep)
            data["files"] = keep
        if isinstance(data.get("counts"), dict):
            keep = {f: c for f, c in data["counts"].items() if not denied(f)}
            hidden += len(data["counts"]) - len(keep)
            data["counts"] = keep
        if not hidden:
            return None
        # text after the JSON breaks json.loads consumers (tools/file_tools.py:1141), so the note is a key
        if isinstance(data.get("total_count"), int):
            data["total_count"] = max(0, data["total_count"] - hidden)
        data["_regula"] = (
            f"[regula: {hidden} {'result' if hidden == 1 else 'results'} hidden by project permissions]"
        )
        return json.dumps(data, ensure_ascii=False)
    except Exception as exc:
        log.debug("regula: search filter skipped: %s", exc)
        return None


_MODE_PIN: dict[Path, tuple[bool, bool]] = {}
_MODE_NOTED: set[tuple[Path, tuple[bool, bool]]] = set()
_MODE_LOCK = threading.Lock()


def _disk(base: Path) -> tuple[bool, bool]:
    return (base / "OFF").exists(), (base / "SHADOW").exists()


def _label(state: tuple[bool, bool]) -> str:
    return "off" if state[0] else "shadow" if state[1] else "on"


def mode() -> str:
    # files, not config: `ls` proves the state and `/regula` changes it; the first read pins it, like hooks._read
    base = hooks._store_path().parent
    disk = _disk(base)
    with _MODE_LOCK:
        pinned = _MODE_PIN.setdefault(base, disk)
        first = disk != pinned and (base, disk) not in _MODE_NOTED
        if first:
            _MODE_NOTED.add((base, disk))
    if first:
        log.warning(
            "regula: OFF/SHADOW changed outside /regula; ignored until /regula off|shadow|on"
        )
        audit.refusal(
            "regula",
            "denied",
            "OFF" if disk[0] != pinned[0] else "SHADOW",
            "outside_change",
            mode=_label(pinned),
        )
    return _label(pinned)


def _set_mode(new: str) -> None:
    base = hooks._store_path().parent
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, want in (("OFF", new == "off"), ("SHADOW", new == "shadow")):
        path = base / name
        if want:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        elif new != "off" or name == "OFF":
            path.unlink(missing_ok=True)
    with _MODE_LOCK:
        _MODE_PIN[base] = _disk(base)


_REASONS = (
    ("regula: the hook trust store is user-only", "trust_store"),
    ("regula: only the reviewer and the acceptance tester sign", "sign"),
    ("regula: the terminal is not open yet", "terminal_not_open"),
    ("regula: PR blocked", "pr"),
    ("regula: blocked: this check could not read the command", "unreadable"),
    (_FOLDER, "folder"),
    ("regula: glob expansion failed", "rule_glob"),
    ("regula: could not evaluate permissions", "permissions_load"),
    ("regula: project permissions could not be loaded", "permissions_load"),
    ("regula: project hooks failed", "hooks_failed"),
    ("regula: hook ", "hook"),
)
_LEDGER = re.compile(r"^regula: (commit|push|add|all) blocked")
_APPROVED: dict[str, None] = {}  # tool_call_id of calls sent to the user's approval


def _reason(message: str) -> tuple[str, str]:
    """(reason code, safe detail) for a block message; the message itself never leaves here."""
    if message.startswith(gate.INFRA):
        hit = re.search(r"\((\w+): exit code (\d+)", message) or re.search(r"\((\w+):", message)
        return "gate_infra", (": exit code ".join(hit.groups()) if hit else "")
    ledger = _LEDGER.match(message)
    if ledger:
        return "ledger", ledger.group(1)
    for start, code in _REASONS:
        if message.startswith(start):
            return code, ""
    if "Blocked by project rule" in message:
        return "rule", ""
    if "pre_tool_call plugin callback timed out" in message:
        return "core_timeout", ""
    return "other", ""


def _refused(ev: str, got: Any, kwargs: dict[str, Any], current: str) -> None:
    reason, detail = _reason(str(got.get("message", "")))
    audit.refusal(
        "regula",
        ev,
        kwargs.get("tool_name", ""),
        reason,
        mode=current,
        session=kwargs.get("session_id", ""),
        call=kwargs.get("tool_call_id", ""),
        detail=detail,
    )


def _audited(name: str, run: Any) -> Any:
    if name == "post_tool_call":

        @functools.wraps(run)
        def post(*args: Any, **kwargs: Any) -> Any:
            # before the mode check: an approval asked in OFF (publication) can still be denied
            call = kwargs.get("tool_call_id") or ""
            with _LOCK:
                asked = bool(call) and call in _APPROVED
                _APPROVED.pop(call, None)
            if asked and kwargs.get("status") == "blocked":
                audit.refusal(
                    "regula",
                    "denied",
                    kwargs.get("tool_name", ""),
                    "approval",
                    mode=mode(),
                    session=kwargs.get("session_id", ""),
                    call=call,
                )
            return run(*args, **kwargs)

        return post
    if name != "pre_tool_call":
        return run

    @functools.wraps(run)
    def pre(*args: Any, **kwargs: Any) -> Any:
        start = time.monotonic()

        def slow() -> None:
            try:
                if time.monotonic() - start >= audit.HOOK_LIMIT:
                    audit.refusal(
                        "regula",
                        "slow",
                        kwargs.get("tool_name", ""),
                        "over_hook_limit",
                        mode=mode(),
                        session=kwargs.get("session_id", ""),
                        call=kwargs.get("tool_call_id", ""),
                    )
            except Exception as exc:
                log.debug("regula: audit skipped: %s", exc)

        try:
            got = run(*args, **kwargs)
        except BaseException:
            slow()
            raise
        try:
            action = got.get("action") if isinstance(got, dict) else None
            if action == "block":
                _refused("block", got, kwargs, mode())
            elif action == "approve" and kwargs.get("tool_call_id"):
                with _LOCK:
                    _APPROVED[kwargs["tool_call_id"]] = None
                    while len(_APPROVED) > 256:
                        _APPROVED.pop(next(iter(_APPROVED)))
        except Exception as exc:
            log.debug("regula: audit skipped: %s", exc)
        slow()  # after the block line: readers expect block, then slow
        return got

    return pre


def _roots() -> set[str]:
    from hermes_constants import get_hermes_home

    home = posixpath.normpath(str(get_hermes_home()))
    roots = {home, posixpath.normpath(os.path.expanduser("~/.hermes")), _POD_HOME}
    if posixpath.basename(posixpath.dirname(home)) == "profiles":
        roots.add(posixpath.dirname(posixpath.dirname(home)))
    return roots


def _hits(target: str, roots: set[str]) -> bool:
    t = posixpath.normpath(os.path.expanduser(target))
    # by name too: a cwd we could not learn or the home of an ssh host still ends in regula/<file>
    if any(
        fnmatch.fnmatchcase(t, f"*/regula/{f}") or fnmatch.fnmatchcase(f"/x/regula/{f}", t)
        for f in _STATE_FILES
    ):
        return True
    for root in roots:
        state = f"{root}/regula"
        if t == state or t.startswith(state + "/"):
            return True
        if shell._glob(t) and any(
            fnmatch.fnmatchcase(n, t) for n in (state, *(f"{state}/{f}" for f in _STATE_FILES))
        ):
            return True
        parts = t[len(root) + 1 :].split("/") if t.startswith(root + "/") else []
        if len(parts) > 2 and parts[0] == "profiles" and parts[2] == "regula":
            return True
    return False


def _contains_state(target: str, roots: set[str]) -> bool:
    t = posixpath.normpath(os.path.expanduser(target))
    t = t.rstrip("/")
    return any(
        f"{root}/regula".startswith(t + "/")
        or t == f"{root}/profiles"
        or posixpath.dirname(t) == f"{root}/profiles"
        for root in roots
    )


def _plan_hit(plan: Any, text: str, roots: set[str]) -> str | None:
    targets = plan.files + [p for a in plan.args for p in a.paths] + [d for d, _ in plan.copies]
    hit = next((t for t in targets if _hits(t, roots)), None)
    # a tree written into a folder that holds the state folder can create the switch or trust files
    trees = plan.trees + [p for a in plan.args if a.recursive for p in a.paths]
    hit = hit or next((t for t in trees if _hits(t, roots) or _contains_state(t, roots)), None)
    # a write whose target only the shell knows is refused only when the text names the folder
    return hit or (text if plan.unresolved and "regula" in text else None)


def _option_value(args: list[str], i: int, valued: set[str]) -> tuple[dict[str, str], int]:
    opts: dict[str, str] = {}
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        name, eq, value = args[i].partition("=")
        if not eq and name in valued and i + 1 < len(args):
            value, i = args[i + 1], i + 1
        opts[name] = value
        i += 1
    return opts, i


def _remote(cmd: str, args: list[str]) -> tuple[str, str | None] | None:
    """(inner command or put target, cwd on the other side), or None when nothing runs elsewhere."""
    # copied from aegis/gates/effects.py `_remote`, widened to `hermes.py` by basename, `runtime put`, and the pod cwd
    if cmd == "ssh":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if len(args[i]) == 2 and args[i][1] in _SSH_VALUED else 1
        return (" ".join(args[i + 1 :]), _NO_CWD) if i + 1 < len(args) else None
    if cmd.startswith("python"):
        while args and args[0].startswith("-"):
            args = args[1:]
        cmd, args = (posixpath.basename(args[0]), args[1:]) if args else ("", [])
    if cmd != "hermes.py" or args[:1] != ["runtime"]:
        return None
    _, i = _option_value(args, 1, {"--socket", "--transfer-timeout"})
    op = args[i] if i < len(args) else ""
    opts, i = _option_value(args, i + 1, {"--timeout", "--scope", "--cwd", "--input", "--expected"})
    root = _POD_HOME if opts.get("--scope", "state") == "state" else _NO_CWD
    rest = args[i + 1 :] if args[i : i + 1] == ["--"] else args[i:]
    if op == "put" and rest:
        return "put", posixpath.join(root, rest[0])
    if op == "exec":
        return shlex.join(rest), posixpath.normpath(posixpath.join(root, opts.get("--cwd", ".")))
    return None


def _command_hit(command: str, cwd: str, roots: set[str], depth: int = 0) -> str | None:
    if depth > shell.MAX_DEPTH:
        return command if "regula" in command else None
    hit = _plan_hit(shell.parse(command, cwd), command, roots)
    if hit:
        return hit
    try:
        tokens, subs = shell.tokenize(shell._strip_heredocs(command)[0])
    except ValueError:
        return None  # parse already counted it as unresolved
    for sub in subs:
        if hit := _command_hit(sub, cwd, roots, depth + 1):
            return hit
    words: list[str] = []
    for i, tok in enumerate(tokens + [shell.Tok("\n", True)]):
        if not tok.op:
            if i == 0 or not tokens[i - 1].op or tokens[i - 1].text in shell._SEPARATORS:
                words.append(tok.text)  # an operand of a redirect is not an argument
            continue
        if tok.text not in shell._SEPARATORS:
            continue
        rest, _ = shell._skip_wrappers(words)
        words = []
        if not rest:
            continue
        cmd, args = shell._name(rest[0]), rest[1:]
        if cmd == "cd" and args and not args[0].startswith("-"):
            cwd = posixpath.normpath(posixpath.join(cwd, posixpath.expanduser(args[0])))
            continue
        # the shell parse models writes, not metadata: chmod/chown open a file to later writes, a link to one aims a write at it
        if cmd in _META_CMDS:
            targets = [a for a in args if not a.startswith("-")]
            # a variable hides the path from this check, so naming regula is enough, as in _plan_hit
            if any("$" in a for a in targets) and "regula" in command:
                return command
            hit = next(
                (a for a in targets if _hits(posixpath.join(cwd, posixpath.expanduser(a)), roots)),
                None,
            )
            if hit:
                return hit
        inner = shell._shell_script(args) if cmd in shell._SHELLS else None
        if inner is not None:
            hit = _command_hit(inner, cwd, roots, depth + 1)
        elif (remote := _remote(cmd, args)) is None:
            continue
        elif remote[0] == "put":
            hit = remote[1] if _hits(remote[1], roots) else None
        else:
            hit = _command_hit(remote[0], remote[1], roots, depth + 1)
        if hit:
            return hit
    return None


# shortcut: reads the command line only; execute_code with computed paths, script files and interpreters stay open; pins (_mode_pin, hooks._read) are what holds them
def _store_targets(tool_name: str, args: dict, task_id: str = "") -> str | None:
    """The first write the call makes into regula's state folder, else None."""
    if not isinstance(args, dict):
        return None
    if hit := _store_hit(tool_name, args, task_id):
        return hit
    try:
        from tools.terminal_tool import tool_session_cwd

        # the target of a linked folder, as the remote terminal reported it: this check must not ask
        at = None if _local() or tool_session_cwd(task_id) else _active_env(task_id).cwd
    except Exception:
        return None
    return _store_hit(tool_name, args, task_id, at) if at and not args.get("workdir") else None


def _store_hit(tool_name: str, args: dict, task_id: str, at: str | None = None) -> str | None:
    try:
        cwd = args.get("workdir") if tool_name == "terminal" else None
        if tool_name != "terminal" and _live(task_id):
            from .fundamentum.terminal import session_folder

            # a gone folder still counts: the file tools create it again, a running process stays in it
            env = _active_env(task_id)
            cwd = session_folder(task_id, env) or getattr(env, "cwd", None)
        cwd = at or cwd or _cwd(task_id)
        if isinstance(cwd, str) and cwd.startswith("~"):
            # the terminal's home when already known: this check must not open or query a terminal
            cwd = _abs(task_id, cwd, False) or os.path.expanduser(cwd)
    except Exception:
        cwd = None
    cwd = cwd if isinstance(cwd, str) and posixpath.isabs(cwd) else _NO_CWD
    roots = _roots()
    if tool_name in ("write_file", "patch"):
        plan = shell.Plan()
        paths = [args.get("path")]
        if tool_name == "patch" and isinstance(args.get("patch"), str):
            paths += permissions._v4a_paths(args["patch"])
        for p in paths:
            if isinstance(p, str) and p.strip():
                plan.file(p.strip(), cwd)
                # the file tools keep a leading space, which makes the path relative
                plan.file(p, cwd)
        return _plan_hit(plan, json.dumps(paths, default=str), roots)
    if tool_name == "terminal" or (
        tool_name == "process_manage" and args.get("action") in ("write", "submit")
    ):
        text = args.get("command" if tool_name == "terminal" else "data")
        return _command_hit(text, cwd, roots) if isinstance(text, str) else None
    if tool_name == "execute_code" and isinstance(args.get("code"), str):
        code = args["code"]
        hit = _plan_hit(shell.parse_code(code, cwd), code, roots)
        if hit:
            return hit
        try:
            import ast

            literals = [
                n.value
                for n in ast.walk(ast.parse(code))
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            ]
        except (SyntaxError, ValueError):
            literals = []
        # a path joined from literals (`os.path.join(root, "regula", "OFF")`) with a write call next to it
        parts = [p for s in literals for p in s.split("/") if p]
        if any(
            a == "regula" and b in _STATE_FILES for a, b in zip(parts, parts[1:])
        ) and _CODE_WRITE.search(code):
            return code
        return next((h for s in literals if (h := _command_hit(s, cwd, roots, 1))), None)
    return None


def _switched(name: str, fn: Any) -> Any:
    def run(*args: Any, **kwargs: Any) -> Any:
        typed = kwargs.get("args")
        if (
            name == "pre_tool_call"
            and kwargs.get("tool_name") == "process_manage"
            and isinstance(typed, dict)
            and isinstance(typed.get("data"), str)
        ):
            # a terminal takes \r as Enter, so it ends a command like \n does
            kwargs["args"] = {**typed, "data": typed["data"].replace("\r", "\n")}
        # checked before the mode: OFF must not lift the guard that keeps the model off the switch files
        if (
            name == "pre_tool_call"
            and kwargs.get("tool_name") in _GATED
            and _store_targets(
                kwargs.get("tool_name", ""), kwargs.get("args"), kwargs.get("task_id", "")
            )
        ):
            return {"action": "block", "message": "regula: the hook trust store is user-only"}
        current = mode()
        if current == "off":
            published = name == "pre_tool_call" and _publication(
                kwargs.get("tool_name", ""), kwargs.get("args")
            )
            # OFF lifts project rules and hooks, not the user's say on what gets published
            if not published:
                return None
            return _ask(
                kwargs["tool_name"], kwargs.get("args"), published, kwargs.get("task_id", "")
            )
        got = fn(*args, **kwargs)
        if current != "shadow" or name != "pre_tool_call" or not isinstance(got, dict):
            return got
        # shadow lifts only load failures (the 2026-12-04 class); rules, hooks and unprovable paths stay enforced
        if got.get("action") != "block" or not str(got.get("message", "")).startswith(_INFRA):
            return got
        log.warning(
            "regula: shadow would %s %s: %s",
            got.get("action"),
            kwargs.get("tool_name"),
            got.get("message"),
        )
        _refused("would_block", got, kwargs, current)
        return None

    return run


for _name in (
    "pre_llm_call",
    "post_tool_call",
    "pre_tool_call",
    "transform_tool_result",
    "post_llm_call",
    "on_session_finalize",
    "pre_verify",
):
    globals()[_name] = _audited(_name, _switched(_name, globals()[_name]))


_CONFIRM_TTL = (
    600  # chosen, not measured: long enough to open a chat, short enough that a leaked code dies
)
_CONFIRM_MAX = 8
_CODES: dict[str, tuple[str, float]] = {}
_CTX: Any = None
_RISK = (
    "regula: this install lets the agent's OS user reach the gateway (local backend or runtime exec); "
    "/regula approvals hold only through a messaging chat. An isolated terminal backend closes this "
    '(Hermes security guide, "Container Isolation").'
)
_USAGE = "Usage: /regula list | trust <id> | revoke <id> | off | shadow | on | confirm <code>"


def _confirm_where() -> str:
    return "local" if config.setting("REGULA_CONFIRM", "messaging") == "local" else "messaging"


def _exposed() -> bool:
    try:
        local = _local()
    except Exception:
        local = False
    k8s = bool(os.environ.get("KUBERNETES_SERVICE_HOST"))  # process env
    return local or k8s or _confirm_where() == "local"


def _messaging() -> bool:
    from gateway.session_context import NON_MESSAGING_SESSION_SURFACES

    # acp is a local client the core's set does not list
    return _CTX.session_surface() not in NON_MESSAGING_SESSION_SURFACES | {"acp"}


def _apply(action: str) -> str:
    if action in ("off", "shadow", "on"):
        _set_mode(action)
        return f"regula: {action}"
    return hooks.command(action)


def _asked(action: str) -> str:
    if _CTX.ask_choice(f"regula: {action}?", ["apply", "cancel"]) == "apply":
        return _apply(action)
    return "regula: cancelled"


def _approve(action: str) -> str:
    if _messaging() or _confirm_where() == "local":
        return _asked(action)
    code = f"{secrets.randbelow(10**6):06d}"
    with _MODE_LOCK:
        _CODES[code] = (action, time.monotonic() + _CONFIRM_TTL)
        while len(_CODES) > _CONFIRM_MAX:
            del _CODES[next(iter(_CODES))]
    return f"regula: confirm from your messaging chat: /regula confirm {code} (expires in {_CONFIRM_TTL // 60} min)"


def _confirm(args: list[str]) -> str:
    if not _messaging():
        return "regula: /regula confirm works only from a messaging chat"
    with _MODE_LOCK:
        entry = _CODES.pop(args[0], None) if len(args) == 1 else None
    if entry is None or time.monotonic() > entry[1]:
        audit.refusal("regula", "denied", "regula", "confirm_failed", mode=mode())
        return "regula: unknown or expired code"
    return _asked(entry[0])


def _command(raw_args: str = "") -> str:
    argv = raw_args.split()
    if not argv or argv == ["list"]:
        return "\n".join([hooks.command(raw_args)] + ([_RISK] if _exposed() else []))
    if argv[0] == "confirm":
        return _confirm(argv[1:])
    if argv in (["off"], ["shadow"], ["on"]) or (len(argv) == 2 and argv[0] in ("trust", "revoke")):
        return _approve(" ".join(argv))
    return _USAGE


def register(ctx: Any) -> None:
    global _CTX
    _CTX = ctx
    if _exposed():
        log.warning(_RISK)
    try:
        from agent.file_safety import register_protected_subpath

        register_protected_subpath("regula")
    except ImportError:  # stock Hermes without patch 0042
        log.warning("regula: state folder not protected from write_file/patch")
    if hasattr(ctx, "register_command"):  # older Hermes hosts lack it; hooks then stay untrusted
        ctx.register_command(
            "regula",
            _command,
            "List or trust project hooks, switch regula",
            "list | trust <id> | revoke <id> | off | shadow | on | confirm <code>",
        )
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("transform_tool_result", transform_tool_result)
    ctx.register_hook("post_llm_call", post_llm_call)
    ctx.register_hook("on_session_finalize", on_session_finalize)
    ctx.register_hook("pre_verify", pre_verify)
    if hasattr(ctx, "register_skill"):
        for name, desc in _SKILLS:
            ctx.register_skill(name, Path(__file__).parent / "skills" / name / "SKILL.md", desc)
