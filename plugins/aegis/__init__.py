"""Hermes adapter for aegis.gates. Wiring only: every decision lives in gates/.

Modes (``core.switches``), from the profile config unless a command set them, else off:
  ``gates``   off | shadow | on   - on blocks; shadow records what it would have blocked
  ``research`` off | shadow | on  - remind to look facts up, flag answers that state them unsourced
  ``verify``  off | on            - after a command, report source files that changed; flag an answer
                                    that says checks pass when code changed after they last ran
  ``polling`` off | on            - refuse a foreground ``sleep N; check`` (on unless set off)
  ``waiting`` off | on            - wait inside the plugin for a ``sleep N; check`` instead (on unless set off)
  ``held``    off | on            - retry a call regula blocked only because it could not load permissions (on unless set off)
  ``gaps``    off | shadow | on   - on hands the turn back when the answer leaves a test gap in changed code
"""

from __future__ import annotations

import contextvars
import json
import os
import posixpath
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .core import limits, switches
from .fundamentum import audit as refusals, shell, terminal as workspace
from .fundamentum.config import setting
from .gates import (
    activation,
    audit,
    evidence,
    gaps,
    gate,
    handoff,
    held,
    polling,
    research,
    skills,
    spawn,
    verify,
    waiting,
)

FEATURES = (
    "gates",
    "research",
    "verify",
    "polling",
    "waiting",
    "held",
    "gaps",
    "handoff",
    "skills",
)
_MIDDLEWARE = threading.Event()  # set by register() once Hermes took the tool_execution middleware
RESEARCH_WAIT_SECONDS = 6.0
# Hermes gives pre_tool_call 30 s; past that it blocks the call, and keeps blocking the agent's later
# calls while the hook still runs. The check answers (or the call is refused) before that.
GATE_WAIT_SECONDS = 20.0
STALLED = (
    f"Aegis gates: the check did not finish in {GATE_WAIT_SECONDS:.0f} s, so the call was not allowed. "
    "The terminal host is slow or the command is too long: split the command, and do not repeat it as it is."
)
# checks running at once; with gates on, a call to check waits for a slot, unless _JAM holds them all
MAX_STUCK_GATES = 3
BUSY = (
    "Aegis gates: the checks of earlier calls left no time to check this one, so it was not allowed. "
    "Send fewer calls at once, and try again once, after the earlier ones end; if it is refused again, "
    "split the command or tell the user."
)
_SLOT_POLL = 0.02  # seconds between looks for a free slot
MAX_SEARCHES_PER_TURN = (
    8  # cap granular search_files calls in a single turn before forcing read_file/codegraph
)
_SEARCH_COUNTS: Dict[tuple, int] = {}  # (session, turn) -> count
_GATE_WORKERS: list = []
_SNAPSHOT_WORKERS: list = []  # past the verdict: they no longer hold a slot of the checks
_JAM: list = []  # the checks that outlasted a whole wait: while they hold every slot, nobody waits again
_PENDING: Dict[
    tuple, Optional[Dict[str, Any]]
] = {}  # (session, turn, call id) -> snapshot before a command
_LOCK = threading.Lock()
_SKILLS_SHADOW = threading.Lock()  # one shadow selector run at a time; a busy one skips the turn
# How to reach the machine the agent's terminal runs on; register() points it at Hermes' terminal.
# Unset (tests, scripts), the local disk is that machine.
_WORKSPACE: Optional[Callable[[str], workspace.Workspace]] = None


def _mode(feature: str) -> str:
    return switches.mode(feature)


def _text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):  # content blocks
        return " ".join(str(b.get("text", "")) for b in message if isinstance(b, dict))
    return ""


# -- where the files are ----------------------------------------------------------------------


def _integrate_repo(session_id: str, args: Any) -> Optional[str]:
    """The repo agent_integrate(action="apply") writes into, read from the conversation's mesh team."""
    if not isinstance(args, dict) or args.get("action") != "apply" or not session_id:
        return None
    root = os.environ.get(  # process env, as concilium's store.mesh_root() reads it
        "HERMES_MESH_ROOT", ""
    ).strip()
    try:
        if not root:
            from hermes_constants import get_default_hermes_root

            root = str(get_default_hermes_root() / "mesh")
        for path in sorted(Path(root).glob("*/*/team.json")):
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("parent_session_id") == session_id and not state.get("closed_at"):
                wt = ((state.get("agents") or {}).get(str(args.get("id") or "")) or {}).get(
                    "worktree"
                ) or {}
                return wt.get("repo") if isinstance(wt.get("repo"), str) else None
    except (ImportError, OSError, ValueError, AttributeError):
        return None
    return None


