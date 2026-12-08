"""Facts the agent should look up, not recall.

A model recalls documentation, versions, dates, figures, names and historical details with
confidence and often wrongly, whether the fact is new or decades old. Two System One questions:
does a request depend on such facts (the agent is then told to check a source first), and does a
final answer state them when nothing was looked up in the turn (the answer is then flagged).
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from ..core import client, privacy
from ..fundamentum.config import setting

MAX_TEXT = 2500
# A needless reminder costs one line of context; a needless flag misleads whoever reads the answer.
# On 56 labelled requests the ones that need no source stayed below 0.2.
REQUEST_CUT = 0.3
# On 64 real answers labelled with the outside-fact definition: 7 false flags and 2 missed facts at 0.7 with
# decision-1.1, against 11 and 4 for decision-1 at 0.5. The cut was picked on that same set.
ANSWER_CUT = 0.7
EARLIER_CUT = 0.5
# decision-1.1 caught outside facts decision-1 missed; on bot ranking it lost more requests, so only here
MODEL = "microsoft/microsoft-decision-1.1"

NEEDS_SOURCE = client.noul(
    "Does a correct answer to user_request depend on specific facts that should be checked in a source "
    "rather than recalled from memory: programming syntax, commands, flags, error messages or documented "
    "behaviour of a language, library, tool or API (any version, old or new), versions, dates, figures, names, "
    "quotes, or "
    "historical, legal, medical, scientific or technical details?",
    {"true": "It depends on such specific facts; recalling them from memory risks a confident mistake",
     "false": "Conversation, opinion, planning, writing or editing text, arithmetic, reasoning only about "
              "what is already in the conversation or in the user's own files, or a one-line definition of a "
              "general concept"},
)
# Facts about the outside world only: what the user's own systems showed in the conversation, and commands
# built from it, are not recalled from memory, and flagging them made the warning noise.
STATES_FACTS = client.noul(
    "Does assistant_answer state, as true, a fact about the outside world that could be wrong if recalled "
    "from memory: a version, a release or other date, a public number or name, a quote, how a tool, library, "
    "API or service behaves by default or as documented, what a tool's syntax, flag or error means, or a "
    "historical, legal, medical or scientific detail?",
    {"true": "assistant_answer asserts at least one such outside fact, even inside an explanation of the "
             "user's own systems",
     "false": "assistant_answer only reports or interprets what the user's own systems, files, logs, commands "
              "and outputs showed; uses names, paths, values and numbers taken from them; tells the user which "
              "commands to run; or plans, asks, greets, gives an opinion or reports work done"},
)

COVERED_EARLIER = client.noul(
    "Are the specific facts assistant_answer states about the same subject as earlier_questions, so they "
    "could come from what was looked up to answer those questions earlier in this conversation?",
    {"true": "assistant_answer's facts concern the subject of earlier_questions",
     "false": "assistant_answer states facts about a different subject that nothing earlier looked up"},
)

# tools that consult a source: web, browser, documentation servers, the research bot
_LOOKUP_TOOLS = re.compile(r"web_search|web_extract|web_fetch|fetch_url|browser|context7|query[-_]?docs|"
                           r"library[-_]?docs|resolve[-_]library|arxiv|wikipedia|aws[-_]knowledge|"
                           r"search_documentation|read_documentation", re.IGNORECASE)
# terminal commands that read documentation or a registry
_LOOKUP_COMMANDS = re.compile(r"(?:^|[\s;&|(])(?:curl|wget|man|pydoc3?|perldoc|ri|tldr)\s|--help\b|"
                              r"\bpython3? -m pydoc\b|\b(?:pip3?|uv pip) (?:show|index)\b|"
                              r"\bnpm (?:view|info|show)\b|\bgo doc\b|\bcargo (?:search|info)\b|"
                              r"\bgh (?:api|release)\b|\bapt(?:-cache)? (?:show|policy)\b")
# terminal commands that read the user's own systems: an answer that reports what they showed is sourced.
# shortcut: a verb list at the start of a shell segment, not a parser; a segment that redirects into a file
# or pipes into tee is not a read, and SQL/redis clients count even when they write (a missed flag is the
# cost). Upgrade if answers built on other reads keep getting flagged.
_READ_COMMANDS = re.compile(
    r"(?:^|[;&|(\n]\s*)(?:sudo(?:\s+-u\s+\S+)?\s+)?(?:\w+=\S*\s+)*(?:"
    r"cat|head|tail|grep|egrep|rg|wc|jq|yq|stat|df|du|ps|journalctl|psql|sqlite3|mysql|redis-cli"
    r"|kubectl(?:\s+-n\s+\S+)?\s+(?:get|describe|logs|top|events|auth\s+can-i)"
    r"|git(?:\s+-C\s+\S+)?\s+(?:log|show|diff|status|blame|rev-parse|ls-files|grep)"
    r"|docker\s+(?:ps|logs|inspect|images|stats)|systemctl\s+(?:status|is-active|show|list-units)"
    r"|gh\s+(?:pr|run|issue)\s+(?:view|list|checks|diff)|python3\s+hermes\.py\s+runtime\s+exec"
    r")\b(?![^;&\n]*?(?<![<>&])>(?!&|\s*/dev/null))(?![^;&\n]*\|\s*tee\b)")
# ssh host "psql ...": the read is the quoted remote command, judged by the same list
_REMOTE = re.compile(r"\bssh\b[^'\"\n]*['\"]([^'\"]+)['\"]")
_BOT_TOOLS = ("agent_spawn", "agent_request", "agent_send", "message_agent")
# tools that read the user's own skills, files and past sessions: an answer drawn from them is sourced
_READ_TOOLS = frozenset({"skill_view", "read_file", "search_files", "session_search"})


def bot_for() -> Optional[str]:
    """The research profile, from the ``research=<profile>`` entry of AEGIS_BOTS."""
    for item in (setting("AEGIS_BOTS", "") or "").split(","):
        role, _, profile = item.partition("=")
        if role.strip() == "research" and profile.strip():
            return profile.strip()
    return None


def is_lookup(tool_name: str, args: Any) -> bool:
    """Whether this tool call consulted a source."""
    if not isinstance(tool_name, str):
        return False
    if tool_name in _READ_TOOLS or _LOOKUP_TOOLS.search(tool_name):
        return True
    if not isinstance(args, dict):
        return False
    if tool_name in _BOT_TOOLS:
        researcher = bot_for()
        return bool(researcher) and researcher in (args.get("bot"), args.get("to"))
    if tool_name == "terminal" and isinstance(args.get("command"), str):
        command = args["command"]
        return bool(_LOOKUP_COMMANDS.search(command) or _READ_COMMANDS.search(command)
                    or any(_READ_COMMANDS.search(remote) for remote in _REMOTE.findall(command)))
    return False


def _ask(state: Any, question: Dict[str, Any], ask: Callable[..., Dict[str, Any]], timeout: float,
         **ask_kwargs: Any) -> Tuple[Optional[float], float]:
    """(p, cost), or (None, 0) when System One did not answer."""
    ask_kwargs.setdefault("model", MODEL)
    ask_kwargs.setdefault("backup_model", client.BACKUP_MODEL)   # an explicit model turns the backup off
    try:
        out = ask(state, {"q": question}, timeout=timeout, **ask_kwargs)
    except client.DecisionError:
        return None, 0.0
    cost = (out.get("usage") or {}).get("cost")
    p = (out.get("answers") or {}).get("q", {}).get("noul")
    usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else 0.0
    return (float(p) if isinstance(p, (int, float)) else None), usd


def needs_source(request: str, *, ask: Callable[..., Dict[str, Any]] = client.ask, timeout: float = 6.0,
                 **ask_kwargs: Any) -> Tuple[Optional[float], float]:
    """p that answering ``request`` depends on facts to look up; None when unknown or sensitive."""
    if not request or not request.strip() or privacy.is_sensitive(request):
        return None, 0.0
    return _ask({"user_request": privacy.redact(request, limit=MAX_TEXT)}, NEEDS_SOURCE, ask, timeout, **ask_kwargs)


def states_facts(request: str, answer: str, *, ask: Callable[..., Dict[str, Any]] = client.ask,
                 timeout: float = 6.0, **ask_kwargs: Any) -> Tuple[Optional[float], float]:
    """p that ``answer`` asserts external facts; None when unknown or sensitive."""
    if not answer or not answer.strip() or privacy.is_sensitive(answer):
        return None, 0.0
    state = {"user_request": privacy.redact(request or "", limit=MAX_TEXT // 2),
             "assistant_answer": privacy.redact(answer, limit=MAX_TEXT)}
    return _ask(state, STATES_FACTS, ask, timeout, **ask_kwargs)


def covered_earlier(earlier: Sequence[str], answer: str, *, ask: Callable[..., Dict[str, Any]] = client.ask,
                    timeout: float = 6.0, **ask_kwargs: Any) -> Tuple[Optional[float], float]:
    """p that ``answer``'s facts belong to questions already researched in the conversation."""
    if not earlier or not answer or not answer.strip() or privacy.is_sensitive(answer):
        return None, 0.0
    state = {"earlier_questions": [privacy.redact(q, limit=MAX_TEXT // 4) for q in earlier],
             "assistant_answer": privacy.redact(answer, limit=MAX_TEXT)}
    return _ask(state, COVERED_EARLIER, ask, timeout, **ask_kwargs)


def guidance(role: str) -> str:
    """What to tell the agent before it answers, by who it is: ``research`` (the research bot itself),
    ``bot`` (another bot) or ``main``."""
    researcher = bot_for()
    how = "check each one in a source (documentation, web search) and cite it"
    if researcher and role == "bot":
        how = (f"check them in a source (documentation, web search) or ask {researcher} with "
               f"agent_request(bot=\"{researcher}\", reason=..., question=...), and cite the source")
    elif researcher and role == "main":
        how = (f"check them in a source (documentation, web search) or delegate to {researcher} "
               f"(agent_spawn(bot=\"{researcher}\", ...)), and cite the source")
    return ("Aegis - this request depends on specific facts (documentation of any version, dates, figures, "
            f"names, historical or technical facts). Do not answer from memory: {how}.")


FLAG = ("\n\n⚠️ Aegis: this answer states specific facts with no source consulted in this turn; "
        "check them before relying on it.")
