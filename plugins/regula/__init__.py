from __future__ import annotations

import contextlib
import functools
import inspect
import json
import logging
import os
import posixpath
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import board_notify, context, gate, hooks, mcp_servers, permissions, project
from .fundamentum import audit

log = logging.getLogger(__name__)

_LOCK = threading.Lock()
_TOUCHED: dict[tuple[str, str], set[str]] = {}
_SENT: dict[str, str] = {}
_CACHE: dict[str, tuple[str, project.Project]] = {}
_RULES: dict[str, tuple[project.Project, permissions.Rules]] = {}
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
_RESOLVED: dict[tuple[str, str], str] = {}
# shortcut: matches the path text only (`cd <store> && touch OFF` passes), the same limit the trust store has; needs an OS sandbox to close
_SWITCH_FILE = re.compile(r"regula[/\\]+(OFF|SHADOW)\b")
_INFRA = (
    "regula: project permissions could not be loaded",
    "regula: project hooks failed",
    "regula: could not evaluate permissions",
    gate.INFRA,
)
_STAMP = (
    r'cd {cwd} && r=$(git rev-parse --show-toplevel) && cd "$r" && {{ '
    r'find . -maxdepth 1 \( -name "*.md" -o -name .mcp.json -o -name .claudeignore \) -printf "%p %T@ %s\n" ; '
    r'find {dirs} -type f -printf "%p %T@ %s\n" 2>/dev/null ; }} | sort | cksum'
)
_GH_WRITE_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
_GH_GLOBAL = {"-R", "--repo", "--hostname"}
_GH_CREATES = re.compile(
    r"^/?(?:user|orgs/[^/]+)/repos/?$|^/?repos/[^/]+/[^/]+/(?:forks|generate|transfer)/?$"
)
_GH_REPO = re.compile(r"^/?repos/[^/]+/[^/]+/?$")
_GH_MUTATION = re.compile(
    r"\b(?:createRepository|updateRepository|cloneTemplateRepository|transferRepository)\b"
)
_SKILLS = (
    ("brainstorming", "Turn an idea into an approved design before any code; spec goes to the project docs root."),
    ("writing-plans", "Write a step-by-step implementation plan from an approved spec, before touching code."),
    ("grilling", "Stress-test a plan or idea in rounds of clarify questions until no decision is left open."),
)
# options that take a value, per launcher: (short letters, long names)
_LAUNCHERS = {
    "sudo": ("ughpCDRrtTU", {"--user", "--group", "--host", "--prompt", "--chdir", "--chroot", "--role", "--type",
                            "--other-user", "--close-from", "--command-timeout"}),
    "doas": ("uC", set()),
    "env": ("uCS", {"--unset", "--chdir", "--split-string"}),
    "xargs": ("adEILnPs", {"--arg-file", "--delimiter", "--eof", "--replace", "--max-lines", "--max-args",
                           "--max-procs", "--max-chars", "--process-slot-var"}),
}
_FORGES = {"gh", "glab"}
# subcommands that post or edit text; `gh pr create` stays with the review chain (gate._pr)
_POSTS = {
    "gh": {"issue": {"create", "comment", "edit"}, "pr": {"comment", "review", "edit"}},
    "glab": {"issue": {"create", "note", "update"}, "mr": {"note", "update"}},
}
_CONTENT = {"issues", "pulls", "comments", "reviews", "discussions", "notes", "merge_requests", "events", "replies"}
_CONTENT_MUTATION = re.compile(r"\b(?:add|create|update)\w*(?:Comment|Issue|Review|Discussion|PullRequest|Note)\w*\b")
_MCP_WRITE = re.compile(r"(?:^|_)(?:create|add|update|edit|post|reply|write|submit|publish)(?:_|$)")
_MCP_CONTENT = re.compile(r"(?:^|_)(?:issue|note|comment|discussion|review|thread)s?(?:_|$)|^update_(?:pull|merge)_request$")
_REPO_MSG = "Creating or publishing a repository needs the user: "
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
            if value is not None and (flag == "--split-string" or posixpath.basename(words[0]) == "env" and flag[-1:] == "S" and not flag.startswith("--")):
                split = permissions._lex(value, False)
        words = permissions._strip(split + rest)
    return words