def _space(task_id: str) -> workspace.Lazy:
    factory = _WORKSPACE
    return workspace.Lazy(lambda: factory(task_id) if factory else workspace.LocalWorkspace())


def _run_dir(host: workspace.Workspace, workdir: Any) -> str:
    """Where a call with this ``workdir`` runs."""
    workdir = workdir if isinstance(workdir, str) else ""
    if workdir.startswith("/"):
        return workdir
    if workdir and not workdir.startswith("~") and host.moved:
        raise workspace.ProbeError("a relative workdir does not start from the session's folder")
    return posixpath.normpath(posixpath.join(host.cwd, workdir or "."))


# -- pre_tool_call: the only hook that can stop anything --------------------------------------


def _gate_call(
    tool_name: str,
    args: Any,
    session_id: str,
    turn_id: str,
    task_id: str,
    tool_call_id: str,
    mode: str,
    watch: bool,
    allowed: threading.Event,
    record: threading.Lock,
    deadline: float,
) -> Optional[Dict[str, str]]:
    space = _space(task_id)
    if mode != "off":
        verdict = gate.check(
            tool_name,
            args,
            session_id,
            turn_id,
            workspace=space,
            fork=_in_fork(),
            deadline=deadline,
        )
        if not verdict.allow and record.acquire(blocking=False):
            refusals.refusal(
                "aegis",
                "block" if mode == "on" else "would_block",
                tool_name,
                verdict.reason,
                mode=mode,
                session=session_id,
                call=tool_call_id,
            )
        if mode == "on" and not verdict.allow:
            return verdict.as_hook()
    allowed.set()
    if watch and not _leave_gate():
        # nothing past this point may touch the terminal: no limit covers this worker any more
        if tool_name == "terminal" or args.get("action") == "apply":
            audit.write("verify", {"ev": "snapshot_skipped", "s": session_id, "t": turn_id})
    elif watch:
        try:
            host = space.get()
            workdir = args.get("workdir")
            if tool_name == "agent_integrate":
                workdir = _integrate_repo(session_id, args)
            cwd = _run_dir(host, workdir)
            shot = (
                verify.snapshot(cwd, workspace=host) if workdir or tool_name == "terminal" else None
            )
            pending = {"cwd": cwd, "host": host, "shot": shot}
        except workspace.ProbeError:
            pending = None
        with _LOCK:
            _PENDING[(session_id, turn_id, tool_call_id or tool_name)] = pending
            while len(_PENDING) > 256:
                _PENDING.pop(next(iter(_PENDING)))
    return None


def _start_gate(worker: threading.Thread) -> bool:
    """Start ``worker`` if fewer than MAX_STUCK_GATES checks are running."""
    with _LOCK:
        _GATE_WORKERS[:] = [w for w in _GATE_WORKERS if w.is_alive()]
        if len(_GATE_WORKERS) >= MAX_STUCK_GATES:
            return False
        worker.start()
        _GATE_WORKERS.append(worker)
        return True


def _leave_gate() -> bool:
    """Free this worker's slot; False if MAX_STUCK_GATES snapshots are already running."""
    me = threading.current_thread()
    with _LOCK:
        _GATE_WORKERS[:] = [w for w in _GATE_WORKERS if w is not me]
        _SNAPSHOT_WORKERS[:] = [w for w in _SNAPSHOT_WORKERS if w.is_alive()]
        if len(_SNAPSHOT_WORKERS) >= MAX_STUCK_GATES:
            return False
        _SNAPSHOT_WORKERS.append(me)
        return True


def pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    turn_id: str = "",
    task_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> Optional[Dict[str, str]]:
    if tool_name == "search_files" and session_id and turn_id and not held.RETRYING.get():
        key = (session_id, turn_id)
        with _LOCK:
            cnt = _SEARCH_COUNTS.get(key, 0) + 1
            _SEARCH_COUNTS[key] = cnt
            while len(_SEARCH_COUNTS) > 256:
                _SEARCH_COUNTS.pop(next(iter(_SEARCH_COUNTS)))
        if cnt > MAX_SEARCHES_PER_TURN:
            msg = (
                "Aegis loop breaker: too many granular searches (search_files) in this turn. "
                "If the file is already found, read its context at once with read_file, or use codegraph_explore."
            )
            refusals.refusal(
                "aegis", "block", tool_name, "search_loop", session=session_id, call=tool_call_id
            )
            return {"action": "block", "message": msg}
    if tool_name == "terminal" and _mode("polling") == "on":
        # the waiting middleware (below) takes `sleep N; check` itself, so refusing it here would defeat it
        takes = (
            _MIDDLEWARE.is_set()
            and _mode("waiting") == "on"
            and waiting.plan(args, waiting.hermes_deadline(tool_name, args)) is not None
        )
        refusal = None if takes else polling.check(args)  # regex only: no worker, no terminal host
        if refusal:
            refusals.refusal(
                "aegis", "block", tool_name, "polling", session=session_id, call=tool_call_id
            )
            return {"action": "block", "message": refusal}
    mode = _mode("gates")
    watch = (
        tool_name in ("terminal", "agent_integrate")
        and isinstance(args, dict)
        and _mode("verify") == "on"
    )
    checked = mode != "off" and gate.applies(tool_name, args)
    if not checked and not watch:
        return None
    must_check = checked and mode == "on"
    deadline = time.monotonic() + GATE_WAIT_SECONDS
    box: Dict[str, Any] = {}
    allowed = threading.Event()  # the verdict is in; only the snapshot for `verify` is left
    record = threading.Lock()  # taken by whoever records the refusal, so one call gets one line

    def work() -> None:
        try:
            box["r"] = _gate_call(
                tool_name,
                args,
                session_id,
                turn_id,
                task_id,
                tool_call_id,
                mode,
                watch,
                allowed,
                record,
                deadline,
            )
        except BaseException as exc:  # re-raised below, so Hermes treats it as before
            box["e"] = exc

    worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
    started = _start_gate(worker)
    holders = list(_GATE_WORKERS)
    jammed = bool(_JAM) and holders == _JAM  # read once: a call already waiting keeps its deadline
    while not started and must_check and not jammed:
        if time.monotonic() >= deadline:
            if _GATE_WORKERS == holders:
                _JAM[:] = holders
            break
        time.sleep(_SLOT_POLL)
        started = _start_gate(worker)
    # most of the time went to the queue: the command is not to blame, and repeating it can work
    queued = not started or deadline - time.monotonic() < GATE_WAIT_SECONDS / 2
    if started:
        worker.join(max(0.0, deadline - time.monotonic()))
        if "e" in box:
            raise box["e"]
        if "r" in box:
            return box["r"]
    # Answer before Hermes' own 30 s: past them it blocks every later call of the agent while the hook runs.
    audit.write("gates", {"ev": "stalled", "tool": tool_name, "s": session_id, "t": turn_id})
    if not must_check or allowed.is_set():
        return None
    if record.acquire(blocking=False):
        reason = "busy" if queued else "stalled"
        refusals.refusal(
            "aegis", "block", tool_name, reason, mode=mode, session=session_id, call=tool_call_id
        )
    return {"action": "block", "message": BUSY if queued else STALLED}


# -- post_tool_call: record evidence, then look at what a command really changed ---------------


def _looked_at(tool_name: str, args: Any) -> Optional[tuple]:
    """(path, kind) when this call counts as looking at a repo: a CodeGraph query, a search, or read_file."""
    if not isinstance(args, dict):
        return None
    name = tool_name.lower()
    if (
        "codegraph" in name
        and "explore" in name
        and isinstance(args.get("projectPath"), str)
        and args.get("projectPath")
        and args.get("query")
    ):
        return args["projectPath"], "codegraph"
    if (
        tool_name == "search_files"
        and isinstance(args.get("path"), str)
        and args.get("path")
        and args.get("pattern")
    ):
        return args["path"], "search"
    if tool_name == "read_file" and isinstance(args.get("path"), str) and args.get("path"):
        return args["path"], "read"
    return None


# CodeGraph answers an unmounted or unindexed project with this text and status "ok"; no code was read.
# The refusal opens the answer whatever wraps it ({"result": ...}, MCP content blocks); code that quotes
# the sentence comes after an "**Exploration" header, far from the start.
_CODEGRAPH_UNINDEXED = re.compile(r"The project at [^\n]{0,500}? isn't indexed with codegraph")


def _unindexed(result: Any) -> bool:
    text = result if isinstance(result, str) else json.dumps(result, default=str)
    match = _CODEGRAPH_UNINDEXED.search(text, 0, 800)
    return bool(match) and match.start() < 120


def _in_fork() -> bool:
    """True in a detached fork (review, side question, plugin): it runs under its parent's session id,
    but what it reads never reaches the parent's context."""
    try:
        from tools.skill_provenance import get_current_write_origin
    except ImportError:  # outside Hermes
        return False
    return get_current_write_origin() not in ("foreground", "assistant_tool")


