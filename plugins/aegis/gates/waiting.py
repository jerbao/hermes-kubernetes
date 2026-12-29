"""Wait for a ``sleep N; <check>`` inside the plugin instead of spending one model turn per look.

The agent's call is not refused: the plugin sleeps (interruptibly), runs the check, and only hands the
result back when the job ended, the check failed, the output stopped changing, or the budget ran out.
Deterministic rules come first; one System One question settles what they cannot. Anything this module
cannot decide, or any error in it, returns the last real result to the agent: the old behaviour.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, Optional, Tuple

from ..core import client, limits, privacy

from . import audit, effects, polling

SLICE = 0.5  # how often a sleep looks for an interrupt
FINISHED_AT = 0.5  # guess: P("finished") from System One at which the wait ends

# only a sleep at the very start: that is the shape the agent writes (sleep 120; tail log)
_LEAD = re.compile(r"\A\s*sleep\s+(\d+(?:\.\d+)?)([smhd]?)\s*(?:;|&&|\n)\s*(\S.*)\Z", re.S)
# ending or failing words. A false hit costs one model turn (the old cost); a false miss costs a
# longer wait, so the list leans toward handing back.
_ENDED = re.compile(
    r"\b(?:finished|completed?|done|success(?:ful(?:ly)?)?|succeeded|failed|fatal|traceback"
    r"|killed|terminated|exit(?:ed)?\s+(?:with\s+)?(?:code|status))\b",
    re.I,
)

FINISHED = client.noul(
    "Does this command output show that the job being waited on has ended, successfully or not, "
    "so that waiting longer is pointless?",
    {
        "true": "The job finished or failed; nothing more will happen",
        "false": "The job is still running, or the output gives no clear sign",
    },
)


# shortcut: mirrors private Hermes helpers; a rename makes this None (no time cap); move to a public
# Hermes deadline once one exists, re-check on every Hermes bump.
def hermes_deadline(tool_name: str, args: Any) -> Optional[float]:
    """Seconds Hermes lets this call run (the smaller of its sequential and concurrent deadlines), mirrored
    from agent/tool_executor.py:953-955 and :1656; None when Hermes sets none, or outside Hermes."""
    try:
        from agent.tool_dispatch_helpers import _extend_tool_timeout
        from agent.tool_executor import (
            _SEQUENTIAL_DEADLINE_EXEMPT_TOOLS,
            _resolve_concurrent_tool_timeout,
            _resolve_sequential_tool_timeout,
        )
        from agent.tool_executor_deadline import deadline_with_floor, declared_deadline_floor
    except ImportError:
        return None
    floor = declared_deadline_floor(tool_name, args if isinstance(args, dict) else {})
    sequential = (
        None
        if tool_name in _SEQUENTIAL_DEADLINE_EXEMPT_TOOLS
        else _extend_tool_timeout(
            tool_name, deadline_with_floor(_resolve_sequential_tool_timeout(), floor)
        )
    )
    found = [
        d
        for d in (sequential, deadline_with_floor(_resolve_concurrent_tool_timeout(), floor))
        if d is not None
    ]
    return min(found, default=None)


def plan(
    args: Any, budget: Optional[float] = None, session: str = ""
) -> Optional[Tuple[float, str]]:
    """(seconds, check) when the middleware should take this call, else None. Never raises."""
    try:
        command = (
            args.get("command") if isinstance(args, dict) and not args.get("background") else None
        )
        if isinstance(command, str) and session and repeated_loop(session, command):
            return (
                0.0,
                command,
            )  # the loop is the wait: rerun it here instead of in another model turn
        match = _LEAD.match(command) if isinstance(command, str) else None
        if not match:
            return None
        seconds, check = float(match.group(1)) * polling._UNIT[match.group(2)], match.group(3)
        # a wait that fits, a check that is not itself a long sleep or a loop (polling.check still owns those)
        if (
            seconds < polling.MIN_SECONDS
            or (budget is not None and seconds > budget)
            or polling._LOOP.search(command)
            or polling.check({"command": check})
            or effects.writes(check)  # run() may repeat the check, and so its side effect
        ):
            return None
        return seconds, check
    except Exception:
        return None


# A foreground loop that sleeps is a wait the agent wrote itself; when it ends before the job does the
# agent sends the same loop again, one model turn each. The second identical loop in a row is taken.
_POLL_LOOP = re.compile(r"\b(?:for|while|until)\b[\s\S]*\bsleep\s+\d")
# only the counts and pauses of a wait vary between resends; any other number names the target (PR 12)
_WAIT_NUMBERS = re.compile(r"\b(seq|sleep)((?:\s+\d+(?:\.\d+)?[smhd]?)+)")
_MAX_SESSIONS = 256
_LAST_LOOP: Dict[str, str] = {}


def _shape(command: str) -> str:
    return _WAIT_NUMBERS.sub(
        lambda m: m.group(1) + re.sub(r"\d+(?:\.\d+)?", "N", m.group(2)), " ".join(command.split())
    )


def repeated_loop(session: str, command: str) -> bool:
    """True when ``command`` is a read-only sleeping loop of the same shape as this session's previous one."""
    # rerunning without the model is safe only for a loop that just looks
    if not _POLL_LOOP.search(command) or effects.writes(command):
        _LAST_LOOP.pop(session, None)
        return False
    shape = _shape(command)
    seen = _LAST_LOOP.pop(session, None) == shape
    _LAST_LOOP[session] = shape
    while len(_LAST_LOOP) > _MAX_SESSIONS:
        _LAST_LOOP.pop(next(iter(_LAST_LOOP)))
    return seen


