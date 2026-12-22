"""Per-task budget and no-progress loop detection between bots."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any

BUDGET_KEYS = {
    # Runner turns: the first task plus every follow-up or wake-up.
    "max_runs": 30,
    # Messages the bot may send to the parent or to other bots.
    "max_messages": 300,
    # Tool-calling iterations per turn (``hermes chat --max-turns``); None keeps the profile default.
    "max_turns": None,
    # Wall-clock limit for the agent's whole life; None means no limit.
    "max_minutes": None,
}
LOOP_DEFAULTS = {"loop_rounds": 4, "loop_similarity": 0.85}


def merge_budget(*sources: Mapping[str, Any] | None) -> dict[str, Any]:
    """Later sources win; an explicit null or zero removes that limit."""
    budget = dict(BUDGET_KEYS)
    for source in sources:
        for key, value in (source or {}).items():
            if key not in BUDGET_KEYS:
                continue
            try:
                number = (
                    None
                    if value in (None, "")
                    else (float(value) if key == "max_minutes" else int(value))
                )
            except (TypeError, ValueError):
                continue
            budget[key] = number if number and number > 0 else None
    return budget


def runs_left(record: Mapping[str, Any]) -> bool:
    limit = (record.get("budget") or {}).get("max_runs")
    return limit is None or record.get("runs", 0) < limit


def seconds_left(record: Mapping[str, Any], now: float | None = None) -> float | None:
    minutes = (record.get("budget") or {}).get("max_minutes")
    if not minutes or not record.get("started_at"):
        return None
    return minutes * 60 - ((now or time.time()) - record["started_at"])


def messages_left(record: Mapping[str, Any]) -> bool:
    limit = (record.get("budget") or {}).get("max_messages")
    return limit is None or record.get("sent", 0) < limit


_WORD = re.compile(r"\w+")


def _repeated(body: str, previous: list[str], threshold: float) -> bool:
    """True when at least ``threshold`` of the message's words were already said in this pair."""
    words = set(_WORD.findall(body.lower()))
    seen = set().union(*(set(_WORD.findall(p.lower())) for p in previous if p))
    if not words or not seen:
        return False
    return len(words & seen) / len(words) >= threshold


def pair_key(a: str, b: str) -> str:
    return "|".join(sorted((a, b)))


def note_bot_message(
    state: dict[str, Any],
    sender: str,
    recipient: str,
    body: str,
    settings: Mapping[str, Any] | None = None,
) -> str | None:
    """Record a bot-to-bot message; return a pause reason when the pair stopped making progress.

    No progress = the sender ran no other tool since its last message to this peer AND the text
    repeats what the pair already said. Long exchanges with real work in between never pause.
    """
    settings = {**LOOP_DEFAULTS, **(settings or {})}
    pair = state["pairs"].setdefault(
        pair_key(sender, recipient), {"streak": 0, "paused": None, "last": {}}
    )
    if pair.get("paused"):
        return pair["paused"]
    agent = state["agents"][sender]
    marks = agent.setdefault("progress_marks", {})
    worked = agent.get("progress_tools", 0) > marks.get(recipient, 0)
    marks[recipient] = agent.get("progress_tools", 0)
    previous = [pair["last"].get(sender, ""), pair["last"].get(recipient, "")]
    repeated = _repeated(body, previous, float(settings["loop_similarity"]))
    pair["last"][sender] = body[-4000:]
    pair["streak"] = 0 if worked or not repeated else pair["streak"] + 1
    if pair["streak"] >= int(settings["loop_rounds"]):
        pair["paused"] = (
            f"{sender} and {recipient} exchanged {pair['streak']} messages with no tool work "
            "and no new content"
        )
        return pair["paused"]
    return None


def resume_pairs(state: dict[str, Any], agent_id: str) -> list[str]:
    resumed = []
    for key, pair in state["pairs"].items():
        if agent_id in key.split("|") and pair.get("paused"):
            pair["paused"] = None
            pair["streak"] = 0
            resumed.append(key)
    return resumed
