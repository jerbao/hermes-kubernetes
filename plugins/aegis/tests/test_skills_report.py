"""aegis.skills_report: per-day totals from skills-YYYYMMDD.jsonl."""

import json
import tempfile
import unittest
from pathlib import Path

import aegis  # noqa: F401
from aegis import skills_report


def top(s, t, q, ms, *names):
    return {"s": s, "t": t, "q": q, "mode": "on", "top": [[n, 1.0] for n in names], "ms": ms}


def loaded(s, t, name):
    return {"ev": "loaded", "name": name, "s": s, "t": t}


class Report(unittest.TestCase):
    def test_totals_per_day(self):
        # Breaks if: a count, a percentile, or the plugin-prefix match ("x:foo" vs "foo") is off.
        with tempfile.TemporaryDirectory() as tmp:
            day1 = [
                top("a", "1", "intent", 100, "foo", "bar"),
                top("a", "2", "fallback", 300, "baz"),
                top("b", "1", "intent", 200, "qux"),
                loaded("a", "1", "x:foo"),
                loaded("a", "1", "x:foo"),  # prefixed name hits; twice = one turn
                loaded("a", "2", "other"),  # loaded, not in top: no hit
                loaded("z", "9", "foo"),
            ]  # no suggestion for that turn
            lines = [json.dumps(e) for e in day1] + ["not json", "[1]"]
            Path(tmp, "skills-20261201.jsonl").write_text("\n".join(lines) + "\n")
            Path(tmp, "skills-20261202.jsonl").write_text(
                json.dumps(top("c", "1", "weird", 7, "foo")) + "\n"
            )
            out = skills_report.report(tmp)
        self.assertEqual(
            out["20261201"],
            {
                "turns": 3,
                "intent": 2,
                "fallback": 1,
                "p50": 200,
                "p95": 300,
                "loaded": 3,
                "hits": 1,
            },
        )
        self.assertEqual(
            out["20261202"],
            {"turns": 1, "intent": 0, "fallback": 1, "p50": 7, "p95": 7, "loaded": 0, "hits": 0},
        )

    def test_loaded_after_midnight_counts_on_the_day_of_the_suggestion(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "skills-20261221.jsonl").write_text(
                json.dumps(top("s", "t", "intent", 5, "foo")) + "\n"
            )
            Path(tmp, "skills-20261222.jsonl").write_text(
                json.dumps(loaded("s", "t", "foo")) + "\n"
            )
            out = skills_report.report(tmp)
        self.assertEqual((out["20261221"]["loaded"], out["20261221"]["hits"]), (1, 1))
        self.assertEqual(out.get("20261222", {}).get("hits", 0), 0)


if __name__ == "__main__":
    unittest.main()
