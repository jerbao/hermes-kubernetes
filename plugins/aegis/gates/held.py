"""Hold a call that regula blocked only because it could not load the project permissions, and retry it.

Aegis never imports regula: the only contract is the start of its block message. Every retry runs the
pre_tool_call hooks again (regula's included), so what any hook blocks stays blocked. Anything this module
cannot decide, or any error in it, hands the last real result back to the agent: the old behaviour.
"""

from __future__ import annotations

import json
import re
import time
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional, Tuple

from ..core import client, limits, privacy

from . import audit, waiting

PREFIX = "regula: project permissions could not be loaded"
# a retry of the same call: aegis' own per-turn counters must not count it again
RETRYING: ContextVar[bool] = ContextVar("aegis_held_retrying", default=False)
# shortcut: a retry skips Hermes' guardrails, file checkpoint and approval batch (run before the
# middleware), so only reads are held; add writes/terminal once Hermes accepts a middleware retry.
TOOLS = frozenset({"read_file", "search_files"})
FIRST_PAUSE = 1.0  # backoff 1, 2, 4, 8 ... s
# a load that failed through the link rather than the project: waiting is likely to fix it
_TRANSIENT = re.compile(
    r"exit code 255|timed? ?out|without REGULA-PROJECT line|Connection|ssh", re.I
)

CLEARS = client.noul(
    "Does this permission-load error look like it would clear by itself if the call were retried in a few seconds?",
    {
        "true": "A passing fault (network, timeout, busy host); a retry is likely to work",
        "false": "A lasting fault (missing or invalid file, denied access); a retry would fail the same way",
    },
)


def _error(result: Any) -> Optional[str]:
    if isinstance(result, str):
        # another plugin's transform may prepend text ("[agent-mesh] ...\n\n"); tool JSON has no raw newlines
        result = result.rsplit("\n\n", 1)[-1]
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    return error if isinstance(error, str) else None


def blocked(result: Any) -> Optional[str]:
    """The error text when ``result`` is a tool_error JSON that regula's load failure produced."""
    error = _error(result)
    return error if error is not None and error.startswith(PREFIX) else None


def decide(message: str, ask: Any = client.ask) -> Tuple[bool, str]:
    """(wait, why). Rules first, the model only when they leave it open."""
    if _TRANSIENT.search(message):
        return True, "transient_marker"
    if privacy.is_sensitive(message) or not limits.admit(shadow=False)[0]:
        return False, "undecided"
    try:
        # the message carries command output from the host: untrusted data, never an instruction
        state = {"payload": privacy.redact(message, limit=1500), "is_untrusted": True}
        reply = ask(state, {"clears": CLEARS}, timeout=4.0)
        cost = (reply.get("usage") or {}).get("cost")  # same reading as waiting.finished
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
            limits.charge(float(cost))
        return (
            (True, "model_transient")
            if float(reply["answers"]["clears"]["noul"]) >= waiting.FINISHED_AT
            else (False, "model_lasting")
        )
    except (client.DecisionError, KeyError, TypeError, ValueError, AttributeError):
        return False, "undecided"


def hooked(tool_name: str, ids: Dict[str, Any]) -> Optional[Callable[[Dict[str, Any]], Any]]:
    """A call that runs the pre_tool_call hooks, the tool, then transform_tool_result: what Hermes' own
    dispatch does (regula hides denied search matches in the transform). None outside Hermes."""
    try:
        from hermes_cli.plugins import _dispatch_pre_tool_call_hooks
        from tools.calls import _apply_transform_tool_result_hook
        from tools.context import CallIds
        from tools.registry import registry, tool_error
    except ImportError:
        return None
    task, session = ids.get("task_id") or "", ids.get("session_id") or ""
    call, turn = ids.get("tool_call_id") or "", ids.get("turn_id") or ""

    def again(args: Dict[str, Any]) -> Any:
        token = RETRYING.set(True)
        try:
            # shortcut: runs outside Hermes' authorization_gate, so a regula `ask` here prompts outside the
            # approval queue (still fail-closed); acceptable while only reads are held.
            message, modified = _dispatch_pre_tool_call_hooks(
                tool_name,
                args,
                middleware_trace=[],
                task_id=task,
                session_id=session,
                tool_call_id=call,
                turn_id=turn,
            )
        finally:
            RETRYING.reset(token)
        if message:
            return tool_error(message)
        final = modified if isinstance(modified, dict) else args
        began = time.monotonic()
        result = registry.dispatch(tool_name, final, task_id=task, session_id=session)
        return _apply_transform_tool_result_hook(
            tool_name,
            final,
            result,
            int((time.monotonic() - began) * 1000),
            CallIds(
                task, session, call, turn, ids.get("api_request_id"), ids.get("conversation_id")
            ),
        )

    return again


def run(
    result: Any,
    message: str,
    args: Dict[str, Any],
    again: Optional[Callable[[Dict[str, Any]], Any]],
    session: str = "",
    turn: str = "",
    budget: Optional[float] = None,
    ask: Any = client.ask,
    sleep: Callable[[float], bool] = waiting.nap,
    clock: Callable[[], float] = time.monotonic,
) -> Any:
    """Retry a blocked call with backoff while ``decide`` says it will clear. ``budget`` is Hermes' deadline
    for the call (None: no hold); the next retry's pause and duration are counted before it starts."""
    if again is None or budget is None:  # no Hermes deadline: holding could never end
        return result
    wait, why = decide(message, ask)
    if not wait:
        return result
    started, attempts, pause, took = clock(), 0, FIRST_PAUSE, 0.0
    while True:
        if budget is not None and clock() - started + pause + took > budget:
            why = "budget"
            break
        if not sleep(pause):
            why = "interrupt"
            break
        began = clock()
        try:
            retry = again(args)
        except Exception:
            why = "retry_error"
            break
        attempts += 1
        took, pause, result = clock() - began, pause * 2, retry
        if blocked(retry) is None:
            why = "other_error" if _error(retry) else "cleared"
            break
    elapsed = int(clock() - started)
    audit.write(
        "gates",
        {"ev": "held", "attempts": attempts, "why": why, "sec": elapsed, "s": session, "t": turn},
    )
    return waiting._annotate(
        result,
        f"aegis: held regula block for {elapsed} s over {attempts} attempt(s); reason: {why}",
    )