def _record_evidence(
    tool_name: str, args: Any, session_id: str, turn_id: str, task_id: str, result: Any = None
) -> None:
    looked = _looked_at(tool_name, args)
    if not looked or (_mode("gates") == "off" and _mode("verify") != "on"):
        return
    path, kind = looked
    if kind == "codegraph" and _unindexed(result):
        return
    try:
        facts = (
            _space(task_id)
            .get()
            .inspect({"roots": [path], "paths": [path] if kind == "read" else []})
        )
    except workspace.ProbeError:
        return
    found = (facts.get("roots") or {}).get(path) or {}
    # an indexed root counts through CodeGraph; an unindexed root counts when read or searched
    root = found.get("codegraph") if kind == "codegraph" else found.get("search")
    if kind == "read" and not root:
        info = (facts.get("paths") or {}).get(path) or {}
        root = (
            info.get("real") if info.get("exists") and not info.get("dir") else None
        )  # the file read, only
    if root:
        evidence.record(session_id, turn_id, "codegraph", root, fork=_in_fork())


def post_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    turn_id: str = "",
    status: Optional[str] = None,
    task_id: str = "",
    tool_call_id: str = "",
    result: Any = None,
    **_: Any,
) -> None:
    if tool_name in ("terminal", "agent_integrate"):
        with _LOCK:
            before = _PENDING.pop((session_id, turn_id, tool_call_id or tool_name), None)
    else:
        before = None
    if status != "ok" or not session_id or not turn_id or not isinstance(tool_name, str):
        return None
    if tool_name == "skill_view" and isinstance(args, dict) and args.get("name"):
        audit.write(
            "skills", {"ev": "loaded", "name": str(args["name"]), "s": session_id, "t": turn_id}
        )
    _record_evidence(tool_name, args, session_id, turn_id, task_id, result)
    if gaps.dispatches_tester(tool_name, args):
        with _LOCK:
            _TESTED.add(session_id)
    if handoff.looks_for_access(tool_name, args):
        with _LOCK:
            _LOOKED.pop(session_id, None)
            _LOOKED[session_id] = None
            while len(_LOOKED) > 256:
                _LOOKED.pop(next(iter(_LOOKED)))
    moved: List[str] = []
    if before and before.get("shot") is not None:
        moved = verify.changed(
            before["shot"],
            verify.snapshot(before["cwd"], workspace=before["host"], track=before["shot"]),
        )
        entries = evidence.seen(session_id, turn_id if _in_fork() else "")
        unseen = [p for p in moved if not evidence.covers(entries, "codegraph", p)]
        if unseen:
            audit.write(
                "verify",
                {"ev": "uncovered_change", "n": len(unseen), "s": session_id, "t": turn_id},
            )
    if _mode("verify") == "on":
        _note_checks(tool_name, args, session_id, task_id, before, moved)
    return None


_CHECKS: Dict[
    str, Dict[str, bool]
] = {}  # session -> git root where checks ran -> code edited since


def _note_checks(
    tool_name: str,
    args: Any,
    session: str,
    task_id: str,
    before: Optional[Dict[str, Any]],
    moved: List[str],
) -> None:
    """Keep, per repo, whether code changed after the last test, lint or build run there."""
    if not isinstance(args, dict):
        return
    command = (
        args.get("command")
        if tool_name == "terminal" and isinstance(args.get("command"), str)
        else None
    )

    def read(cwd: Optional[str]) -> Tuple[List[str], List[Optional[str]], bool]:
        """Source files edited, where each check ran (`cd` followed; None: one we cannot follow), and
        whether some write stayed unresolved."""
        plan = shell.parse(command, cwd) if command else None
        edited: List[str] = []
        if tool_name in gate.EDIT_TOOLS and isinstance(args.get("path"), str):
            edited = [args["path"]]
        elif plan:
            edited = plan.files + moved  # moved: what it really wrote
        elif tool_name == "agent_integrate":
            edited = moved
        # docs and data do not make a test run stale
        return (
            [p for p in edited if gate._is_source(p)],
            [r.cwd for r in (verify.checks(plan) if plan else [])],
            bool(plan and plan.unresolved),
        )

    # with no known cwd, None is the cheap reading: a relative edit is only unresolved there
    edited, ran, unresolved = read(before["cwd"] if before else None)
    if not edited and not ran and (before or not unresolved):
        return
    try:
        host = before["host"] if before else _space(task_id).get()
        cwd = before["cwd"] if before else _run_dir(host, args.get("workdir"))
        if not before and command:
            edited, ran, _ = read(cwd)
            if not edited and not ran:
                return
        ran = [d if d.startswith(("/", "~")) else posixpath.join(cwd, d) for d in ran if d]
        dirs = [posixpath.dirname(posixpath.join(cwd, p)) for p in edited] + ran
        # the probe runs one git per folder it is given
        repos = host.inspect({"cwd": cwd, "repos": list(dict.fromkeys(dirs))}).get("repos") or {}
    except workspace.ProbeError:
        return
    with _LOCK:
        seen = _CHECKS.setdefault(session, {})
        for d in dirs[: len(edited)]:
            if repos.get(d) in seen:
                seen[repos[d]] = True
        for d in ran:  # a run after its own edits is fresh
            if repos.get(d):
                seen[repos[d]] = False
        while len(_CHECKS) > 256:
            _CHECKS.pop(next(iter(_CHECKS)))


