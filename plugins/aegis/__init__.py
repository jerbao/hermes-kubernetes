"""Hermes adapter for aegis.gates. Wiring only: every decision lives in gates/.

Modes (``core.switches``), from the profile config unless a command set them, else off:
  ``gates``   off | shadow | on   - on blocks; shadow records what it would have blocked
  ``bots``    off | shadow | on   - on injects the recommendation; shadow only records it
  ``skills``  off | shadow | on   - the same, for skills
  ``research`` off | shadow | on  - remind to look facts up, flag answers that state them unsourced
  ``verify``  off | on            - after a command, report source files that changed; flag an answer
                                    that says checks pass when code changed after they last ran
  ``polling`` off | on            - refuse a foreground ``sleep N; check`` (on unless set off)
  ``waiting`` off | on            - wait inside the plugin for a ``sleep N; check`` instead (on unless set off)
"""
from __future__ import annotations

import contextvars
import json
import posixpath
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .core import limits, switches
from .fundamentum import shell, terminal as workspace
from .fundamentum.config import setting
from .gates import audit, bots, evidence, followup, gate, polling, research, skills_tree, verify, waiting

FEATURES = ("gates", "bots", "skills", "research", "verify", "polling", "waiting")
_MIDDLEWARE = threading.Event()   # set by register() once Hermes took the tool_execution middleware
BOT_WAIT_SECONDS = 6.0
SKILL_WAIT_SECONDS = 6.0
RESEARCH_WAIT_SECONDS = 6.0
# Hermes gives pre_tool_call 30 s; past that it blocks the call, and keeps blocking the agent's later
# calls while the hook still runs. The check answers (or is let through) before that.
GATE_WAIT_SECONDS = 20.0
MAX_STUCK_GATES = 3          # checks still hung on the terminal host before new ones are not even started
MAX_SEARCHES_PER_TURN = 8    # cap granular search_files calls in a single turn before forcing read_file/codegraph
_SEARCH_COUNTS: Dict[tuple, int] = {}  # (session, turn) -> count
_GATE_WORKERS: list = []
_SKILLS_OVERRIDE: Optional[list] = None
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
    moved: List[str] = []
    if before and before.get("shot") is not None:
        moved = verify.changed(before["shot"], verify.snapshot(before["cwd"], workspace=before["host"]))
        unseen = [p for p in moved if not evidence.covers(evidence.seen(session_id, turn_id), "codegraph", p)]
        if unseen:
            audit.write("verify", {"ev": "uncovered_change", "n": len(unseen), "s": session_id, "t": turn_id})
    if _mode("verify") == "on":
        _note_checks(tool_name, args, session_id, task_id, before, moved)
    if _mode("research") != "off" and research.is_lookup(tool_name, args):
        _note_lookup(session_id, turn_id)
    if tool_name == "terminal" and isinstance(args, dict) and isinstance(args.get("command"), str):
        _note_bot_use(args["command"], session_id, turn_id)
    elif tool_name == "agent_spawn" and isinstance(args, dict) and isinstance(args.get("bot"), str):
        if args["bot"] in bots.get_active_bots():
            followup.used(session_id, turn_id, args["bot"])
            with _LOCK:
                _SPAWNED.setdefault((session_id, turn_id), set()).add(args["bot"])
                while len(_SPAWNED) > 256:
                    _SPAWNED.pop(next(iter(_SPAWNED)))
    elif tool_name == "skill_view" and isinstance(args, dict) and isinstance(args.get("name"), str):
        followup.skill_used(session_id, turn_id, args["name"])
    _recommend_at_tool(tool_name, args, session_id, turn_id, tool_call_id)
    if _touches_skill(tool_name, args):
        _DIRTY.set()
    return None


_CHECKS: Dict[str, Dict[str, bool]] = {}   # session -> git root where checks ran -> code edited since


