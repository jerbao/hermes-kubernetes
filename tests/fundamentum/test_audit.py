"""fundamentum.audit: shared refusal log (line shape, root rule, detail filter, retention, appends, reading, CLI)."""

import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fundamentum import audit

ROOT = Path(__file__).resolve().parents[2]
KEYS = {"ts", "profile", "plugin", "ev", "mode", "tool", "reason", "detail", "s", "call", "card"}
DAY = 86400


FAKE = 'import os\nfrom pathlib import Path\n\n\ndef get_hermes_home():\n    return Path(os.environ["HERMES_HOME"])\n'


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "root"
        self.root.mkdir()
        # without the runtime's hermes_constants the recorder falls back to ~/.hermes; a stand-in that
        # honours HERMES_HOME keeps every write (and every subprocess) inside the tmp dir
        shim = Path(tmp.name) / "shim"
        shim.mkdir()
        (shim / "hermes_constants.py").write_text(FAKE)
        self.env = {
            **os.environ,
            "HERMES_HOME": str(self.root),
            "PYTHONPATH": f"{shim}{os.pathsep}{ROOT}",
        }
        self.env.pop("HERMES_KANBAN_TASK", None)
        sys.path.insert(0, str(shim))
        self.addCleanup(sys.path.remove, str(shim))
        self.addCleanup(sys.modules.pop, "hermes_constants", None)
        sys.modules.pop("hermes_constants", None)
        env = patch.dict(os.environ, {"HERMES_HOME": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HERMES_KANBAN_TASK", None)

    def files(self):
        return sorted((self.root / "audit").glob("refusals-*.jsonl"))

    def lines(self):
        return [json.loads(x) for f in self.files() for x in f.read_text().splitlines()]


class LineTest(Base):
    def test_line_has_exactly_the_documented_keys_and_a_parseable_ts(self):
        audit.refusal("regula", "block", "terminal", "gate_infra", session="s1", call="c1")
        (line,) = self.lines()
        self.assertEqual(set(line), KEYS)
        self.assertIsNotNone(datetime.datetime.fromisoformat(line["ts"]).utcoffset())
        self.assertEqual(
            (line["plugin"], line["ev"], line["mode"], line["tool"], line["reason"]),
            ("regula", "block", "on", "terminal", "gate_infra"),
        )
        self.assertEqual(
            (line["s"], line["call"], line["detail"], line["card"]), ("s1", "c1", "", "")
        )

    def test_card_comes_from_the_process_env(self):
        with patch.dict(os.environ, {"HERMES_KANBAN_TASK": "t_10b55f9b"}):
            audit.refusal("regula", "block", "terminal", "x")
        self.assertEqual(self.lines()[0]["card"], "t_10b55f9b")

    def test_file_is_named_after_the_local_day_of_now(self):
        now = time.mktime((2026, 12, 8, 23, 59, 0, 0, 0, -1))
        audit.refusal("regula", "block", "t", "x", now=now)
        self.assertEqual([f.name for f in self.files()], ["refusals-20261208.jsonl"])

    def test_profile_home_writes_to_the_root_and_names_the_profile(self):
        with patch.dict(os.environ, {"HERMES_HOME": str(self.root / "profiles" / "x")}):
            audit.refusal("aegis", "block", "t", "x")
            self.assertEqual(audit.folder(), self.root / "audit")
        self.assertEqual(self.lines()[0]["profile"], "x")

    def test_root_home_is_profile_default(self):
        audit.refusal("aegis", "block", "t", "x")
        self.assertEqual(self.lines()[0]["profile"], "default")

    def test_detail_that_fails_the_pattern_is_dropped_and_the_text_is_in_no_line(self):
        audit.refusal(
            "regula",
            "block",
            "t",
            "rule",
            detail="regula: Blocked by project rule X: rm -rf $TOKEN",
        )
        self.assertEqual(self.lines()[0]["detail"], "")
        self.assertNotIn("TOKEN", self.files()[0].read_text())

    def test_detail_that_passes_is_kept(self):
        audit.refusal("regula", "block", "t", "gate_infra", detail="ProjectError: exit code 255")
        self.assertEqual(self.lines()[0]["detail"], "ProjectError: exit code 255")

    def test_detail_longer_than_80_is_dropped(self):
        audit.refusal("regula", "block", "t", "x", detail="a" * 81)
        audit.refusal("regula", "block", "t", "x", detail="a" * 80)
        self.assertEqual([len(x["detail"]) for x in self.lines()], [0, 80])

    def test_identifiers_that_fail_the_pattern_become_invalid(self):
        audit.refusal("a b", "block", "a b", "a\nb", mode="x y")
        (line,) = self.lines()
        self.assertEqual(
            (line["plugin"], line["tool"], line["reason"], line["mode"]), ("invalid",) * 4
        )

    def test_event_outside_the_list_becomes_invalid_and_every_listed_one_is_kept(self):
        audit.refusal("p", "nope", "t", "x")
        for ev in audit.EVENTS:
            audit.refusal("p", ev, "t", "x")
        self.assertEqual([x["ev"] for x in self.lines()], ["invalid", *audit.EVENTS])

    def test_long_session_and_call_are_cut_at_128(self):
        audit.refusal("p", "block", "t", "x", session="s" * 300, call="c" * 300)
        (line,) = self.lines()
        self.assertEqual((len(line["s"]), len(line["call"])), (128, 128))

    def test_constants(self):
        self.assertEqual((audit.KEEP_DAYS, audit.HOOK_LIMIT), (30, 30.0))
        self.assertEqual(audit.EVENTS, ("block", "would_block", "slow", "error", "denied"))


class RetentionTest(Base):
    def aged(self, name, days):
        (self.root / "audit").mkdir(exist_ok=True)
        path = self.root / "audit" / name
        path.write_text("{}\n")
        old = time.time() - days * DAY
        os.utime(path, (old, old))

    def test_file_31_days_old_is_removed_and_29_stays(self):
        self.aged("refusals-20260101.jsonl", 31)
        self.aged("refusals-20260102.jsonl", 29)
        audit.refusal("p", "block", "t", "x")
        names = [f.name for f in self.files()]
        self.assertNotIn("refusals-20260101.jsonl", names)
        self.assertIn("refusals-20260102.jsonl", names)

    def test_only_the_refusals_prefix_is_pruned(self):
        self.aged("other-20260101.jsonl", 90)
        audit.refusal("p", "block", "t", "x")
        self.assertTrue((self.root / "audit" / "other-20260101.jsonl").exists())


class NeverRaisesTest(Base):
    @unittest.skipIf(os.geteuid() == 0, "root ignores chmod")
    def test_unwritable_folder_returns_none(self):
        folder = self.root / "audit"
        folder.mkdir()
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        self.assertIsNone(audit.refusal("p", "block", "t", "x"))
        self.assertEqual(list(folder.iterdir()), [])

    def test_folder_that_is_a_file_returns_none(self):
        (self.root / "audit").write_text("")
        self.assertIsNone(audit.refusal("p", "block", "t", "x"))

    def test_unexpected_exception_is_swallowed(self):
        with patch.object(audit, "folder", side_effect=RuntimeError("boom")):
            self.assertIsNone(audit.refusal("p", "block", "t", "x"))


WRITER = """
import sys
from fundamentum import audit
for i in range(200):
    audit.refusal("p", "block", "t", "r", session="w" + sys.argv[1], call=str(i), detail="d" * 70)
"""


class ConcurrencyTest(Base):
    def test_8_processes_x_200_calls_give_1600_whole_lines(self):
        procs = [
            subprocess.Popen([sys.executable, "-c", WRITER, str(n)], env=self.env, cwd=ROOT)
            for n in range(8)
        ]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0] * 8)
        (file,) = self.files()
        text = file.read_text().splitlines()
        self.assertEqual(len(text), 1600)
        got = [json.loads(x) for x in text]
        self.assertEqual(
            {(x["s"], x["call"]) for x in got},
            {(f"w{n}", str(i)) for n in range(8) for i in range(200)},
        )