def _stale_claim(session: str, response_text: str) -> bool:
    with _LOCK:
        stale = any((_CHECKS.get(session) or {}).values())
    if not stale or not limits.admit(shadow=False)[0]:
        return False
    p, cost = verify.claims_checks_pass(response_text, timeout=RESEARCH_WAIT_SECONDS)
    limits.charge(cost)
    audit.write(
        "verify", {"ev": "stale_claim", "p": None if p is None else round(p, 3), "s": session}
    )
    return p is not None and p >= verify.CLAIM_CUT


def subagent_start(
    parent_session_id: str = "", child_session_id: str = "", parent_turn_id: str = "", **_: Any
) -> None:
    evidence.link_child(child_session_id, parent_session_id, parent_turn_id)


def post_compaction(session_id: str = "", old_session_id: str = "", **_: Any) -> None:
    # no _in_fork() check: the core never fires this for a fork that shares its parent's session,
    # and outside a turn the origin may be a leftover from one that ran on the same thread
    # the hook does not say which tool results went, so any committed compaction counts as a loss
    evidence.forget(session_id, old_session_id)


# -- pre_llm_call: remind to look facts up (advice only, never blocks) ------------------------

_SHADOW: list = []  # shadow workers that may still be running; _drain_shadow joins them


def _run(work: Callable[[], Any], mode: str, wait: float) -> Any:
    """Run ``work`` in a worker. Shadow only records, so the turn does not wait for it."""
    box: Dict[str, Any] = {}
    # The copied context carries Hermes' per-profile secret scope into the worker.
    worker = threading.Thread(
        target=contextvars.copy_context().run, args=(lambda: box.update(r=work()),), daemon=True
    )
    worker.start()
    if mode == "shadow":
        with _LOCK:
            _SHADOW[:] = [w for w in _SHADOW if w.is_alive()] + [worker]
        return None
    worker.join(wait)
    return box.get("r")


def _drain_shadow(timeout: float = 10.0) -> None:
    with _LOCK:
        pending = list(_SHADOW)
    for worker in pending:
        worker.join(timeout)


# -- research: look facts up, do not recall them ----------------------------------------------


def _role() -> str:
    home = switches.home()
    if home.parent.name == "profiles" and home.name == research.bot_for():
        return "research"
    return "bot" if setting("HERMES_MESH_AGENT_ID") else "main"


def _evaluate_research(text: str, mode: str, session_id: str, turn_id: str) -> Optional[str]:
    if mode == "off":
        return None
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("research-skip", {"why": why, "s": session_id, "t": turn_id})
        return None

    def work() -> Optional[float]:
        p, cost = research.needs_source(text, timeout=RESEARCH_WAIT_SECONDS)
        limits.charge(cost)
        if p is not None:
            audit.write(
                "research", {"ev": "request", "p": round(p, 3), "s": session_id, "t": turn_id}
            )
        return p

    p = _run(work, mode, RESEARCH_WAIT_SECONDS + 0.5)
    return (
        research.guidance(_role())
        if p is not None and p >= research.REQUEST_CUT and _remind(session_id)
        else None
    )


# The same reminder every turn reads as noise; say it once, again only after a quiet stretch.
REMINDER_QUIET_TURNS = 3
_REMINDED: Dict[str, int] = {}  # session -> turns since the last reminder


def _remind(session: str) -> bool:
    with _LOCK:
        since = _REMINDED.get(session)
        if since is not None and since < REMINDER_QUIET_TURNS:
            return False
        _REMINDED[session] = 0
        while len(_REMINDED) > 256:
            _REMINDED.pop(next(iter(_REMINDED)))
        return True


# a copy of the flag starts a line, after any quote/list marker; a wrapped copy goes on only after a
# line cut at a comma, semicolon or dash, at most 3 times. The exact text is also dropped anywhere.
_FLAG_COPY = re.compile(
    r"^[ \t]*(?:(?:>|[-*+]|\d+[.)])[ \t]*)*⚠\ufe0f?[ \t]*Aegis:"
    r"(?:[^\n]*?[,;\-\u2013\u2014][ \t\r]*\n[ \t]*(?=[a-zß-öø-ÿ])){0,3}[^\n]*",
    re.M,
)
FLAG_ONLY_REPLY = "(Aegis removed a copied warning; the answer had no other text.)"


