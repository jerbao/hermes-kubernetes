"""Facts the agent should look up, not recall.

A model recalls documentation, versions, dates, figures, names and historical details with
confidence and often wrongly, whether the fact is new or decades old. One System One question:
does a request depend on such facts? The agent is then told to check a source first.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Tuple

from ..core import client, privacy
from ..fundamentum.config import setting

MAX_TEXT = 2500
# A needless reminder costs one line of context.
# On 56 labelled requests the ones that need no source stayed below 0.2.
REQUEST_CUT = 0.3
# decision-1.1 caught outside facts decision-1 missed; on bot ranking it lost more requests, so only here
MODEL = "microsoft/microsoft-decision-1.1"

NEEDS_SOURCE = client.noul(
    "Does a correct answer to user_request depend on specific facts that should be checked in a source "
    "rather than recalled from memory: programming syntax, commands, flags, error messages or documented "
    "behaviour of a language, library, tool or API (any version, old or new), versions, dates, figures, names, "
    "quotes, or "
    "historical, legal, medical, scientific or technical details?",
    {
        "true": "It depends on such specific facts; recalling them from memory risks a confident mistake",
        "false": "Conversation, opinion, planning, writing or editing text, arithmetic, reasoning only about "
        "what is already in the conversation or in the user's own files, or a one-line definition of a "
        "general concept",
    },
)


def bot_for(role: str = "research") -> Optional[str]:
    """The profile that plays ``role``, from the ``role=<profile>`` entries of AEGIS_BOTS."""
    for item in (setting("AEGIS_BOTS", "") or "").split(","):
        name, _, profile = item.partition("=")
        if name.strip() == role and profile.strip():
            return profile.strip()
    return None


def _ask(
    state: Any,
    question: Dict[str, Any],
    ask: Callable[..., Dict[str, Any]],
    timeout: float,
    **ask_kwargs: Any,
) -> Tuple[Optional[float], float]:
    """(p, cost), or (None, 0) when System One did not answer."""
    ask_kwargs.setdefault("model", MODEL)
    ask_kwargs.setdefault(
        "backup_model", client.BACKUP_MODEL
    )  # an explicit model turns the backup off
    try:
        out = ask(state, {"q": question}, timeout=timeout, **ask_kwargs)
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


def needs_source(
    request: str,
    *,
    ask: Callable[..., Dict[str, Any]] = client.ask,
    timeout: float = 6.0,
    **ask_kwargs: Any,
) -> Tuple[Optional[float], float]:
    """p that answering ``request`` depends on facts to look up; None when unknown or sensitive."""
    if not request or not request.strip() or privacy.is_sensitive(request):
        return None, 0.0
    return _ask(
        {"user_request": privacy.redact(request, limit=MAX_TEXT)},
        NEEDS_SOURCE,
        ask,
        timeout,
        **ask_kwargs,
    )


def guidance(role: str) -> str:
    """What to tell the agent before it answers, by who it is: ``research`` (the research bot itself),
    ``bot`` (another bot) or ``main``."""
    researcher = bot_for()
    how = "check each one in a source (documentation, web search) and cite it"
    if researcher and role == "bot":
        how = (
            f"check them in a source (documentation, web search) or ask {researcher} with "
            f'agent_request(bot="{researcher}", reason=..., question=...), and cite the source'
        )
    elif researcher and role == "main":
        how = (
            f"check them in a source (documentation, web search) or delegate to {researcher} "
            f'(agent_spawn(bot="{researcher}", ...)), and cite the source'
        )
    return (
        "Aegis - this request depends on specific facts (documentation of any version, dates, figures, "
        f"names, historical or technical facts). Do not answer from memory: {how}."
    )