def _gh_args(words: list[str]) -> list[str] | None:
    if not words or posixpath.basename(words[0]) not in _FORGES:
        return None
    w = words[1:]
    while w and (w[0] in _GH_GLOBAL or w[0].startswith(("--repo=", "--hostname=", "-R"))):
        w = w[2:] if w[0] in _GH_GLOBAL else w[1:]
    return w


def _api(w: list[str]) -> tuple[bool, str, list[str], bool, str | None]:
    fields = [v for k, v in zip(w[1:], w[2:]) if k.startswith(_GH_WRITE_FLAGS)]
    fields += [x.split("=", 1)[1] for x in w[1:] if x.startswith(tuple(f + "=" for f in _GH_WRITE_FLAGS if f.startswith("--")))]
    fields += [x[2:] for x in w[1:] if re.match(r"-[fF].", x)]
    unseen = any(x.startswith("--input") for x in w)
    found = re.search(r"(?:-X|--method)[\s=]*([A-Za-z]+)", " ".join(w))
    method = found.group(1).upper() if found else None
    writes = (method is not None and method != "GET") or bool(fields)
    endpoint = next((x for x in w[1:] if not x.startswith("-") and "/" in x and "=" not in x), "")
    return writes, endpoint, fields, unseen, method


def _posts(prog: str, w: list[str]) -> bool:
    if w[:1] != ["api"]:
        return len(w) > 1 and w[1] in _POSTS[prog].get(w[0], ())
    writes, endpoint, fields, unseen, _ = _api(w)
    if "graphql" in w[1:]:
        return unseen or any(_CONTENT_MUTATION.search(v) for v in fields)
    # the last named segment says what is written: .../issues/1/comments yes, .../issues/1/labels/x no
    named = [s for s in endpoint.split("?")[0].split("/") if s and not s.isdigit()]
    return writes and bool(named) and named[-1] in _CONTENT


def _gh_publishes(w: list[str]) -> bool:
    if w[:2] in (["repo", "create"], ["repo", "fork"], ["repo", "rename"]):
        return True
    if w[:2] == ["repo", "edit"]:
        return any(x.startswith("--visibility") for x in w)
    if w[:1] != ["api"]:
        return False
    writes, endpoint, fields, unseen, method = _api(w)
    if "graphql" in w[1:]:
        # a query or body read from a file cannot be inspected, so it is treated as a possible mutation
        return unseen or any(_GH_MUTATION.search(v) or v.startswith("query=@") for v in fields)
    if not writes:
        return False
    if _GH_CREATES.search(endpoint):
        return True
    sets_visibility = any(re.match(r"(?:private|visibility)=", v) for v in fields)
    return bool(_GH_REPO.search(endpoint) and (sets_visibility or unseen or method == "DELETE"))


def _publication(tool_name: str, args: Any) -> str | None:
    # GitHub never creates a repository on `git push` (a push to a missing repository is refused), so creation,
    # transfer and visibility always go through `gh`
    # shortcut: reads the literal command only (a variable, alias or execute_code subprocess passes); needs an OS sandbox to close
    if tool_name.startswith("mcp__"):
        action = tool_name.rsplit("__", 1)[-1].lower()
        return _POST_MSG + tool_name if _MCP_WRITE.search(action) and _MCP_CONTENT.search(action) else None
    if tool_name != "terminal" or not isinstance(args, dict):
        return None
    parts, current = [], []
    for token in permissions._lex(str(args.get("command") or ""), True) + [";"]:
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
            inner = _publication(tool_name, {"command": inner_command})
            if inner:
                return inner
            continue
        w = _gh_args(head)
        if w is not None:
            if posixpath.basename(head[0]) == "gh" and _gh_publishes(w):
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
                if prog == "gh" and _gh_publishes(g):
                    return _REPO_MSG + shlex.join(part)
                if _posts(prog, g):
                    return _POST_MSG + shlex.join(part)
    return None


