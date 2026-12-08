"""Hermes adapter for aegis.gates. Wiring only: every decision lives in gates/.

Modes (``core.switches``), from the profile config unless a command set them, else off:
  ``gates``   off | shadow | on   - on blocks; shadow records what it would have blocked
  ``research`` off | shadow | on  - remind to look facts up, flag answers that state them unsourced
  ``verify``  off | on            - after a command, report source files that changed
  ``polling`` off | on            - refuse a foreground ``sleep N; check`` (on unless set off)
  ``waiting`` off | on            - wait inside the plugin for a ``sleep N; check`` instead (on unless set off)
"""
from __future__ import annotations

import contextvars
import json
import posixpath
import re
import threading
from typing import Any, Callable, Dict, List, Optional

from .core import limits, switches
from .fundamentum import terminal as workspace
from .fundamentum.config import setting
from .gates import audit, evidence, gate, polling, research, verify, waiting

FEATURES = ("gates", "research", "verify", "polling", "waiting")
_MIDDLEWARE = threading.Event()   # set by register() once Hermes took the tool_execution middleware
RESEARCH_WAIT_SECONDS = 6.0
# Hermes gives pre_tool_call 30 s; past that it blocks the call, and keeps blocking the agent's later
# calls while the hook still runs. The check answers (or is let through) before that.
GATE_WAIT_SECONDS = 20.0
MAX_STUCK_GATES = 3          # checks still hung on the terminal host before new ones are not even started
MAX_SEARCHES_PER_TURN = 8    # cap granular search_files calls in a single turn before forcing read_file/codegraph
_SEARCH_COUNTS: Dict[tuple, int] = {}  # (session, turn) -> count
_GATE_WORKERS: list = []
_PENDING: Dict[tuple, Optional[Dict[str, Any]]] = {}   # (session, turn, call id) -> snapshot before a command
_LOCK = threading.Lock()
# How to reach the machine the agent's terminal runs on; register() points it at Hermes' terminal.
# Unset (tests, scripts), the local disk is that machine.
_WORKSPACE: Optional[Callable[[str], workspace.Workspace]] = None


def _mode(feature: str) -> str:
    return switches.mode(feature)


def _text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):   # content blocks
        return " ".join(str(b.get("text", "")) for b in message if isinstance(b, dict))
    return ""


# -- where the files are ----------------------------------------------------------------------

def _space(task_id: str) -> workspace.Lazy:
    factory = _WORKSPACE
    return workspace.Lazy(lambda: factory(task_id) if factory else workspace.LocalWorkspace())


# -- pre_tool_call: the only hook that can stop anything --------------------------------------

def _gate_call(tool_name: str, args: Any, session_id: str, turn_id: str, task_id: str, tool_call_id: str,
               mode: str, watch: bool) -> Optional[Dict[str, str]]:
    space = _space(task_id)
    if mode != "off":
        verdict = gate.check(tool_name, args, session_id, turn_id, workspace=space)
        if not verdict.allow:
            audit.write("gates", {"ev": "block" if mode == "on" else "would_block", "tool": tool_name,
                                  "reason": verdict.reason, "s": session_id, "t": turn_id})
        if mode == "on" and not verdict.allow:
            return verdict.as_hook()
    if watch:
        try:
            host = space.get()
            workdir = args.get("workdir") if isinstance(args.get("workdir"), str) else ""
            cwd = workdir if workdir.startswith("/") else posixpath.normpath(posixpath.join(host.cwd, workdir or "."))
            pending = {"cwd": cwd, "host": host, "shot": verify.snapshot(cwd, workspace=host)}
        except workspace.ProbeError:
            pending = None
        with _LOCK:
            _PENDING[(session_id, turn_id, tool_call_id or "terminal")] = pending
            while len(_PENDING) > 256:
                _PENDING.pop(next(iter(_PENDING)))
    return None


