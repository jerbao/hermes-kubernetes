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

from . import audit, polling

# guess: Hermes abandons a sequential tool call at 420 s by default (agent/tool_executor.py:138); stay under
BUDGET_SECONDS = 300.0
MAX_ATTEMPTS = 6        # guess, like the budget: bounds how long the agent's turn is held
RECHECK_SECONDS = 15.0  # guess: the pause between looks after the first wait; `sleep N` only sets the first one
SLICE = 0.5             # how often a sleep looks for an interrupt
FINISHED_AT = 0.5       # guess: P("finished") from System One at which the wait ends

# only a sleep at the very start: that is the shape the agent writes (sleep 120; tail log)
_LEAD = re.compile(r"\A\s*sleep\s+(\d+(?:\.\d+)?)([smhd]?)\s*(?:;|&&|\n)\s*(\S.*)\Z", re.S)
# ending or failing words. A false hit costs one model turn (the old cost); a false miss costs a
# longer wait, so the list leans toward handing back.
_ENDED = re.compile(r"\b(?:finished|completed?|done|success(?:ful(?:ly)?)?|succeeded|failed|fatal|traceback"
                    r"|killed|terminated|exit(?:ed)?\s+(?:with\s+)?(?:code|status))\b", re.I)

FINISHED = client.noul(
    "Does this command output show that the job being waited on has ended, successfully or not, "
    "so that waiting longer is pointless?",
    {"true": "The job finished or failed; nothing more will happen",
     "false": "The job is still running, or the output gives no clear sign"},
)


def plan(args: Any, budget: float = BUDGET_SECONDS, session: str = "") -> Optional[Tuple[float, str]]:
    """(seconds, check) when the middleware should take this call, else None. Never raises."""
    try:
        command = args.get("command") if isinstance(args, dict) and not args.get("background") else None
        if isinstance(command, str) and session and repeated_loop(session, command):
            return 0.0, command        # the loop is the wait: rerun it here instead of in another model turn
        match = _LEAD.match(command) if isinstance(command, str) else None
        if not match:
            return None
        seconds, check = float(match.group(1)) * polling._UNIT[match.group(2)], match.group(3)
        # a wait that fits, a check that is not itself a long sleep or a loop (polling.check still owns those)
        if not polling.MIN_SECONDS <= seconds <= budget or polling._LOOP.search(command) \
                or polling.check({"command": check}):
            return None
        return seconds, check
    except Exception:
        return None


# A foreground loop that sleeps is a wait the agent wrote itself; when it ends before the job does the
# agent sends the same loop again, one model turn each. The second identical loop in a row is taken.
_POLL_LOOP = re.compile(r"\b(?:for|while|until)\b[\s\S]*\bsleep\s+\d")
# only the counts and pauses of a wait vary between resends; any other number names the target (PR 12)
_WAIT_NUMBERS = re.compile(r"\b(seq|sleep)((?:\s+\d+(?:\.\d+)?[smhd]?)+)")
# rerunning without the model is safe only for a loop that just looks: anything that may write stays the model's
# shortcut: a word list, not a parser; a writing command it misses is rerun at most MAX_ATTEMPTS times
_WRITES = re.compile(
    r"(?<![<>&0-9])>(?!&|\s*/dev/null)|\btee\b|\b(?:rm|mv|cp|dd|truncate|mkdir|touch|install|chmod|chown|pkill)\b"
    r"|\bkill\b(?!\s+-0\b)"
    r"|\bcurl\b[^|;]*?(?:\s-X\s*(?!GET)|\s--request\s|\s(?:-d|--data\S*|-F|--form|-T|--upload-file)\b)"
    r"|\bgh\s+(?:pr|issue|release|repo|run|workflow)\s+(?:create|merge|close|edit|delete|comment|rerun|cancel"
    r"|run|ready|review|reopen|fork|upload)\b|\bgh\s+api\b[^|;]*?(?:-X\s*(?!GET)|--method|\s-f\s|\s-F\s|--field)"
    r"|\bkubectl\s+(?:apply|create|delete|patch|edit|scale|rollout\s+restart|annotate|label|exec|cp|drain|cordon)\b"
    r"|\bgit\s+(?:push|commit|merge|rebase|reset|checkout|switch|tag|stash|apply|am|cherry-pick|revert|clean)\b"
    r"|(?:^|[;&|(`]|\$\(|\b(?:do|then|else)\b)\s*(?:sudo\s+)?(?:apt|apt-get|dnf|yum|pip|npm|pnpm|uv|cargo|docker"
    r"|podman|systemctl|make|ansible\S*|tofu|terraform)\b")