def transform_llm_output(response_text: str = "", session_id: str = "", **_: Any) -> Optional[str]:
    """Flag a final answer that says checks pass when code changed after the last run."""
    if not isinstance(response_text, str):
        return None
    # the model echoes, paraphrases or translates the flag it saw on earlier answers; only Aegis may add it
    clean = _FLAG_COPY.sub("", response_text).replace(verify.FLAG.strip(), "")
    clean = clean.rstrip() if clean != response_text else clean
    _shadow_handoff(session_id, clean)
    if (
        _mode("verify") == "on"
        and clean.strip()
        and _run(lambda: _stale_claim(session_id, clean), "on", RESEARCH_WAIT_SECONDS + 0.5)
    ):
        return clean + verify.FLAG
    if clean == response_text:
        return None
    # Hermes reads "" as "no rewrite" and would deliver the copy
    return clean if clean.strip() else FLAG_ONLY_REPLY


# Hermes and agent-mesh deliver their notices as user messages; nobody asked anything.
_RUNTIME_NOTICE = activation.NOT_USER


def _history(history: Any, turns: int = 2) -> List[Tuple[str, str]]:
    """The last `turns` exchanges before this request, oldest first; runtime notices and tool turns left out."""
    out: List[Tuple[str, str]] = []
    msgs = history if isinstance(history, list) else []
    if msgs and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "user":
        msgs = msgs[:-1]  # the host already appended the current request
    for m in reversed(msgs):
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        body = _text(m.get("content")).strip()
        if m["role"] == "user" and body.startswith(_RUNTIME_NOTICE):
            if out and out[-1][0] == "agent":
                out.pop()  # that reply answered the notice, not the exchange before it
            continue
        if not body:
            continue
        role = "user" if m["role"] == "user" else "agent"
        if role == "agent" and out and out[-1][0] == "agent":
            continue  # only the reply that closed the exchange, not the narration between tool calls
        out.append((role, body))
        if sum(role == "user" for role, _ in out) == turns:
            break
    return out[::-1]


def pre_llm_call(
    user_message: Any = None,
    session_id: str = "",
    turn_id: str = "",
    conversation_history: Any = None,
    **_: Any,
) -> Optional[Dict[str, str]]:
    text = _text(user_message).strip()
    if text and not text.startswith(_RUNTIME_NOTICE):
        with _LOCK:
            _TESTED.discard(session_id)  # a new request: an earlier dispatch does not cover it
            _LOOKED.pop(session_id, None)
    if not text or text.startswith(_RUNTIME_NOTICE):
        return None
    activation.record_user(session_id, text)
    with _LOCK:
        if session_id in _REMINDED:
            _REMINDED[session_id] += 1
    parts = [_evaluate_research(text, _mode("research"), session_id, turn_id)]
    if (mode := _mode("skills")) == "shadow":
        # shadow only audits: the turn must not wait up to the intent call and index load for nothing
        if _SKILLS_SHADOW.acquire(blocking=False):
            try:
                history = _history(conversation_history)

                def shadow() -> None:
                    try:
                        skills.suggest(text, history, session_id, turn_id, mode)
                    except Exception:
                        audit.write("skills", {"s": session_id, "t": turn_id, "ev": "error"})
                    finally:
                        _SKILLS_SHADOW.release()

                threading.Thread(
                    target=contextvars.copy_context().run, args=(shadow,), daemon=True
                ).start()
            except Exception:  # the thread never started, so it cannot release the lock itself
                _SKILLS_SHADOW.release()
                audit.write("skills", {"s": session_id, "t": turn_id, "ev": "error"})
    elif mode != "off":
        try:
            parts.append(
                skills.suggest(text, _history(conversation_history), session_id, turn_id, mode)
            )
        except Exception:  # the selector never fails a turn
            audit.write("skills", {"s": session_id, "t": turn_id, "ev": "error"})
    advice = "\n\n".join(p for p in parts if p)
    return {"context": advice} if advice else None


# -- handoff: an answer that hands the user work the agent could do (shadow: log only) ----------

_LOOKED: Dict[str, None] = {}  # sessions that looked for access since the last user request


def _shadow_handoff(session: str, response_text: Any) -> None:
    if (
        _mode("handoff") != "shadow"
        or not isinstance(response_text, str)
        or not response_text.strip()
    ):
        return
    with _LOCK:
        looked = session in _LOOKED

    def work() -> None:
        allowed, why = limits.admit(shadow=True)  # takes a file lock: kept off the answer's path
        if not allowed:
            audit.write("handoff-skip", {"why": why, "s": session})
            return
        p, cost = handoff.hands_off(response_text, timeout=RESEARCH_WAIT_SECONDS)
        limits.charge(cost)
        if p is not None:
            audit.write("handoff", {"p": round(p, 3), "looked": looked, "s": session})

    _run(work, "shadow", 0.0)