def _cwd(task_id: str) -> str | None:
    from tools.approval import get_current_session_key
    from tools.file_tools import _get_file_ops
    from tools.terminal_tool import get_session_cwd

    return get_session_cwd(get_current_session_key(default="") or task_id or "") or (
        getattr(_get_file_ops(task_id or "default").env, "cwd", None) if _live(task_id) else None
    )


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
                if kw:  # the cwd marker would move the session's env.cwd to wherever this read ended
                    ops.env.cwd = prev
        return result.exit_code, result.stdout

    return run


def _abs(task_id: str, cwd: str, run: bool = True, deadline: float | None = None) -> str | None:
    if posixpath.isabs(cwd):
        return cwd
    key = (task_id, cwd)
    with _LOCK:
        hit = _RESOLVED.get(key)
    if hit or not run:
        return hit
    # `~` stays unquoted so the remote shell expands it (tools/terminal_tool.py:752)
    target = (
        "~"
        if cwd == "~"
        else "~/" + shlex.quote(cwd[2:])
        if cwd.startswith("~/")
        else shlex.quote(cwd)
    )
    # a remote ops._exec already cd's into env.cwd (tools/file_operations.py:229-239), so a relative cwd needs `pwd` only
    cd = "" if target == shlex.quote(cwd) and cwd != "~" and not _local() else f"cd {target} && "
    # one round trip also caches the home, so a later `~` check costs no extra cold call
    code, out = _bounded(_runner(task_id, None), deadline)(f"{cd}pwd && cd ~ && pwd", _COLD_TIMEOUT)
    lines = out.strip().splitlines()
    path, home = (lines[-2], lines[-1]) if len(lines) >= 2 else ("", "")
    if code != 0 or not posixpath.isabs(path) or not posixpath.isabs(home):
        raise project.ProjectError(f"cannot resolve session cwd {cwd!r}")
    with _LOCK:
        _RESOLVED[key] = path
        _RESOLVED[(task_id, "~")] = home
    return path


def _load(run: project.Runner, cwd: str) -> project.Project | None:
    code, out = run(_STAMP.format(cwd=shlex.quote(cwd), dirs=" ".join(project.agent_dirs())), project.TIMEOUT)
    stamp = out.strip() if code == 0 else ""
    with _LOCK:
        hit = _CACHE.get(cwd)
    if hit and stamp and hit[0] == stamp:
        return hit[1]
    found = project.load(run, cwd)
    if found is None:
        return None
    with _LOCK:
        _CACHE[cwd] = (stamp, found)
    return found


def _fire(
    event: str,
    task_id: str,
    session_id: str,
    cold: bool = False,
    deadline: float | None = None,
    **extra: Any,
) -> dict[str, str] | None:
    with _LOCK:
        if not _CACHE:
            return None
    if not _live(task_id):
        return None
    cwd = _cwd(task_id)
    cwd = cwd and _abs(task_id, cwd, cold, deadline)
    with _LOCK:
        hit = _CACHE.get(cwd) if cwd else None
    if not hit:
        return None
    payload = {"session_id": session_id, "cwd": cwd, **extra}
    got = hooks.run(event, payload, hit[1], lambda: _runner(task_id, cwd), deadline)
    if (
        hit[1].root in hooks.STALE
    ):  # a pinned script changed: reload so the new hashes show up as untrusted
        hooks.STALE.discard(hit[1].root)
        with _LOCK:
            _CACHE.pop(cwd, None)
    return got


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
        cwd = _abs(task_id, _cwd(task_id) or "", False)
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
        cwd = _cwd(task_id)
        cwd = cwd and _abs(task_id, cwd, True, deadline)
        if not cwd:
            return None
        found = _load(_bounded(_runner(task_id, cwd), deadline), cwd)
        if found is None:
            return None
        with _LOCK:
            touched = set(_TOUCHED.get((session_id or task_id, found.root), ()))
        text = context.build(found, touched)
        with _LOCK:
            key = session_id or task_id
            first = not key or key not in _SENT
            same = bool(key) and _SENT.get(key) == text
            if key:
                _SENT[key] = text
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