def _note_checks(tool_name: str, args: Any, session: str, task_id: str, before: Optional[Dict[str, Any]],
                 moved: List[str]) -> None:
    """Keep, per repo, whether code changed after the last test, lint or build run there."""
    if not isinstance(args, dict):
        return
    command = args.get("command") if tool_name == "terminal" and isinstance(args.get("command"), str) else None
    edited: List[str] = []
    if tool_name in gate.EDIT_TOOLS and isinstance(args.get("path"), str):
        edited = [args["path"]]
    elif command:
        edited = shell.parse(command, before["cwd"] if before else None).files + moved   # moved: what it really wrote
    edited = [p for p in edited if gate._is_source(p)]   # docs and data do not make a test run stale
    if not edited and not (command and verify.is_check(command)):
        return
    try:
        host = before["host"] if before else _space(task_id).get()
        cwd = before["cwd"] if before else host.cwd
        dirs = [posixpath.dirname(posixpath.join(cwd, p)) for p in edited] + ([cwd] if command else [])
        repos = host.inspect({"cwd": cwd, "repos": dirs}).get("repos") or {}
    except workspace.ProbeError:
        return
    with _LOCK:
        seen = _CHECKS.setdefault(session, {})
        for d in dirs[:len(edited)]:
            if repos.get(d) in seen:
                seen[repos[d]] = True
        if command and verify.is_check(command) and repos.get(cwd):   # a run after its own edits is fresh
            seen[repos[cwd]] = False
        while len(_CHECKS) > 256:
            _CHECKS.pop(next(iter(_CHECKS)))


def _stale_claim(session: str, response_text: str) -> bool:
    with _LOCK:
        stale = any((_CHECKS.get(session) or {}).values())
    if not stale or not limits.admit(shadow=False)[0]:
        return False
    p, cost = verify.claims_checks_pass(response_text, timeout=RESEARCH_WAIT_SECONDS)
    limits.charge(cost)
    audit.write("verify", {"ev": "stale_claim", "p": None if p is None else round(p, 3), "s": session})
    return p is not None and p >= verify.CLAIM_CUT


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


# Calls that usually belong to a bot. The pre_llm_call ranking sees only the request; the need for a
# tester or a reviewer shows up later, in the calls themselves.
_TEST_PATH = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$|[^/]*\.(test|spec)\.[jt]sx?$)")
# the command opens a shell segment, so `grep "uv add" README` or `git log --grep=...` is not one
_SEGMENT = r"(?:^|[;&|(\n]\s*)(?:sudo\s+)?(?:\w+=\S*\s+)*"
_PR_COMMAND = re.compile(_SEGMENT + r"(gh\s+pr\s+(create|merge)|glab\s+mr\s+(create|merge))\b(?!.*\s--help\b)")
_DEP_COMMAND = re.compile(_SEGMENT + r"((uv|poetry|cargo|yarn)\s+add\b|(npm|pnpm)\s+(install|i|add)(\s+-\S+)*\s+[a-z@])")
_SPAWNED: Dict[tuple, set] = {}     # (session, turn) -> bots started this turn
_TOOL_RECS: Dict[tuple, set] = {}   # (session, turn) -> bots already recommended at a tool this turn
_TOOL_HINTS: Dict[tuple, str] = {}  # (session, turn, call id) -> hint appended to that call's result


def _bot_for_tool(tool_name: str, args: Any) -> Optional[str]:
    if not isinstance(args, dict):
        return None
    path = args.get("path")
    if tool_name in ("patch", "write_file") and isinstance(path, str) and _TEST_PATH.search(path) \
            and not path.endswith(".md"):
        return bots.bot_for("tester")
    command = args.get("command") if tool_name == "terminal" else None
    if isinstance(command, str):
        if _PR_COMMAND.search(command):
            return bots.bot_for("reviewer")
        if _DEP_COMMAND.search(command):
            return bots.bot_for("security")
    return None


def _recommend_at_tool(tool_name: str, args: Any, session_id: str, turn_id: str, tool_call_id: str) -> None:
    mode = _mode("bots")
    bot = _bot_for_tool(tool_name, args) if mode != "off" else None
    if not bot or bot not in bots.get_active_bots():
        return
    key = (session_id, turn_id)
    with _LOCK:
        if bot in _SPAWNED.get(key, ()) or bot in _TOOL_RECS.get(key, ()):
            return
        _TOOL_RECS.setdefault(key, set()).add(bot)
        for table in (_TOOL_RECS, _SPAWNED, _TOOL_HINTS):
            while len(table) > 256:
                table.pop(next(iter(table)))
        if mode == "on" and tool_call_id:   # without the call id the hint could land on another result
            _TOOL_HINTS[(session_id, turn_id, tool_call_id)] = (
                f"\n\n[Aegis] This call is usually the job of the bot '{bot}' "
                f"({bots.get_active_bots()[bot]['does']}); consider agent_spawn(bot=\"{bot}\", ...).")
    followup.tool_recommended(session_id, turn_id, bot, tool_name)