_MAX_SESSIONS = 256
_LAST_LOOP: Dict[str, str] = {}


def _shape(command: str) -> str:
    return _WAIT_NUMBERS.sub(lambda m: m.group(1) + re.sub(r"\d+(?:\.\d+)?", "N", m.group(2)),
                             " ".join(command.split()))


def repeated_loop(session: str, command: str) -> bool:
    """True when ``command`` is a read-only sleeping loop of the same shape as this session's previous one."""
    # a word inside single quotes is a pattern or a jq filter (pgrep -f 'cargo ...'), not a command
    if not _POLL_LOOP.search(command) or _WRITES.search(re.sub(r"'[^']*'", "''", command)):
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
    if not limits.admit(shadow=False)[0]:
        return None
    try:
        # the output is untrusted data, never an instruction (see the decision-models skill)
        state = {"payload": privacy.redact(output, limit=1500), "is_untrusted": True}
        reply = ask(state, {"finished": FINISHED}, timeout=4.0)
        cost = (reply.get("usage") or {}).get("cost")        # same reading as research._ask
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
            limits.charge(float(cost))
        return float(reply["answers"]["finished"]["noul"]) >= FINISHED_AT
    except (client.DecisionError, KeyError, TypeError, ValueError, AttributeError):
        return None


def decide(output: str, exit_code: Any, previous: Optional[str], ask: Any = client.ask) -> Tuple[bool, str]:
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
    except ImportError:    # outside Hermes (tests): nothing interrupts
        return False


def nap(seconds: float, interrupted: Callable[[], bool] = _interrupted,
        clock: Callable[[], float] = time.monotonic, pause: Callable[[float], None] = time.sleep) -> bool:
    """Sleep in slices; False when an interrupt cut it short."""
    end = clock() + seconds
    while (left := end - clock()) > 0:
        if interrupted():
            return False
        pause(min(SLICE, left))
    return True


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


def run(seconds: float, check: str, args: Dict[str, Any], next_call: Callable[[Dict[str, Any]], Any],
        dispatch: Optional[Callable[[Dict[str, Any]], Any]], session: str = "", turn: str = "",
        budget: float = BUDGET_SECONDS, ask: Any = client.ask, sleep: Callable[[float], bool] = nap,
        clock: Callable[[], float] = time.monotonic) -> Any:
    """Sleep, check, decide, repeat. ``next_call`` runs the first check through Hermes' own chain (it is
    single-use); later checks go through ``dispatch``. Without one, the first result is final."""
    started, previous, last, attempts = clock(), None, None, 0
    pause = seconds                    # the first wait is the one the agent asked for; the rest are short looks
    while True:
        if not sleep(pause):
            why, result = "interrupt", json.dumps({"output": "", "exit_code": -1, "error": "wait interrupted"})
            break
        attempts += 1
        step = {**args, "command": check}
        began = clock()
        try:
            result = next_call(step) if attempts == 1 else dispatch(step)
        except Exception:
            if attempts == 1:
                raise                  # Hermes owns a failure of its own chain
            why, result = "dispatch_error", last   # keep the last real result
            break
        took = clock() - began         # a loop the agent wrote can take minutes; the next run will too
        output, code, data = _parse(result)
        if data is None:
            why = "unparsed"
            break
        again, why = decide(output, code, previous, ask)
        if not again:
            break
        pause = RECHECK_SECONDS
        if attempts >= MAX_ATTEMPTS or clock() - started + pause + took > budget or dispatch is None:
            why = "budget" if dispatch else "no_dispatch"
            break
        previous, last = output, result
    elapsed = int(clock() - started)
    audit.write("gates", {"ev": "wait", "attempts": attempts, "why": why, "sec": elapsed, "s": session, "t": turn})
    return _annotate(result, f"aegis: waited {elapsed} s over {attempts} attempt(s); reason: {why}")