def _rules(
    task_id: str, cold_load: bool, deadline: float | None = None
) -> tuple[permissions.Rules, str] | None:
    raw = _cwd(task_id)
    if not raw:
        return None
    with _LOCK:
        failed = _FAILED.get((task_id, raw))
    if cold_load and failed and (left := failed[2] - (time.monotonic() - failed[0])) > 0:
        raise project.ProjectError(f"{failed[1]}; retry in {int(left) + 1}s")
    began = time.monotonic()
    try:
        cwd = _abs(task_id, raw, cold_load, deadline)
        if not cwd:
            return None
        with _LOCK:
            hit = _CACHE.get(cwd)
        found = hit[1] if hit else None
        if found is None and cold_load:
            # one load, no stamp call: stamp + load could pass Hermes' pre_tool_call limit
            found = project.load(_bounded(_runner(task_id, cwd), deadline), cwd, _COLD_TIMEOUT)
    except Exception as exc:
        cost = time.monotonic() - began
        if cost < _FAIL_MIN_COST:
            raise project.ProjectError(f"{exc}; retry now") from exc
        with _LOCK:
            last = _FAILED.get((task_id, raw))
            if last and time.monotonic() - last[0] > last[2] + _FAIL_TTL:
                last = None                      # an old failure is not a repeat
            window = min(_FAIL_TTL, max(2 * cost, 2 * last[2] if last else 0))
            _FAILED[(task_id, raw)] = (time.monotonic(), str(exc), window)
        raise project.ProjectError(f"{exc}; retry in {int(window) + 1}s") from exc
    if found is not None and not hit:
        with _LOCK:
            _CACHE[cwd] = ("", found)
            _FAILED.pop((task_id, raw), None)
    if found is None:
        return None
    with _LOCK:
        cached = _RULES.get(cwd)
        if not cached or cached[0] is not found:
            cached = _RULES[cwd] = (found, permissions.Rules.from_project(found))
    return cached[1], cwd


def _expander(task_id: str, deadline: float | None):
    def expand(pattern: str, wd: str) -> list[str]:
        run = _bounded(_runner(task_id, wd), deadline)
        code, out = run(project.glob_command(wd, pattern), _GLOB_TIMEOUT)
        line = next((x for x in (out or "").splitlines() if x.startswith("REGULA-GLOB ")), None)
        if code != 0 or line is None:
            raise project.ProjectError(f"cannot expand glob {pattern!r} (exit {code})")
        return json.loads(line[len("REGULA-GLOB ") :])

    return expand