# -- pre_verify: a test gap left in changed code goes back to the agent -------------------------

_TESTED: set = set()  # sessions that dispatched a tester since the last user request
GAPS_WAIT_SECONDS = 6.0


def _changed_files(paths: List[str]) -> List[str]:
    """The paths the turn edited plus what their repos' worktrees hold modified or untracked."""
    out = set(paths)
    host = _space("").get()
    for top in {posixpath.dirname(p) for p in paths}:
        # shortcut: uncommitted changes only; work committed in an earlier turn is not seen. Upgrade with
        # a diff against the branch base if gaps in committed work keep slipping through.
        out.update(verify.snapshot(top, workspace=host) or ())
    return sorted(out)


def pre_verify(
    session_id: str = "",
    final_response: Any = "",
    changed_paths: Any = None,
    attempt: int = 0,
    **_: Any,
) -> Optional[Dict[str, Any]]:
    mode = _mode("gaps")
    if mode == "off" or attempt or not isinstance(final_response, str) or not changed_paths:
        return None
    with _LOCK:
        if session_id in _TESTED:
            return None
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("gaps-skip", {"why": why, "s": session_id})
        return None

    def work() -> bool:
        edited = [p for p in changed_paths if isinstance(p, str)]
        try:
            changed = _changed_files(edited)
        except workspace.ProbeError:
            changed = edited
        p, cost = gaps.leaves_gap(final_response, changed, timeout=GAPS_WAIT_SECONDS)
        limits.charge(cost)
        if p is None:
            return False
        audit.write("gaps", {"p": round(p, 3), "n": len(changed), "s": session_id})
        return p >= gaps.CUT

    hit = _run(work, mode, GAPS_WAIT_SECONDS + 8.0)
    if not hit:
        return None
    return {"action": "continue", "message": gaps.message(), "replaces_reply": True}


# -- slash commands --------------------------------------------------------------------------

_SOURCES = {
    "state": "command",
    "config": "profile config",
    "default": "default",
    "kill_switch": "KILL SWITCH ON",
}


def cmd_status(_: str = "") -> str:
    """Show effective switch modes and rate/spend brakes."""
    modes = switches.describe(*FEATURES)
    st = limits.status()
    lines = ["Aegis status:"]
    for f in FEATURES:
        m = modes.get(f, {})
        lines.append(
            f"  {f:8}: {m.get('mode', 'off')} ({_SOURCES.get(m.get('source'), m.get('source'))})"
        )
    lines.append(
        f"Limits: {st.get('this_minute', 0)}/{st.get('rpm', 1000)} rpm | "
        f"${st.get('spent_today_usd', 0.0):.4f}/${st.get('daily_usd', 1.0):.2f} today"
    )
    return "\n".join(lines)


def cmd_shadow_on(_: str = "") -> str:
    """Set gates and research to shadow mode; verify to on."""
    for f in ("gates", "research"):
        switches.set_mode(f, "shadow")
    switches.set_mode("verify", "on")
    return "Aegis: shadow mode on for gates and research (verify: on)."


def cmd_shadow_off(_: str = "") -> str:
    """Set all features to off."""
    for f in FEATURES:
        switches.set_mode(f, "off")
    return "Aegis: every feature off."


def cmd_reset(_: str = "") -> str:
    """Drop the modes set by commands in this profile; its config applies again."""
    switches.reset()
    return "Aegis: modes set by command dropped; the profile config applies."


def _spawn_gate(kw: Dict[str, Any]) -> Any:
    """execute_code: every process the script starts goes through the shell gate with its final argv."""
    session, turn, mode = kw.get("session_id") or "", kw.get("turn_id") or "", _mode("gates")
    space = _space(kw.get("task_id") or "")
    fork = _in_fork()  # read here: check() may run in a thread without this context

    def check(command: str, cwd: str, refuse: bool = False) -> Dict[str, Any]:
        if refuse:  # ctypes reaching a libc spawn: there is no argv to judge
            reason, code = (
                f"Aegis: {command} through ctypes is blocked; use subprocess.",
                "ctypes_spawn",
            )
        else:
            verdict = gate.check(
                "terminal",
                {"command": command, "workdir": cwd},
                session,
                turn,
                workspace=space,
                fork=fork,
            )
            if verdict.allow:
                return {"allow": True}
            reason = code = verdict.reason
        refusals.refusal(
            "aegis",
            "block" if mode == "on" else "would_block",
            "execute_code.spawn",
            code,
            mode=mode,
            session=session,
            call=kw.get("tool_call_id") or "",
            detail=command if refuse else "",
        )
        return {"allow": mode != "on", "reason": reason}

    def run(command: str, timeout: int):
        host = space.get()
        if host.remote:
            return host._run(command, timeout)
        done = subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True, timeout=timeout
        )
        return done.returncode, done.stdout

    return spawn.run(
        kw.get("args"), kw["next_call"], run, check, on=mode != "off", strict=mode == "on"
    )


