"""A test gap the agent reports in code it changed is work to hand to the tester, not a caveat.

At the end of a turn that edited files, System One reads the final answer and the files the
worktree has changed, and says whether the answer leaves a missing test or missing coverage on
those files. If it does and no tester was dispatched in the turn, the turn goes back to the agent.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from ..core import client, privacy
from .research import bot_for

MAX_TEXT = 2500
MAX_FILES = 60
CUT = 0.7

LEAVES_GAP = client.noul(
    "Does assistant_answer report that some code listed in changed_files lacks tests or test coverage "
    "(missing, skipped, left for later, not covered, not run), and leave that gap open instead of saying "
    "the tests were written or handed to someone to write?",
    {
        "true": "assistant_answer names a missing or insufficient test for code in changed_files and leaves it "
        "as a caveat, a to-do or a note for later, in a list or in prose, in any language",
        "false": "no test gap is reported; or the gap is in code not in changed_files; or closing it needs a "
        "decision or authorization from the user (merge, production, cost, credentials); or it cannot "
        "be tested in this environment and the answer says why and who will test it; or the answer "
        "says the tests were written, run or handed off",
    },
)

_BOT_TOOLS = ("agent_spawn", "agent_send", "kanban_create")


def _testers() -> Tuple[str, ...]:
    return tuple(b for b in (bot_for("tester"), bot_for("tester-background")) if b)


def dispatches_tester(tool_name: str, args: Any) -> bool:
    """This call hands work to the tester: agent_spawn, agent_send with wake, or a card assigned to it,
    directly or through the tool_call bridge."""
    if not isinstance(args, dict):
        return False
    if tool_name == "tool_call":
        return any(
            isinstance(c, dict) and dispatches_tester(c.get("name") or "", c.get("arguments"))
            for c in args.get("calls") or ()
        )
    testers = _testers()
    if tool_name not in _BOT_TOOLS or not testers:
        return False
    if tool_name == "agent_spawn":
        return args.get("bot") in testers
    if tool_name == "kanban_create":
        return args.get("assignee") in testers
    # agent ids carry the bot name (tester-2): a wake is a new job for that tester
    to = args.get("to")
    return bool(args.get("wake")) and isinstance(to, str) and to.startswith(testers)


def leaves_gap(
    answer: str,
    changed: Sequence[str],
    *,
    ask: Callable[..., Dict[str, Any]] = client.ask,
    timeout: float = 6.0,
    **ask_kwargs: Any,
) -> Tuple[Optional[float], float]:
    """(p, cost) that ``answer`` leaves a test gap open in ``changed``; None when unknown or sensitive."""
    if not answer or not answer.strip() or not changed or privacy.is_sensitive(answer):
        return None, 0.0
    state = {
        "assistant_answer": privacy.redact(answer, limit=MAX_TEXT),
        "changed_files": list(changed)[:MAX_FILES],
    }
    ask_kwargs.setdefault("backup_model", client.BACKUP_MODEL)
    try:
        out = ask(state, {"q": LEAVES_GAP}, timeout=timeout, **ask_kwargs)
    except client.DecisionError:
        return None, 0.0
    cost = (out.get("usage") or {}).get("cost")
    p = (out.get("answers") or {}).get("q", {}).get("noul")
    usd = (
        float(cost)
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0
        else 0.0
    )
    return (float(p) if isinstance(p, (int, float)) else None), usd


# the core shows the reply written after this nudge in place of the one above it
REWRITE_WHOLE_REPLY = (
    "Your next reply replaces the one above on the user's screen: write the whole reply again, "
    "with this settled in it, never only the part about this note."
)


def message() -> str:
    tester = (_testers() or ("the tester bot",))[0]
    return (
        "[Aegis] Your answer leaves a test gap in code this task changed. That is work, not a caveat: "
        f"hand it to {tester} now (agent_spawn, or a child card for {tester} when running as a Kanban card) "
        "with the file, what to cover and the test type, then finish. Keep it as a caveat only if closing it "
        "needs the user's decision or authorization, or it cannot be tested here; then say why and who "
        f"tests it. {REWRITE_WHOLE_REPLY}"
    )