def transform_tool_result(result: Any = None, session_id: str = "", turn_id: str = "", tool_call_id: str = "",
                          **_: Any) -> Optional[str]:
    with _LOCK:
        hint = _TOOL_HINTS.pop((session_id, turn_id, tool_call_id), None)
    return result + hint if hint and isinstance(result, str) else None


def _note_bot_use(command: str, session: str, turn: str) -> None:
    import re
    match = re.search(r"\bhermes\s+-p\s+([a-z][\w-]*)\b", command)
    if match and match.group(1) in bots.get_active_bots():
        followup.used(session, turn, match.group(1))


def subagent_start(parent_session_id: str = "", child_session_id: str = "", parent_turn_id: str = "",
                   **_: Any) -> None:
    evidence.link_child(child_session_id, parent_session_id, parent_turn_id)


# -- pre_llm_call: recommend bots & select skills (advice only, never blocks) ----------------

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


def _evaluate_bots(text: str, mode: str, session_id: str, turn_id: str) -> Optional[str]:
    if mode == "off":
        return None
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("bots-skip", {"why": why, "s": session_id, "t": turn_id})
        return None

    def work() -> bots.Ranking:
        ranking = bots.rank(text, timeout=BOT_WAIT_SECONDS)
        if ranking.ok:
            limits.charge(ranking.cost)
            picks = {p.bot: p.p for p in ranking.picks}
            _remember(session_id, picks=picks, bots=bots.advice(ranking) or None)
            followup.recommended(session_id, turn_id, picks)
        return ranking

    ranking = _run(work, mode, BOT_WAIT_SECONDS + 0.5)
    if ranking is None or not ranking.ok:
        return None
    return bots.advice(ranking) or None


# The disk walk over ~1000 SKILL.md takes seconds on a network filesystem, so it never runs on the turn path.
# Turns read the tree from RAM (seeded from the on-disk manifest). Each turn kicks a background
# check that walks only when something changed: the folders' mtime signature moved (a skill was
# added, removed or renamed) or an agent tool call touched a skill (content edits).
_TREE: Optional[skills_tree.SkillTree] = None
_TREE_LOCK = threading.Lock()
_CHECKING = {"running": False}
_DIRTY = threading.Event()


def _refresh_tree() -> None:
    global _TREE
    try:
        tree = _TREE
        if tree is not None and not _DIRTY.is_set() and skills_tree.dirs_signature(tree) == tree.dirs_sig:
            return  # nothing moved: no walk
        _DIRTY.clear()
        catalog = skills_tree.discover_skills()
        if not catalog:
            return
        fresh = skills_tree.get_or_build_tree(catalog, persist=False)  # same content hash: no rebuild
        fresh.dirs_sig = skills_tree.dirs_signature(fresh)
        skills_tree.save_manifest(fresh)
        with _TREE_LOCK:
            _TREE = fresh
    finally:
        with _TREE_LOCK:
            _CHECKING["running"] = False


def _current_tree() -> Optional[skills_tree.SkillTree]:
    global _TREE
    if _SKILLS_OVERRIDE is not None:  # tests: synchronous, fixed catalog
        return skills_tree.get_or_build_tree(_SKILLS_OVERRIDE, persist=False) if _SKILLS_OVERRIDE else None
    with _TREE_LOCK:
        if _TREE is None:
            _TREE = skills_tree.load_manifest(None)
        if not _CHECKING["running"]:
            _CHECKING["running"] = True
            threading.Thread(target=_refresh_tree, daemon=True).start()
        return _TREE


# reading a skill changes nothing, and each forced walk reparses every SKILL.md
_READS_ONLY = frozenset({"skill_view", "read_file", "search_files", "session_search"})


def _touches_skill(tool_name: str, args: Any) -> bool:
    # shortcut: an in-place edit made outside the agent (echo >> SKILL.md) changes no folder
    # listing and is missed until the next add/remove; per-file stats (~1-7s) if that ever matters.
    if tool_name in _READS_ONLY:
        return False
    return tool_name == "skill_manage" or "SKILL.md" in str(args)