class ReadTest(Base):
    def put(self, day, *rows, raw=()):
        (self.root / "audit").mkdir(exist_ok=True)
        text = "".join(json.dumps(r) + "\n" for r in rows) + "".join(raw)
        (self.root / "audit" / f"refusals-{day}.jsonl").write_text(text)

    def test_range_of_two_days_returns_only_those_files_oldest_first(self):
        for d in ("20261207", "20261208", "20261209", "20261210"):
            self.put(d, {"day": d})
        real = Path.glob
        # the directory order is the filesystem's; hand the files over newest first to see the sort
        with patch.object(Path, "glob", lambda s, p: iter(sorted(real(s, p), reverse=True))):
            got = list(audit.read(datetime.date(2026, 12, 8), datetime.date(2026, 12, 9)))
        self.assertEqual([x["day"] for x in got], ["20261208", "20261209"])

    def test_garbage_line_in_the_middle_is_skipped(self):
        self.put("20261208", {"n": 1}, raw=["not json\n", "[1, 2]\n", json.dumps({"n": 2}) + "\n"])
        got = list(audit.read(datetime.date(2026, 12, 8), datetime.date(2026, 12, 8)))
        self.assertEqual(got, [{"n": 1}, {"n": 2}])

    def test_file_with_a_bad_name_or_unreadable_bytes_is_skipped(self):
        self.put("20261208", {"n": 1})
        (self.root / "audit" / "refusals-notaday.jsonl").write_text('{"n": 9}\n')
        (self.root / "audit" / "refusals-20261209.jsonl").write_bytes(b"\xff\xfe\n")
        got = list(audit.read(datetime.date(2026, 12, 1), datetime.date(2026, 12, 31)))
        self.assertEqual(got, [{"n": 1}])

    def test_no_folder_reads_nothing(self):
        self.assertEqual(
            list(audit.read(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31))), []
        )


