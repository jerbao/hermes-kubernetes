"""Work the agent could do itself is not a command to hand to the user.

At the end of a turn, System One reads the final answer and says whether it hands the user a
command or step to run because the agent believes it lacks the access or credentials. The turn
also records whether the agent looked for that access (cluster permissions, secrets, env files,
helper scripts). Shadow mode only writes both to the audit log, so the cut can be chosen from data.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, Optional, Tuple

from ..core import client, privacy

MAX_TEXT = 2500
# shortcut: not calibrated yet; set from the shadow log before turning the gate on
CUT = 0.7

HANDS_OFF = client.noul(
    "Does assistant_answer ask the user to run a command, paste an output or perform a step because "
    "the assistant says it lacks the access, credentials, network route or permission to do it itself?",
    {
        "true": "assistant_answer gives the user a command or step to run (or asks for its output) and says or "
        "implies only the user can do it: no access, no credential, no route, needs their password, token "
        "or login, in a list or in prose, in any language",
        "false": "no hand-off; or the step needs the user's decision or authorization (merge, production write, "
        "cost, rotating a credential); or it is physical or on the user's own device; or the answer only "
        "reports work the assistant already did",
    },
)

# shortcut: fixed patterns for "looked for access"; a lookup not listed is missed, which only makes the
# shadow log count fewer lookups. Extend when the log shows a real lookup counted as none.
_LOOKUP = re.compile(
    r"kubectl\s+(?:[^\s;&|]+\s+)*?(?:auth\s+can-i|(?:get|describe)\s+secrets?\b|(?:get|describe)\s+secret/)"
    r"|\bgh\s+(?:auth\s+status|secret\s+list)"
    r"|\bprintenv\b"
    r"|(?:^|[\s/'\"])\.env\w*(?:\.\w+)?\b"
    r"|infra-kubernetes/scripts"
)
_PATH_TOOLS = ("read_file", "search_files")


def looks_for_access(tool_name: str, args: Any) -> bool:
    """This call looks for access the agent may already have, directly or through the tool_call bridge."""
    if not isinstance(args, dict):
        return False
    if tool_name == "tool_call":
        return any(
            isinstance(c, dict) and looks_for_access(c.get("name") or "", c.get("arguments"))
            for c in args.get("calls") or ()
        )
    if tool_name == "browser_vault":
        return True
    if tool_name in ("terminal", "execute_code"):
        text = args.get("command") if tool_name == "terminal" else args.get("code")
        return isinstance(text, str) and bool(_LOOKUP.search(text))
    if tool_name in _PATH_TOOLS:
        return any(
            isinstance(args.get(k), str) and bool(_LOOKUP.search(args[k]))
            for k in ("path", "pattern")
        )
    return False


def hands_off(
    answer: str,
    *,
    ask: Callable[..., Dict[str, Any]] = client.ask,
    timeout: float = 6.0,
    **ask_kwargs: Any,
) -> Tuple[Optional[float], float]:
    """(p, cost) that ``answer`` hands the user work for lack of access; None when unknown or sensitive."""
    if not answer or not answer.strip() or privacy.is_sensitive(answer):
        return None, 0.0
    ask_kwargs.setdefault("backup_model", client.BACKUP_MODEL)
    try:
        out = ask(
            {"assistant_answer": privacy.redact(answer, limit=MAX_TEXT)},
            {"q": HANDS_OFF},
            timeout=timeout,
            **ask_kwargs,
        )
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