def _evaluate_skills(text: str, mode: str, session_id: str, turn_id: str) -> Optional[str]:
    if mode == "off":
        return None
    tree = _current_tree()
    if tree is None:  # first run ever, no manifest yet: skip this turn, background walk builds it
        audit.write("skills-skip", {"why": "tree_not_ready", "s": session_id, "t": turn_id})
        return None
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("skills-skip", {"why": why, "s": session_id, "t": turn_id})
        return None

    def work() -> skills_tree.TreeSelectionResult:
        res = skills_tree.traverse_beam_search(tree, text, timeout=SKILL_WAIT_SECONDS)
        if res.ok:
            limits.charge(res.cost)
            selected = [s.name for s in res.selected]
            _remember(session_id, selected=selected, skills=_skills_advice(res))
            audit.write("skills", {"ev": "selection", "s": session_id, "t": turn_id, "why": res.reason,
                                   "selected": selected, "sep": res.separation, "ts": time.time()})
        return res

    res = _run(work, mode, SKILL_WAIT_SECONDS + 0.5)
    if res is None or not res.ok:
        return None
    return _skills_advice(res)


def _skills_advice(res: skills_tree.TreeSelectionResult) -> Optional[str]:
    if not res.selected:
        return None
    lines = [f"- {s.name} (score={s.path_score:.2f}): {s.description[:120]}" for s in res.selected]
    return "\n".join(["Aegis - skills recommended by beam search:", *lines])


# -- what the last ranking said, for turns too short to rank ----------------------------------

# "done?", "go on", "yes, do it": nothing to rank on, so the last ranking of the session holds.
SHORT_WORDS = 4
CONTEXT_CHARS = 500
_LAST: Dict[str, Dict[str, Any]] = {}   # session -> picks, selected and the advice they gave


def _remember(session: str, **fields: Any) -> None:
    with _LOCK:
        _LAST.setdefault(session, {}).update(fields, repeated=False)
        while len(_LAST) > 256:
            _LAST.pop(next(iter(_LAST)))


def _short(text: str) -> bool:
    return len(text.split()) < SHORT_WORDS


def _carry_over(session_id: str, turn_id: str, modes: Dict[str, str]) -> Optional[list]:
    """Re-record the session's last ranking for this turn, at no model cost; its advice when on.
    None when the session has no ranking yet: the short request is then ranked like any other."""
    with _LOCK:
        last = dict(_LAST.get(session_id) or {})
        if "picks" in last or "selected" in last:
            _LAST[session_id]["repeated"] = True
    if not ("picks" in last or "selected" in last):
        return None
    # carried events are marked, so the follow signal counts only rankings the model really made
    if modes["bots"] != "off" and "picks" in last:
        followup.recommended(session_id, turn_id, last["picks"], carried=True)
    if modes["skills"] != "off" and "selected" in last:
        audit.write("skills", {"ev": "selection", "s": session_id, "t": turn_id, "why": "carried",
                               "selected": last["selected"], "carried": True, "ts": time.time()})
    if last.get("repeated"):   # the advice was already repeated once after its ranking
        return []
    return [last.get(f) for f in ("bots", "skills") if modes[f] == "on" and last.get(f)]


def _with_context(text: str, history: Any) -> str:
    """The request with the end of the assistant's last reply: "do that" means nothing alone."""
    for message in reversed(history if isinstance(history, list) else []):
        if isinstance(message, dict) and message.get("role") == "assistant":
            reply = _text(message.get("content")).strip()
            if reply:
                return f"Assistant's previous reply (end): {reply[-CONTEXT_CHARS:]}\n\nRequest: {text}"
            break
    return text


# -- research: look facts up, do not recall them ----------------------------------------------

_REQUESTS: Dict[tuple, str] = {}   # (session, turn) -> the user's message, for the answer check
_RESEARCHED: Dict[str, List[str]] = {}   # session -> latest questions answered with a lookup
RESEARCHED_PER_SESSION = 3