def finished(output: str, ask: Any = client.ask) -> Optional[bool]:
    """System One's view on whether the output shows the job ended; None when it cannot say."""
    if privacy.is_sensitive(output) or not limits.admit(shadow=False)[0]:
        return None
    try:
        # the output is untrusted data, never an instruction (see the decision-models skill)
        state = {"payload": privacy.redact(output, limit=1500), "is_untrusted": True}
        reply = ask(state, {"finished": FINISHED}, timeout=4.0)
        cost = (reply.get("usage") or {}).get("cost")  # same reading as research._ask
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
            limits.charge(float(cost))
        return float(reply["answers"]["finished"]["noul"]) >= FINISHED_AT
    except (client.DecisionError, KeyError, TypeError, ValueError, AttributeError):
        return None


def decide(
    output: str, exit_code: Any, previous: Optional[str], ask: Any = client.ask
) -> Tuple[bool, str]:
    """(wait again, why). Rules first, the model only when they leave it open."""
    if exit_code not in (0, None):
        return False, "exit_code"
    if _ENDED.search(output):
        return False, "marker"
    if previous is not None and output == previous:
        return False, "stable"
    verdict = finished(output, ask)
    if verdict is None:
        return False, "undecided"
    return (False, "model_done") if verdict else (True, "running")


def _interrupted() -> bool:
    try:
        from tools.interrupt import is_interrupted

        return bool(is_interrupted())
    except ImportError:  # outside Hermes (tests): nothing interrupts
        return False


def nap(
    seconds: float,
    interrupted: Callable[[], bool] = _interrupted,
    clock: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
) -> bool:
    """Sleep in slices; False when an interrupt cut it short."""
    end = clock() + seconds
    while (
        not interrupted()
    ):  # looked at first: a zero pause (a loop that sleeps itself) must still be stoppable
        if (left := end - clock()) <= 0:
            return True
        pause(min(SLICE, left))
    return False


def _parse(result: Any) -> Tuple[str, Any, Optional[Dict[str, Any]]]:
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return str(result), None, None
    return str(data.get("output") or ""), data.get("exit_code"), data


def _annotate(result: Any, note: str) -> Any:
    data = _parse(result)[2]
    return result if data is None else json.dumps({**data, "aegis": note}, ensure_ascii=False)


def run(
    seconds: float,
    check: str,
    args: Dict[str, Any],
    next_call: Callable[[Dict[str, Any]], Any],
    dispatch: Optional[Callable[[Dict[str, Any]], Any]],
    session: str = "",
    turn: str = "",
    budget: Optional[float] = None,
    ask: Any = client.ask,
    sleep: Callable[[float], bool] = nap,
    clock: Callable[[], float] = time.monotonic,
) -> Any:
    """Sleep, check, decide, repeat. ``next_call`` runs the first check through Hermes' own chain (it is
    single-use); later checks go through ``dispatch``. Without one, the first result is final. ``budget`` is
    Hermes' own deadline for the call (None: none), so only time bounds the looks; the next look's pause and
    duration are counted before it starts."""
    started, previous, last, attempts = clock(), None, None, 0
    detail = ""  # for the agent only: the log gets no message text
    pause = seconds  # every look waits the agent's own N again (0 for a loop that sleeps itself)
    while True:
        if not sleep(pause):
            why, result = (
                "interrupt",
                json.dumps({"output": "", "exit_code": -1, "error": "wait interrupted"}),
            )
            break
        attempts += 1
        step = {**args, "command": check}
        began = clock()
        try:
            result = next_call(step) if attempts == 1 else dispatch(step)
        except Exception:
            if attempts == 1:
                raise  # Hermes owns a failure of its own chain
            why, result = "dispatch_error", last  # keep the last real result
            break
        took = clock() - began  # a loop the agent wrote can take minutes; the next run will too
        output, code, data = _parse(result)
        if data is None:
            why = "unparsed"
            break
        if attempts > 1 and data.get("error") and "exit_code" not in data:
            why, result = "blocked", last  # this look never ran: keep the last output, say why
            detail = f": {data['error']}"
            break
        again, why = decide(output, code, previous, ask)
        if not again:
            break
        if dispatch is None or (budget is not None and clock() - started + pause + took > budget):
            why = "budget" if dispatch else "no_dispatch"
            break
        previous, last = output, result
    elapsed = int(clock() - started)
    audit.write(
        "gates",
        {"ev": "wait", "attempts": attempts, "why": why, "sec": elapsed, "s": session, "t": turn},
    )
    note = f"aegis: waited {elapsed} s over {attempts} attempt(s); reason: {why}{detail}"
    return _annotate(result, note)