class MainTest(Base):
    def setUp(self):
        super().setUp()
        t = time.mktime((2026, 12, 8, 12, 0, 0, 0, 0, -1))
        audit.refusal("regula", "block", "terminal", "gate_infra", now=t)
        audit.refusal("regula", "block", "terminal", "gate_infra", now=t)
        audit.refusal("aegis", "would_block", "patch", "uncovered", mode="shadow", now=t)
        audit.refusal("aegis", "block", "patch", "polling", now=t + 2 * DAY)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audit.main(list(argv))
        return code, out.getvalue()

    def test_counts_per_day_plugin_ev_reason(self):
        code, out = self.run_main("--since", "2026-12-08", "--until", "2026-12-08")
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            ["2026-12-08 aegis would_block uncovered 1", "2026-12-08 regula block gate_infra 2"],
        )

    def test_until_is_inclusive_and_since_is_too(self):
        _, out = self.run_main("--since", "2026-12-08", "--until", "2026-12-10")
        self.assertEqual(len(out.splitlines()), 3)
        self.assertIn("2026-12-10 aegis block polling 1", out)

    def test_plugin_filter(self):
        _, out = self.run_main(
            "--since", "2026-12-08", "--until", "2026-12-10", "--plugin", "regula"
        )
        self.assertEqual(out.splitlines(), ["2026-12-08 regula block gate_infra 2"])

    def test_lines_prints_the_raw_json_lines(self):
        _, out = self.run_main(
            "--since", "2026-12-08", "--until", "2026-12-08", "--lines", "--plugin", "aegis"
        )
        (row,) = [json.loads(x) for x in out.splitlines()]
        self.assertEqual(
            (row["plugin"], row["ev"], row["mode"]), ("aegis", "would_block", "shadow")
        )

    def test_default_window_is_the_last_7_days(self):
        audit.refusal("p", "block", "t", "today")
        audit.refusal("p", "block", "t", "d6", now=time.time() - 6 * DAY)
        audit.refusal("p", "block", "t", "d7", now=time.time() - 7 * DAY)
        _, out = self.run_main("--lines")
        reasons = {json.loads(x)["reason"] for x in out.splitlines()}
        self.assertTrue({"today", "d6"} <= reasons)
        self.assertNotIn("d7", reasons)

    def test_no_files_prints_nothing_and_exits_0(self):
        with patch.dict(os.environ, {"HERMES_HOME": str(self.root / "empty")}):
            self.assertEqual(self.run_main(), (0, ""))

    def test_module_entry_point_runs(self):
        got = subprocess.run(
            [
                sys.executable,
                "-m",
                "fundamentum.audit",
                "--since",
                "2026-12-08",
                "--until",
                "2026-12-08",
            ],
            env=self.env,
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("2026-12-08 regula block gate_infra 2", got.stdout)


if __name__ == "__main__":
    unittest.main()