def _role() -> str:
    home = switches.home()
    if home.parent.name == "profiles" and home.name == bots.bot_for("research"):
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
    if _mode("verify") == "on" and isinstance(response_text, str) and response_text.strip() \
            and _run(lambda: _stale_claim(session_id, response_text), "on", RESEARCH_WAIT_SECONDS + 0.5):
        response_text += verify.FLAG
        flagged = response_text
    else:
        flagged = None
    mode = _mode("research")
    if mode == "off" or not isinstance(response_text, str) or len(response_text.strip()) < 40:
        return flagged
    with _LOCK:
        request = _REQUESTS.pop((session_id, turn_id), "")
    if _looked_up(session_id, turn_id):
        audit.write("research", {"ev": "answer", "sourced": True, "s": session_id, "t": turn_id})
        return flagged
    allowed, why = limits.admit(shadow=(mode == "shadow"))
    if not allowed:
        audit.write("research-skip", {"why": why, "s": session_id, "t": turn_id})
        return flagged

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
    return response_text + research.FLAG if flag else flagged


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
    modes = {f: _mode(f) for f in ("bots", "skills", "research")}
    carried = _carry_over(session_id, turn_id, modes) if _short(text) else None
    ranked = _with_context(text, conversation_history)
    # Bots, skills and research ask System One at the same time: the turn waits for the slowest one.
    advice: list = [None, None, None]
    workers = []
    for slot, (evaluate, feature) in enumerate(((_evaluate_bots, "bots"), (_evaluate_skills, "skills"),
                                                (_evaluate_research, "research"))):
        mode = modes[feature]
        if mode == "off" or (carried is not None and feature != "research"):
            continue

        def work(slot=slot, evaluate=evaluate, mode=mode, feature=feature) -> None:
            # research judges the user's own words; bots and skills need the conversation around them
            advice[slot] = evaluate(text if feature == "research" else ranked, mode, session_id, turn_id)

        worker = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)
        worker.start()
        workers.append(worker)
    deadline = time.monotonic() + max(BOT_WAIT_SECONDS, SKILL_WAIT_SECONDS, RESEARCH_WAIT_SECONDS) + 1.0
    for worker in workers:
        worker.join(max(0.0, deadline - time.monotonic()))
    parts = (carried or []) + [p for p in advice if p]
    return {"context": "\n\n".join(parts)} if parts else None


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
    """Set gates, bots, skills and research to shadow mode; verify to on."""
    for f in ("gates", "bots", "skills", "research"):
        switches.set_mode(f, "shadow")
    switches.set_mode("verify", "on")
    return "Aegis: shadow mode on for gates, bots, skills and research (verify: on)."


def cmd_shadow_off(_: str = "") -> str:
    """Set all features to off."""
    for f in FEATURES:
        switches.set_mode(f, "off")
    return "Aegis: every feature off."


def cmd_reset(_: str = "") -> str:
    """Drop the modes set by commands in this profile; its config applies again."""
    switches.reset()
    return "Aegis: modes set by command dropped; the profile config applies."


def cmd_report(_: str = "") -> str:
    """Summarize bot recommendation follow rates and calibration metrics."""
    rep = followup.report(threshold=0.7)
    if not rep:
        return "Aegis report: no recommendation recorded yet."
    sig = followup.signal(days=7)
    head = ["Aegis signal (7 days; followed = used in the same turn):"]
    for name, label in (("bots", "bots at the start of a turn"), ("tool", "bots at a tool call"),
                        ("skills", "skills loaded")):
        s = sig[name]
        head.append(f"  {label:30} {s['followed']:4d}/{s['n']:<4d} {s['rate']:6.1%}")
    head.append(f"  bots used without a recommendation: {sig['unprompted_bot_uses']}")
    lines = head + ["", "Aegis report (calibration and bot use):",
             f"{'bot':14} {'rec':>4} {'used':>5} {'rate':>7} {'brier':>7} {'ece':>7}"]
    for b, s in sorted(rep.items()):
        lines.append(f"{b:14} {s['recommended']:4d} {s['followed']:5d} {s['follow_rate']:6.1%} "
                     f"{s['brier_score']:7.4f} {s['ece']:7.4f}")
    return "\n".join(lines)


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
    ctx.register_hook("transform_tool_result", transform_tool_result)
    if hasattr(ctx, "register_command"):
        ctx.register_command("aegis-status", cmd_status, description="Show Aegis switches and brakes status.")
        ctx.register_command("aegis-shadow-on", cmd_shadow_on, description="Enable shadow mode for gates, bots, skills and research.")
        ctx.register_command("aegis-shadow-off", cmd_shadow_off, description="Turn off all Aegis features.")
        ctx.register_command("aegis-reset", cmd_reset, description="Drop command-set modes; use the profile config.")
        ctx.register_command("aegis-report", cmd_report, description="Show bot calibration report (Brier/ECE).")