def _hooks(
    tool_name: str, args: Any, task_id: str, session_id: str, deadline: float | None = None
) -> dict[str, str] | None:
    try:
        return _fire(
            "PreToolUse",
            task_id,
            session_id,
            deadline=deadline,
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




def _ledgers() -> tuple[str, ...]:
    return (tuple(f"/{d}/pending.md" for d in project.doc_roots()) + tuple(f"/{d}/PENDENCIAS.md" for d in project.agent_dirs())
            + ("/docs/MEMORIA.md",))


# the core shows the reply written after this nudge in place of the one above it
REWRITE_WHOLE_REPLY = (
    "Your next reply replaces the one above on the user's screen: write the whole reply again, "
    "with this settled in it, never only the part about this note."
)


def pre_verify(final_response: Any = "", changed_paths: Any = (), attempt: int = 0, **_: Any) -> dict[str, str] | None:
    # one nudge per turn: a reply that only mentions the words in passing is not trapped
    if attempt or not isinstance(final_response, str):
        return None
    said = gate.PENDING_REPLY.search(final_response)
    if not said or any(("/" + str(p)).endswith(_ledgers()) for p in changed_paths or ()):
        return None
    return {
        "action": "continue",
        "message": (
            f"regula: your reply names a pending item ({said.group(0)!r}) but this turn wrote no ledger "
            f"line. Record each one now: {gate.LEDGER_LINE} in the repo's pending.md "
            "(docs/ or the agent folder), plus a Kanban card. "
            "If nothing is actually pending, finish without changes. "
            f"{REWRITE_WHOLE_REPLY}"
        ),
    }


def _gate(tool_name: str, args: Any, task_id: str, deadline: float) -> dict[str, str] | None:
    a = args if isinstance(args, dict) else {}
    if tool_name.startswith("mcp__") and tool_name.endswith("create_commit_status"):
        got = gate.signed(json.dumps(a, default=str))
        return {"action": "block", "message": got} if got else None
    if tool_name not in _SHELL:
        return None
    text = a.get({"terminal": "command", "execute_code": "code"}.get(tool_name, "data"))
    if not isinstance(text, str):
        return None
    found_kinds = gate.code_kinds(text) if tool_name == "execute_code" else gate.kinds(text)
    if not found_kinds:
        return None
    if "status" in found_kinds and (gate.signed(text) if tool_name == "execute_code" else gate.check("status", text, None, None)):
        return {"action": "block", "message": gate.sign_message()}
    if found_kinds == ["status"]:
        return None
    if not _live(task_id):
        # opening the remote terminal here can outlast the 30 s hook limit
        return {"action": "block", "message": "regula: the terminal is not open yet; run `pwd` first, then repeat the command"}
    try:
        raw = (a.get("workdir") if tool_name == "terminal" else None) or _cwd(task_id) or "."
        base = _abs(task_id, raw, _live(task_id), deadline)
        for k in (k for k in found_kinds if k != "status"):
            where = _abs(task_id, gate.where(text, base, k), True, deadline) if tool_name == "terminal" else base
            run = _bounded(_runner(task_id, where), deadline)
            found = project.load(run, where, _COLD_TIMEOUT)
            if found is None:
                continue
            got = gate.check(k, text, run, found, where)
            if got:
                return {"action": "block", "message": got}
    except Exception as exc:
        return {"action": "block", "message": f"{gate.INFRA} ({exc})"}
    return None


def pre_tool_call(
    tool_name: str = "", args: Any = None, task_id: str = "", session_id: str = "", **_: Any
) -> dict[str, str] | None:
    deadline = time.monotonic() + _DEADLINE
    gated = tool_name in _GATED
    if gated and hooks.touches_store(args):
        return {"action": "block", "message": "regula: the hook trust store is user-only"}
    blocked = _gate(tool_name, args, task_id, deadline)
    if blocked:
        return blocked
    mcp = tool_name.startswith("mcp__")
    if not gated and not mcp:
        return _hooks(tool_name, args, task_id, session_id, deadline)
    try:
        live = _live(task_id)
        # shortcut: without a terminal, uncached rules are not checked (it is born on this call); fixed once a hook can wait for it
        got = _rules(task_id, live, deadline)
        # `~` needs the terminal home only when a deny/ask rule could match; without rules it never calls the terminal
        ruled = bool(got and (got[0].deny or got[0].ask))
        # `~/` rules need the terminal home for every path; resolving it fails closed like any `~` path
        needs_home = ruled and gated and ("~" in str(args) or got[0].homed)
        # without a terminal only a home already resolved is used; an unresolvable `~` path or glob fails closed
        home = _abs(task_id, "~", live, deadline) if needs_home else None
        extra = (
            {"expand": _expander(task_id, deadline) if live else None}
            if "expand" in inspect.signature(permissions.Rules.decide).parameters
            else {}
        )
        verdict = got and got[0].decide(
            tool_name, args if isinstance(args, dict) else {}, cwd=got[1], home=home, **extra
        )
    except Exception as exc:
        log.warning("regula: permissions failed: %s", exc)
        if not mcp:
            return {
                "action": "block",
                "message": f"regula: project permissions could not be loaded ({exc})",
            }
        verdict = None  # like other non-path tools, a load error must not stop every MCP call
    action, text = verdict or (None, "")
    if action == "block":
        if not live and "cannot " in text:
            text += " (no terminal yet: run a command without ~ or globs first, e.g. `pwd`)"
        return {"action": "block", "message": text}
    published = _publication(tool_name, args)
    # shortcut: on an ask rule PreToolUse hooks run before the user answers, so their side effects happen even if the call is then denied; move hooks after approval if Hermes exposes a post-approval hook
    got = _hooks(tool_name, args, task_id, session_id, deadline)
    if got and got["action"] == "block":
        return got
    if published:
        # no rule_key: the allowlist key hashes the message, so an "always" answer covers this exact command only
        return {"action": "approve", "message": published}
    if not verdict:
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
        got = _rules(task_id, False)
        data = json.loads(result)
        if not got or not isinstance(data, dict):
            return None
        denied, hidden = _hidden(*got, task_id), 0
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


def mode() -> str:
    # files, not config: `ls` proves the state and `rm` undoes it without a restart
    base = hooks._store_path().parent
    if (base / "OFF").exists():
        return "off"
    return "shadow" if (base / "SHADOW").exists() else "on"


_REASONS = (
    ("regula: the hook trust store is user-only", "trust_store"),
    ("regula: only the reviewer and the acceptance tester sign", "sign"),
    ("regula: the terminal is not open yet", "terminal_not_open"),
    ("regula: PR blocked", "pr"),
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
    audit.refusal("regula", ev, kwargs.get("tool_name", ""), reason, mode=current,
                  session=kwargs.get("session_id", ""), call=kwargs.get("tool_call_id", ""), detail=detail)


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
                audit.refusal("regula", "denied", kwargs.get("tool_name", ""), "approval", mode=mode(),
                              session=kwargs.get("session_id", ""), call=call)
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
                    audit.refusal("regula", "slow", kwargs.get("tool_name", ""), "over_hook_limit", mode=mode(),
                                  session=kwargs.get("session_id", ""), call=kwargs.get("tool_call_id", ""))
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


def _switched(name: str, fn: Any) -> Any:
    def run(*args: Any, **kwargs: Any) -> Any:
        # checked before the mode: OFF must not lift the guard that keeps the model off the switch files
        if name == "pre_tool_call" and kwargs.get("tool_name") in _GATED and (
            hooks.touches_store(kwargs.get("args")) or _SWITCH_FILE.search(json.dumps(kwargs.get("args"), default=str))
        ):
            return {"action": "block", "message": "regula: the hook trust store is user-only"}
        current = mode()
        if current == "off":
            published = name == "pre_tool_call" and _publication(kwargs.get("tool_name", ""), kwargs.get("args"))
            # OFF lifts project rules and hooks, not the user's say on what gets published
            return {"action": "approve", "message": published} if published else None
        got = fn(*args, **kwargs)
        if current != "shadow" or name != "pre_tool_call" or not isinstance(got, dict):
            return got
        # shadow lifts only load failures (the 2026-12-04 class); rules, hooks and unprovable paths stay enforced
        if got.get("action") != "block" or not str(got.get("message", "")).startswith(_INFRA):
            return got
        log.warning("regula: shadow would %s %s: %s", got.get("action"), kwargs.get("tool_name"), got.get("message"))
        _refused("would_block", got, kwargs, current)
        return None

    return run


for _name in ("pre_llm_call", "post_tool_call", "pre_tool_call", "transform_tool_result", "post_llm_call", "on_session_finalize", "pre_verify"):
    globals()[_name] = _audited(_name, _switched(_name, globals()[_name]))


def register(ctx: Any) -> None:
    if hasattr(ctx, "register_command"):  # older Hermes hosts lack it; hooks then stay untrusted
        ctx.register_command(
            "regula",
            hooks.command,
            "List or trust project hooks",
            "list | trust <id> | revoke <id>",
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