def tool_execution(**kw: Any) -> Any:
    """Middleware: a foreground `sleep N; check` waits here, not in a model turn; a regula block that is only a
    failed permission load is held and retried; execute_code gets the subprocess gate. Anything else, and any
    failure before the first check, goes down the normal chain."""
    next_call, args, name = kw["next_call"], kw.get("args"), kw.get("tool_name") or ""
    if name == "execute_code":
        return _spawn_gate(kw)
    session, turn = kw.get("session_id") or "", kw.get("turn_id") or ""
    ids = {
        k: kw.get(k)
        for k in (
            "task_id",
            "session_id",
            "tool_call_id",
            "turn_id",
            "api_request_id",
            "conversation_id",
        )
    }
    if name == "terminal" and _mode("waiting") == "on":
        deadline = waiting.hermes_deadline(name, args)
        taken = waiting.plan(args, deadline, session)
        if taken is not None:
            return waiting.run(
                taken[0], taken[1], args, next_call, held.hooked(name, ids), session, turn, deadline
            )
    began = time.monotonic()
    result = next_call(args)
    message = held.blocked(result) if name in held.TOOLS and _mode("held") == "on" else None
    if message is None:
        return result
    budget = waiting.hermes_deadline(name, args)
    if (
        budget is not None
    ):  # Hermes' clock started before the first call, which can take ~10 s on a cold regula load
        budget -= time.monotonic() - began
    return held.run(result, message, args, held.hooked(name, ids), session, turn, budget)


def _timed(**kw: Any) -> Optional[Dict[str, str]]:
    start = time.monotonic()
    try:
        return pre_tool_call(**kw)
    finally:
        if time.monotonic() - start >= refusals.HOOK_LIMIT:
            refusals.refusal(
                "aegis",
                "slow",
                kw.get("tool_name") or "",
                "over_hook_limit",
                mode=_mode("gates"),
                session=kw.get("session_id") or "",
                call=kw.get("tool_call_id") or "",
            )


def register(ctx: Any) -> None:
    global _WORKSPACE
    try:
        import tools.file_tools  # noqa: F401  inside Hermes: files live wherever its terminal runs

        _WORKSPACE = workspace.for_task
    except ImportError:
        _WORKSPACE = None
    if hasattr(ctx, "get_config"):
        switches.configure(lambda: ctx.get_config("modes"))
    if hasattr(
        ctx, "register_middleware"
    ):  # Hermes before the middleware contract keeps the polling gate
        ctx.register_middleware("tool_execution", tool_execution)
        _MIDDLEWARE.set()
    else:
        _MIDDLEWARE.clear()
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", _timed)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("subagent_start", subagent_start)
    ctx.register_hook("post_compaction", post_compaction)
    ctx.register_hook("transform_llm_output", transform_llm_output)
    ctx.register_hook("pre_verify", pre_verify)
    if hasattr(ctx, "register_tool"):
        ctx.register_tool(
            name="plugin_enable",
            toolset="aegis",
            schema=activation.SCHEMA,
            handler=activation.tool,
            emoji="🔌",
            description=activation.SCHEMA["description"],
        )
    model = ctx.get_config("skills_model") if hasattr(ctx, "get_config") else None
    model = model.strip() if isinstance(model, str) else ""
    if hasattr(ctx, "register_auxiliary_task"):
        ctx.register_auxiliary_task(
            "aegis_skill_intent",
            display_name="Aegis skill intent",
            description="Rewrites a request as skill-search keywords.",
            defaults={"model": model} if model else None,
        )
    # shortcut: the model is read once at load, so a new value needs a plugin reload, upgrade if a profile must change it per turn
    skills.LLM = getattr(ctx, "llm", None) if model else None
    if hasattr(ctx, "register_command"):
        ctx.register_command(
            "aegis-status", cmd_status, description="Show Aegis switches and brakes status."
        )
        ctx.register_command(
            "aegis-shadow-on",
            cmd_shadow_on,
            description="Enable shadow mode for gates and research.",
        )
        ctx.register_command(
            "aegis-shadow-off", cmd_shadow_off, description="Turn off all Aegis features."
        )
        ctx.register_command(
            "aegis-reset", cmd_reset, description="Drop command-set modes; use the profile config."
        )