def pre_tool_call(tool_name: str = "", args: Any = None, session_id: str = "", turn_id: str = "",
                  task_id: str = "", tool_call_id: str = "", **_: Any) -> Optional[Dict[str, str]]:
    if tool_name == "search_files" and session_id and turn_id:
        key = (session_id, turn_id)
        with _LOCK:
            cnt = _SEARCH_COUNTS.get(key, 0) + 1
            _SEARCH_COUNTS[key] = cnt
            while len(_SEARCH_COUNTS) > 256:
                _SEARCH_COUNTS.pop(next(iter(_SEARCH_COUNTS)))
        if cnt > MAX_SEARCHES_PER_TURN:
            msg = ("Aegis loop breaker: too many granular searches (search_files) in this turn. "
                   "If the file is already found, read its context at once with read_file, or use codegraph_explore.")
            audit.write("gates", {"ev": "block", "tool": tool_name, "reason": "search_loop", "s": session_id, "t": turn_id})
            return {"action": "block", "message": msg}
    if tool_name == "terminal" and _mode("polling") == "on":
        # the waiting middleware (below) takes `sleep N; check` itself, so refusing it here would defeat it
        takes = _MIDDLEWARE.is_set() and _mode("waiting") == "on" and waiting.plan(args) is not None
        refusal = None if takes else polling.check(args)    # regex only: no worker, no terminal host
        if refusal:
            audit.write("gates", {"ev": "block", "tool": tool_name, "reason": "polling", "s": session_id, "t": turn_id})
            return {"action": "block", "message": refusal}
    mode = _mode("gates")
    watch = tool_name == "terminal" and isinstance(args, dict) and _mode("verify") == "on"
    if mode == "off" and not watch:
        return None
    with _LOCK:
        _GATE_WORKERS[:] = [w for w in _GATE_WORKERS if w.is_alive()]
        jammed = len(_GATE_WORKERS) >= MAX_STUCK_GATES
    if not jammed:
        box: Dict[str, Any] = {}

        def work() -> None:
            try:
                box["r"] = _gate_call(tool_name, args, session_id, turn_id, task_id, tool_call_id, mode, watch)
            except BaseException as exc:   # re-raised below, so Hermes treats it as before
                box["e"] = exc

        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
        worker.start()
        with _LOCK:
            _GATE_WORKERS.append(worker)
        worker.join(GATE_WAIT_SECONDS)
        if "e" in box:
            raise box["e"]
        if "r" in box:
            return box["r"]
    # The terminal host did not answer in time. Hermes blocks the call when a pre_tool_call hook passes
    # its own 30 s and then every later call of the agent while that hook is still running; letting
    # this one through costs one unchecked call, not the whole agent.
    audit.write("gates", {"ev": "stalled", "tool": tool_name, "s": session_id, "t": turn_id})
    return None


# -- post_tool_call: record evidence, then look at what a command really changed ---------------

def _looked_at(tool_name: str, args: Any) -> Optional[tuple]:
    """(path, kind) when this call counts as looking at a repo: a CodeGraph query, a search, or read_file."""
    if not isinstance(args, dict):
        return None
    name = tool_name.lower()
    if "codegraph" in name and "explore" in name and isinstance(args.get("projectPath"), str) \
            and args.get("projectPath") and args.get("query"):
        return args["projectPath"], "codegraph"
    if tool_name == "search_files" and isinstance(args.get("path"), str) and args.get("path") and args.get("pattern"):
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


def _record_evidence(tool_name: str, args: Any, session_id: str, turn_id: str, task_id: str,
                     result: Any = None) -> None:
    looked = _looked_at(tool_name, args)
    if not looked or (_mode("gates") == "off" and _mode("verify") != "on"):
        return
    path, kind = looked
    if kind == "codegraph" and _unindexed(result):
        return
    try:
        facts = _space(task_id).get().inspect({"roots": [path], "paths": [path] if kind == "read" else []})
    except workspace.ProbeError:
        return
    found = (facts.get("roots") or {}).get(path) or {}
    # an indexed root counts through CodeGraph; an unindexed root counts when read or searched
    root = found.get("codegraph") if kind == "codegraph" else found.get("search")
    if kind == "read" and not root:
        info = (facts.get("paths") or {}).get(path) or {}
        root = info.get("real") if info.get("exists") and not info.get("dir") else None   # the file read, only
    if root:
        evidence.record(session_id, turn_id, "codegraph", root)


def post_tool_call(tool_name: str = "", args: Any = None, session_id: str = "", turn_id: str = "",
                   status: Optional[str] = None, task_id: str = "", tool_call_id: str = "",
                   result: Any = None, **_: Any) -> None:
    if tool_name == "terminal":
        with _LOCK:
            before = _PENDING.pop((session_id, turn_id, tool_call_id or "terminal"), None)
    else:
        before = None
    if status != "ok" or not session_id or not turn_id or not isinstance(tool_name, str):
        return None
    _record_evidence(tool_name, args, session_id, turn_id, task_id, result)
    if before and before.get("shot") is not None:
        moved = verify.changed(before["shot"], verify.snapshot(before["cwd"], workspace=before["host"]))
        unseen = [p for p in moved if not evidence.covers(evidence.seen(session_id, turn_id), "codegraph", p)]
        if unseen:
            audit.write("verify", {"ev": "uncovered_change", "n": len(unseen), "s": session_id, "t": turn_id})
    if _mode("research") != "off" and research.is_lookup(tool_name, args):
        _note_lookup(session_id, turn_id)
    return None


