"""Did the agent use a bot after we recommended it? Counts only: no request text is stored.

Events go through ``audit`` (``bots-YYYYMMDD.jsonl``); ``report`` turns them into per-bot rates.
"""
from __future__ import annotations

import time
from collections import defaultdict
from typing import Any, Dict, List, Tuple

from . import audit


def _write(event: dict, now: float) -> None:
    audit.write("bots", event, now)


def recommended(session: str, turn: str, picks: Dict[str, float], now: float = 0.0, carried: bool = False) -> None:
    """``picks`` is bot -> probability for every bot ranked this turn; ``carried`` when they are an earlier
    turn's ranking reused for a short request."""
    now = now or time.time()
    event = {"ev": "rec", "s": session, "t": turn, "picks": {k: round(v, 3) for k, v in picks.items()}, "ts": now}
    _write({**event, "carried": True} if carried else event, now)


def used(session: str, turn: str, bot: str, now: float = 0.0) -> None:
    now = now or time.time()
    _write({"ev": "use", "s": session, "t": turn, "bot": bot, "ts": now}, now)


def tool_recommended(session: str, turn: str, bot: str, tool: str, now: float = 0.0) -> None:
    """A tool call that usually belongs to ``bot`` (a test file edited, a PR opened)."""
    now = now or time.time()
    _write({"ev": "tool_rec", "s": session, "t": turn, "bot": bot, "tool": tool, "ts": now}, now)


def skill_used(session: str, turn: str, skill: str, now: float = 0.0) -> None:
    now = now or time.time()
    audit.write("skills", {"ev": "use", "s": session, "t": turn, "skill": skill, "ts": now}, now)


def _leaf(name: Any) -> str:
    # skill_view takes "category/name"; a selection lists the bare name
    return str(name or "").rsplit("/", 1)[-1]


def _since(days: float, now: float) -> float:
    return now - days * 86400 if days else 0.0


def signal(days: float = 7.0, threshold: float = 0.7, now: float = 0.0) -> Dict[str, Dict[str, Any]]:
    """Whether each shadow signal is followed. ``bots`` and ``tool`` count a recommendation as followed
    when that bot is started in the same turn; ``skills`` when one of the selected skills is loaded."""
    now = now or time.time()
    start = _since(days, now)
    bot_use: Dict[tuple, set] = defaultdict(set)
    bot_recs, tool_recs, carried = [], [], []
    for ev in audit.read("bots"):
        if float(ev.get("ts") or now) < start:
            continue
        key = (ev.get("s"), ev.get("t"))
        if ev.get("ev") == "use":
            bot_use[key].add(ev.get("bot"))
        elif ev.get("ev") == "rec":
            picked = [(key, b) for b, p in (ev.get("picks") or {}).items() if float(p) >= threshold]
            # carried picks were recommended (a bot started then was not unprompted), but are not a new ranking
            (carried if ev.get("carried") else bot_recs).extend(picked)
        elif ev.get("ev") == "tool_rec":
            tool_recs.append((key, ev.get("bot")))
    skill_use: Dict[tuple, set] = defaultdict(set)
    selections = []
    for ev in audit.read("skills"):
        # selections written before they carried a ts count as in the window (their files are pruned at 7 days)
        if float(ev.get("ts") or now) < start:
            continue
        key = (ev.get("s"), ev.get("t"))
        if ev.get("ev") == "use":
            skill_use[key].add(_leaf(ev.get("skill")))
        elif ev.get("ev") == "selection" and ev.get("selected") and not ev.get("carried"):
            selections.append((key, {_leaf(n) for n in ev["selected"]}))

    def rate(hits: int, n: int) -> Dict[str, Any]:
        return {"n": n, "followed": hits, "rate": round(hits / n, 3) if n else 0.0}

    return {
        "bots": rate(sum(b in bot_use[k] for k, b in bot_recs), len(bot_recs)),
        "tool": rate(sum(b in bot_use[k] for k, b in tool_recs), len(tool_recs)),
        "skills": rate(sum(bool(sel & skill_use[k]) for k, sel in selections), len(selections)),
        "unprompted_bot_uses": sum(len(bots - {b for k2, b in bot_recs + tool_recs + carried if k2 == k})
                                   for k, bots in bot_use.items()),
    }


def _brier_and_ece(pairs: List[tuple[float, float]], num_bins: int = 5) -> tuple[float, float]:
    """Calculate Brier Score and Expected Calibration Error (ECE) over (predicted_p, actual_y) pairs."""
    if not pairs:
        return 0.0, 0.0
    n = len(pairs)
    brier = sum((p - y) ** 2 for p, y in pairs) / n

    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        if b == num_bins - 1:
            bin_items = [item for item in pairs if low <= item[0] <= 1.0 + 1e-9]
        else:
            bin_items = [item for item in pairs if low <= item[0] < high]

        count = len(bin_items)
        if count > 0:
            avg_conf = sum(p for p, _ in bin_items) / count
            avg_acc = sum(y for _, y in bin_items) / count
            ece += (count / n) * abs(avg_acc - avg_conf)

    return round(brier, 4), round(ece, 4)


def report(threshold: float = 0.5, num_bins: int = 5) -> Dict[str, Dict[str, float]]:
    """Per bot: turns where it was recommended, follow rate, Brier score, and ECE."""
    used_in: Dict[tuple, set] = defaultdict(set)
    recs: List[dict] = []
    for ev in audit.read("bots"):
        if ev.get("ev") == "use":
            used_in[(ev.get("s"), ev.get("t"))].add(ev.get("bot"))
        elif ev.get("ev") == "rec" and not ev.get("carried"):
            recs.append(ev)

    stats: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
        "recommended": 0, "followed": 0, "unprompted": 0, "follow_rate": 0.0,
        "brier_score": 0.0, "ece": 0.0,
    })
    bot_pairs: Dict[str, List[tuple[float, float]]] = defaultdict(list)

    for ev in recs:
        hit = used_in.get((ev["s"], ev["t"]), set())
        for bot, p in ev.get("picks", {}).items():
            p_float = float(p)
            actual = 1.0 if bot in hit else 0.0
            bot_pairs[bot].append((p_float, actual))
            if p_float >= threshold:
                stats[bot]["recommended"] += 1
                stats[bot]["followed"] += bot in hit
            else:
                stats[bot]["unprompted"] += bot in hit

    for bot, s in stats.items():
        s["follow_rate"] = round(s["followed"] / s["recommended"], 3) if s["recommended"] else 0.0
        brier, ece = _brier_and_ece(bot_pairs[bot], num_bins=num_bins)
        s["brier_score"] = brier
        s["ece"] = ece

    return dict(stats)
