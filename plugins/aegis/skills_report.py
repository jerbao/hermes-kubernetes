"""Per-day cost/benefit of the skill selector, from its skills-YYYYMMDD.jsonl audit files.

usage: python3 -m aegis.skills_report [DIR]     (DIR defaults to the aegis audit folder)
Columns: turns, q=intent/q=fallback, ms p50/p95, turns with a skill_view, hits (loaded skill was in the top 3).
Cost is not here: the host records the intent call as auxiliary usage of the session, task "aegis_skill_intent"
(tokens + estimated_cost_usd); query that task in the session usage for the same days.
"""

import json
import sys
from collections import defaultdict
from pathlib import Path


def _pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(p * len(values)))] if values else 0


def _short(name):
    return name.split(":", 1)[-1]


def report(folder):
    rows = []
    for path in sorted(Path(folder).glob("skills-*.jsonl")):
        day = path.stem.split("-", 1)[1]
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                rows.append((day, ev))
    days = defaultdict(
        lambda: {"turns": 0, "intent": 0, "fallback": 0, "ms": [], "loaded": 0, "hits": 0}
    )
    top = {}
    loaded = {}
    for day, ev in rows:
        key = (ev.get("s"), ev.get("t"))
        if ev.get("ev") == "loaded":
            loaded.setdefault(key, (day, set()))[1].add(_short(str(ev.get("name"))))
        elif "top" in ev:
            d = days[day]
            d["turns"] += 1
            d[ev.get("q") if ev.get("q") in ("intent", "fallback") else "fallback"] += 1
            d["ms"].append(ev.get("ms") or 0)
            top[key] = (day, {_short(n) for n, _ in ev["top"]})
    # A turn belongs to the day of its suggestion, even when the skill_view lands after midnight.
    for key, (day, names) in loaded.items():
        suggested_day, suggested = top.get(key, (day, set()))
        d = days[suggested_day]
        d["loaded"] += 1
        d["hits"] += bool(names & suggested)
    out = {}
    for day, d in sorted(days.items()):
        out[day] = {
            "turns": d["turns"],
            "intent": d["intent"],
            "fallback": d["fallback"],
            "p50": _pct(d["ms"], 0.5),
            "p95": _pct(d["ms"], 0.95),
            "loaded": d["loaded"],
            "hits": d["hits"],
        }
    return out


def main(folder=None):
    if folder is None:
        from .gates import audit

        folder = audit.folder()
    print("day       turns intent fallback p50ms p95ms loaded hits")
    for day, r in report(folder).items():
        print(
            f"{day} {r['turns']:5} {r['intent']:6} {r['fallback']:8} {r['p50']:5} {r['p95']:5} {r['loaded']:6} {r['hits']:4}"
        )


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