def _note_lookup(session: str, turn: str) -> None:
    evidence.record(session, turn, "lookup", "/")
    _remember_research(session, turn)
    parent = evidence.parent_of(session)
    if parent:                      # a subagent's lookup sources the answer of the turn that spawned it
        evidence.record(parent[0], parent[1], "lookup", "/")
        _remember_research(*parent)


def _remember_research(session: str, turn: str) -> None:
    """Keep the latest questions this session looked things up for; later turns often reuse them."""
    with _LOCK:
        request = _REQUESTS.get((session, turn))
        if not request:
            return
        recent = [q for q in _RESEARCHED.pop(session, []) if q != request]
        _RESEARCHED[session] = (recent + [request])[-RESEARCHED_PER_SESSION:]
        while len(_RESEARCHED) > 256:
            _RESEARCHED.pop(next(iter(_RESEARCHED)))


def _looked_up(session: str, turn: str) -> bool:
    return "lookup:/" in evidence.seen(session, turn, kind="lookup")


def subagent_start(parent_session_id: str = "", child_session_id: str = "", parent_turn_id: str = "",
                   **_: Any) -> None:
    evidence.link_child(child_session_id, parent_session_id, parent_turn_id)


# -- pre_llm_call: remind to look facts up (advice only, never blocks) ------------------------

_SHADOW: list = []   # shadow workers that may still be running; _drain_shadow joins them


def _run(work: Callable[[], Any], mode: str, wait: float) -> Any:
    """Run ``work`` in a worker. Shadow only records, so the turn does not wait for it."""
    box: Dict[str, Any] = {}
    # The copied context carries Hermes' per-profile secret scope into the worker.
    worker = threading.Thread(target=contextvars.copy_context().run, args=(lambda: box.update(r=work()),),
                              daemon=True)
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

_REQUESTS: Dict[tuple, str] = {}   # (session, turn) -> the user's message, for the answer check
_RESEARCHED: Dict[str, List[str]] = {}   # session -> latest questions answered with a lookup
RESEARCHED_PER_SESSION = 3


def _role() -> str:
    home = switches.home()
    if home.parent.name == "profiles" and home.name == research.bot_for():
        return "research"
    return "bot" if setting("HERMES_MESH_AGENT_ID") else "main"


def _evaluate_research(text: str, mode: str, session_id: str, turn_id: str) -> Optional[str]:
    if mode == "off":
        return None
    with _LOCK:
        _REQUESTS[(session_id, turn_id)] = text
        while len(_REQUESTS) > 256:
            _REQUESTS.pop(next(iter(_REQUESTS)))
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("research-skip", {"why": why, "s": session_id, "t": turn_id})
        return None

    def work() -> Optional[float]:
        p, cost = research.needs_source(text, timeout=RESEARCH_WAIT_SECONDS)
        limits.charge(cost)
        if p is not None:
            audit.write("research", {"ev": "request", "p": round(p, 3), "s": session_id, "t": turn_id})
        return p

    p = _run(work, mode, RESEARCH_WAIT_SECONDS + 0.5)
    return research.guidance(_role()) if p is not None and p >= research.REQUEST_CUT and _remind(session_id) else None


# The same reminder every turn reads as noise; say it once, again only after a quiet stretch.
REMINDER_QUIET_TURNS = 3
_REMINDED: Dict[str, int] = {}   # session -> turns since the last reminder


def _remind(session: str) -> bool:
    with _LOCK:
        since = _REMINDED.get(session)
        if since is not None and since < REMINDER_QUIET_TURNS:
            return False
        _REMINDED[session] = 0
        while len(_REMINDED) > 256:
            _REMINDED.pop(next(iter(_REMINDED)))
        return True


def transform_llm_output(response_text: str = "", session_id: str = "", turn_id: str = "", **_: Any
                         ) -> Optional[str]:
    """Flag a final answer that states specific facts when nothing was looked up in the turn, unless
    those facts belong to a question the conversation already looked up."""
    mode = _mode("research")
    if mode == "off" or not isinstance(response_text, str) or len(response_text.strip()) < 40:
        return None
    with _LOCK:
        request = _REQUESTS.pop((session_id, turn_id), "")
    if _looked_up(session_id, turn_id):
        audit.write("research", {"ev": "answer", "sourced": True, "s": session_id, "t": turn_id})
        return None
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("research-skip", {"why": why, "s": session_id, "t": turn_id})
        return None

    with _LOCK:
        earlier = list(_RESEARCHED.get(session_id, ()))

    def work() -> bool:
        p, cost = research.states_facts(request, response_text, timeout=RESEARCH_WAIT_SECONDS)
        limits.charge(cost)
        if p is None:
            return False
        event = {"ev": "answer", "sourced": False, "p": round(p, 3), "s": session_id, "t": turn_id}
        if p >= research.ANSWER_CUT and earlier:
            q, cost = research.covered_earlier(earlier, response_text, timeout=RESEARCH_WAIT_SECONDS)
            limits.charge(cost)
            if q is not None:
                event["earlier"] = round(q, 3)
                if q >= research.EARLIER_CUT:
                    event["sourced"] = "earlier"
        audit.write("research", event)
        return event["sourced"] is False and p >= research.ANSWER_CUT

    flag = _run(work, mode, 2 * RESEARCH_WAIT_SECONDS + 0.5)
    return response_text + research.FLAG if flag else None


# Hermes and agent-mesh deliver their notices as user messages; nobody asked anything.
_RUNTIME_NOTICE = ("[IMPORTANT", "[agent-mesh]", "[ASYNC DELEGATION", "[System:", "[STILL IN PROGRESS")


def pre_llm_call(user_message: Any = None, session_id: str = "", turn_id: str = "",
                 conversation_history: Any = None, **_: Any) -> Optional[Dict[str, str]]:
    text = _text(user_message).strip()
    if not text or text.startswith(_RUNTIME_NOTICE):
        return None
    with _LOCK:
        if session_id in _REMINDED:
            _REMINDED[session_id] += 1
    return {"context": advice} if (advice := _evaluate_research(text, _mode("research"), session_id, turn_id)) else None


# -- slash commands --------------------------------------------------------------------------

_SOURCES = {"state": "command", "config": "profile config", "default": "default", "kill_switch": "KILL SWITCH ON"}


def cmd_status(_: str = "") -> str:
    """Show effective switch modes and rate/spend brakes."""
    modes = switches.describe(*FEATURES)
    st = limits.status()
    lines = ["Aegis status:"]
    for f in FEATURES:
        m = modes.get(f, {})
        lines.append(f"  {f:8}: {m.get('mode', 'off')} ({_SOURCES.get(m.get('source'), m.get('source'))})")
    lines.append(f"Limits: {st.get('this_minute', 0)}/{st.get('rpm', 1000)} rpm | "
                 f"${st.get('spent_today_usd', 0.0):.4f}/${st.get('daily_usd', 1.0):.2f} today")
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


def tool_execution(**kw: Any) -> Any:
    """Middleware: a foreground `sleep N; check` waits here, not in a model turn. Anything else, and
    any failure before the first check, goes down the normal chain untouched."""
    next_call, args = kw["next_call"], kw.get("args")
    taken = waiting.plan(args, session=kw.get("session_id") or "") \
        if kw.get("tool_name") == "terminal" and _mode("waiting") == "on" else None
    if taken is None:
        return next_call(args)

    def again(step: Dict[str, Any]) -> Any:
        from tools.registry import registry
        return registry.dispatch("terminal", step, task_id=kw.get("task_id") or "", session_id=kw.get("session_id") or "")

    return waiting.run(taken[0], taken[1], args, next_call, again, kw.get("session_id") or "", kw.get("turn_id") or "")


def register(ctx: Any) -> None:
    global _WORKSPACE
    try:
        import tools.file_tools  # noqa: F401  inside Hermes: files live wherever its terminal runs
        _WORKSPACE = workspace.for_task
    except ImportError:
        _WORKSPACE = None
    if hasattr(ctx, "get_config"):
        switches.configure(lambda: ctx.get_config("modes"))
    if hasattr(ctx, "register_middleware"):    # Hermes before the middleware contract keeps the polling gate
        ctx.register_middleware("tool_execution", tool_execution)
        _MIDDLEWARE.set()
    else:
        _MIDDLEWARE.clear()
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("subagent_start", subagent_start)
    ctx.register_hook("transform_llm_output", transform_llm_output)
    if hasattr(ctx, "register_command"):
        ctx.register_command("aegis-status", cmd_status, description="Show Aegis switches and brakes status.")
        ctx.register_command("aegis-shadow-on", cmd_shadow_on, description="Enable shadow mode for gates and research.")
        ctx.register_command("aegis-shadow-off", cmd_shadow_off, description="Turn off all Aegis features.")
        ctx.register_command("aegis-reset", cmd_reset, description="Drop command-set modes; use the profile config.")
