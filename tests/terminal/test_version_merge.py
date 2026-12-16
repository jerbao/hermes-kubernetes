import base64
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
import hermes_kubernetes.state.versioning as native

spec = importlib.util.spec_from_file_location(
    "version_merge_target", ROOT / "hermes_kubernetes/terminal/versioning.py"
)
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)

JSON = "customizations/default/plugins/own/settings.json"
TEXT = "customizations/default/skills/own/SKILL.md"
LINES = ["line %02d" % i for i in range(1, 21)]
FORTALEZA = ZoneInfo("America/Fortaleza")


def at(hour):
    return datetime(2026, 12, 15, hour, 0, tzinfo=FORTALEZA)


class Client:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def execute(self, argv, out, err, timeout):
        self.calls.append(argv)
        if self.fail:
            raise OSError("socket gone")
        return {"returncode": 0, "timed_out": False}


class Fake:
    def __init__(self, client):
        self.client = client


class WithClient(workspace.LocalRuntime):
    def __init__(self, home, client):
        super().__init__(home, home.parent / "source")
        self.client = client


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root, self.home = base / "project", base / "native"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.test")
        (self.root / ".gitignore").write_text(".local/\n")
        self.home.mkdir()
        (self.home / "config.yaml").write_text("model: {default: test}\n")
        (self.home / "skills/own").mkdir(parents=True)
        (self.home / "skills/own/SKILL.md").write_text("\n".join(LINES) + "\n")
        (self.home / "plugins/own").mkdir(parents=True)
        (self.home / "plugins/own/settings.json").write_text(
            json.dumps({"a": 1, "b": 1, "c": {"x": 1}})
        )
        self.runtime = workspace.LocalRuntime(self.home, base / "source")
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "synchronized")
        self.commit("v1")
        self.instance({"name": "Nyra", "notify_target": "telegram:123"})

    def instance(self, data):
        (self.root / "instance.json").write_text(json.dumps(data))

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args], stderr=subprocess.PIPE, text=True
        ).strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def pod(self, name):
        return self.home / name.removeprefix("customizations/default/")

    def git_file(self, name):
        return self.root / name

    def edit_json(self, path, **changes):
        data = json.loads(path.read_text())
        data.update(changes)
        path.write_text(json.dumps(data))

    def edit_line(self, path, number, text):
        lines = path.read_text().splitlines()
        lines[number - 1] = text
        path.write_text("\n".join(lines) + "\n")

    def conflicts(self):
        return json.loads((self.root / ".local/versioning/conflicts.json").read_text())

    def old_baseline(self):
        state = self.root / ".local/versioning/baseline.json"
        baseline = json.loads(state.read_text())
        state.write_text(json.dumps({k: workspace.sha_of(v) for k, v in baseline.items()}))

    # 1
    def test_change_on_one_side_only_flows_to_the_other(self):
        self.edit_json(self.pod(JSON), a=2)
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "synchronized")
        self.assertEqual(json.loads(self.git_file(JSON).read_text())["a"], 2)
        self.edit_json(self.git_file(JSON), b=9)
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "synchronized")
        self.assertEqual(json.loads(self.pod(JSON).read_text())["b"], 9)

    # 2
    def test_json_with_different_keys_on_both_sides_merges_cleanly(self):
        self.edit_json(self.pod(JSON), a=2)
        self.edit_json(self.git_file(JSON), b=3)
        result = workspace.reconcile(self.root, self.runtime)
        self.assertEqual(result["status"], "synchronized")
        for path in (self.pod(JSON), self.git_file(JSON)):
            self.assertEqual(json.loads(path.read_text()), {"a": 2, "b": 3, "c": {"x": 1}})
        self.assertFalse((self.root / ".local/versioning/conflicts.json").exists())
        baseline = json.loads((self.root / ".local/versioning/baseline.json").read_text())
        self.assertEqual(baseline[JSON]["sha256"], native.digest(self.pod(JSON).read_bytes()))

    # 3
    def test_json_same_key_changed_on_both_sides_conflicts_naming_the_key(self):
        self.edit_json(self.pod(JSON), a=2)
        self.edit_json(self.git_file(JSON), a=3, b=5)
        result = workspace.reconcile(self.root, self.runtime)
        self.assertEqual((result["status"], result["conflicts"]), ("conflict", [JSON]))
        self.assertEqual(self.conflicts()["details"][JSON], ["a"])
        self.assertEqual(json.loads(self.pod(JSON).read_text())["a"], 2)
        self.assertEqual(json.loads(self.git_file(JSON).read_text())["a"], 3)

    # 4
    def test_text_edits_on_distant_lines_merge_cleanly(self):
        self.edit_line(self.pod(TEXT), 2, "pod edit")
        self.edit_line(self.git_file(TEXT), 18, "git edit")
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "synchronized")
        for path in (self.pod(TEXT), self.git_file(TEXT)):
            lines = path.read_text().splitlines()
            self.assertEqual((lines[1], lines[17]), ("pod edit", "git edit"))

    # 5
    def test_text_edits_on_the_same_line_conflict_with_hunk_count(self):
        self.edit_line(self.pod(TEXT), 10, "pod edit")
        self.edit_line(self.git_file(TEXT), 10, "git edit")
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "conflict")
        detail = self.conflicts()["details"][TEXT]
        self.assertIsInstance(detail, int)
        self.assertEqual(detail, 1)

    # 6
    def test_deleted_on_one_side_and_edited_on_the_other_conflicts(self):
        self.pod(TEXT).unlink()
        self.edit_line(self.git_file(TEXT), 3, "git edit")
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "conflict")
        self.assertEqual(self.conflicts()["details"][TEXT], "deleted-on-one-side")

    # 7
    def test_old_baseline_with_only_a_sha_string_is_still_accepted(self):
        self.old_baseline()
        self.edit_json(self.pod(JSON), a=2)
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "synchronized")
        self.assertEqual(json.loads(self.git_file(JSON).read_text())["a"], 2)
        baseline = json.loads((self.root / ".local/versioning/baseline.json").read_text())
        self.assertEqual(baseline[JSON]["sha256"], native.digest(self.git_file(JSON).read_bytes()))
        self.assertTrue(baseline[JSON]["blob"])

    # 8
    def test_without_blob_the_base_is_found_in_git_history(self):
        old = self.git_file(TEXT).read_bytes()
        self.old_baseline()
        self.edit_line(self.pod(TEXT), 2, "pod edit")
        self.edit_line(self.git_file(TEXT), 18, "git edit")
        self.assertEqual(workspace.reconcile(self.root, self.runtime)["status"], "synchronized")
        self.assertIn("pod edit", self.git_file(TEXT).read_text())
        self.assertIn("git edit", self.git_file(TEXT).read_text())
        self.assertEqual(workspace.merge_base(self.root, TEXT, native.digest(old), "x"), old)
        self.assertIsNone(workspace.merge_base(self.root, TEXT, "0" * 64, "1" * 64))

    def test_merge_base_prefers_blob_and_with_blobs_records_it(self):
        self.edit_line(self.git_file(TEXT), 5, "never committed")
        old = self.git_file(TEXT).read_bytes()
        entry = workspace.with_blobs(self.root, {TEXT: native.digest(old)})[TEXT]
        self.assertEqual(entry["sha256"], native.digest(old))
        self.edit_line(self.git_file(TEXT), 1, "moved on")
        self.assertEqual(workspace.merge_base(self.root, TEXT, entry, "x"), old)

    def test_with_blobs_skips_missing_files_and_non_git_roots(self):
        self.assertEqual(
            workspace.with_blobs(self.root, {"customizations/none": "h"}),
            {"customizations/none": "h"},
        )
        with tempfile.TemporaryDirectory() as other:
            self.assertEqual(workspace.with_blobs(Path(other), {"x": "h"}), {"x": "h"})
            self.assertIsNone(workspace.merge_base(Path(other), "x", "h", "t"))

    def test_merge_json_and_merge_text_units(self):
        base, ours, theirs = {"a": 1, "d": 1}, {"a": 2, "d": 1}, {"a": 1}
        self.assertEqual(workspace.merge_json(base, ours, theirs), ({"a": 2}, []))
        self.assertEqual(workspace.merge_json({"d": 1}, {"d": 2}, {}), ({}, ["d"]))
        self.assertEqual(workspace.merge_json({}, [], {})[1], ["."])
        self.assertEqual(
            workspace.merge_json({"k": {"x": 1}}, {"k": {"x": 2}}, {"k": {"x": 3}})[1], ["k.x"]
        )
        self.assertEqual(
            workspace.merge_text(b"1\n2\n", b"1\n2\n", b"1\n2\n3\n"), (b"1\n2\n3\n", None)
        )
        self.assertEqual(workspace.merge_text(b"a\n", b"o\n", b"b\n"), (None, 1))

    def history_blobs(self, name):
        out = self.git("log", "-m", "--format=", "--raw", "--no-abbrev", "--", name)
        return [line.split()[3].encode() for line in out.splitlines() if line.startswith(":")]

    def timing_out(self, word):
        real = subprocess.run

        def run(argv, *args, **kwargs):
            if word in argv:
                raise subprocess.TimeoutExpired(argv, 90)
            return real(argv, *args, **kwargs)

        return patch.object(workspace.subprocess, "run", run)

    def test_git_log_timeout_makes_no_base_conflict_instead_of_aborting(self):
        self.old_baseline()
        self.edit_line(self.pod(TEXT), 2, "pod edit")
        self.edit_line(self.git_file(TEXT), 18, "git edit")
        with self.timing_out("log"):
            result = workspace.reconcile(self.root, self.runtime)
        self.assertEqual((result["status"], result["conflicts"]), ("conflict", [TEXT]))
        self.assertEqual(self.conflicts()["details"][TEXT], "no-base")

    def test_merge_file_timeout_makes_merge_error_conflict_instead_of_aborting(self):
        self.edit_line(self.pod(TEXT), 2, "pod edit")
        self.edit_line(self.git_file(TEXT), 18, "git edit")
        with self.timing_out("merge-file"):
            result = workspace.reconcile(self.root, self.runtime)
        self.assertEqual((result["status"], result["conflicts"]), ("conflict", [TEXT]))
        self.assertEqual(self.conflicts()["details"][TEXT], "merge-error")

    def test_with_blobs_timeout_returns_the_input_baseline(self):
        baseline = {TEXT: native.digest(self.git_file(TEXT).read_bytes())}
        for word in ("hash-object", "mktree"):
            with self.subTest(word=word), self.timing_out(word):
                self.assertEqual(workspace.with_blobs(self.root, dict(baseline)), baseline)

    def versions(self, count=4):
        contents = []
        for i in range(count):
            self.edit_line(self.git_file(TEXT), 1, "version %d" % i)
            self.commit("v%d" % (i + 2))
            contents.append(self.git_file(TEXT).read_bytes())
        return contents

    def test_find_blob_finds_the_matching_version_among_many(self):
        contents = self.versions()
        blobs = self.history_blobs(TEXT)
        for old in contents[:-1]:
            self.assertEqual(workspace.find_blob(self.root, blobs, native.digest(old)), old)
        self.assertIsNone(workspace.find_blob(self.root, blobs, "0" * 64))

    def test_find_blob_stops_reading_at_the_first_match(self):
        contents = self.versions()
        blobs = self.history_blobs(TEXT)
        wanted = native.digest(contents[-2])  # second newest
        pulled = []

        def feed():
            for blob in blobs:
                pulled.append(blob)
                yield blob

        self.assertEqual(workspace.find_blob(self.root, feed(), wanted), contents[-2])
        self.assertEqual(pulled, blobs[:2])

    def test_find_blob_skips_missing_blobs(self):
        contents = self.versions(2)
        blobs = self.history_blobs(TEXT)
        absent = b"1" * 40
        found = workspace.find_blob(
            self.root, [absent, blobs[1], absent, blobs[2]], native.digest(contents[0])
        )
        self.assertEqual(found, contents[0])
        self.assertIsNone(workspace.find_blob(self.root, [absent], "0" * 64))

    def test_find_blob_kills_a_hung_cat_file_and_raises_quickly(self):
        real_timer = workspace.threading.Timer
        with tempfile.TemporaryDirectory() as bin_dir:
            fake = Path(bin_dir) / "git"
            fake.write_text("#!/bin/sh\nexec sleep 5\n")
            fake.chmod(0o755)
            env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}
            with (
                patch.dict(os.environ, env),
                patch.object(workspace.threading, "Timer", lambda _s, fn: real_timer(0.3, fn)),
            ):
                start = time.monotonic()
                with self.assertRaises((OSError, ValueError)):
                    workspace.find_blob(self.root, [b"a" * 40], "0" * 64)
                elapsed = time.monotonic() - start
        self.assertLess(elapsed, 3)

    def test_transient_find_blob_failure_is_not_cached_as_no_base(self):
        contents = self.versions(2)
        wanted = native.digest(contents[0])
        misses = self.root / ".local/versioning/no-base.json"
        for error in (OSError("cat-file stopped answering"), ValueError("short blob")):
            with self.subTest(error=error):
                with patch.object(workspace, "find_blob", side_effect=error):
                    self.assertIsNone(workspace.merge_base(self.root, TEXT, wanted, "x"))
                self.assertNotIn(TEXT, json.loads(misses.read_text()) if misses.is_file() else {})
                self.assertEqual(workspace.merge_base(self.root, TEXT, wanted, "x"), contents[0])

    def test_true_miss_is_cached_in_no_base_file(self):
        self.versions(2)
        self.assertIsNone(workspace.merge_base(self.root, TEXT, "0" * 64, "x"))
        misses = self.root / ".local/versioning/no-base.json"
        self.assertIn(TEXT, json.loads(misses.read_text()))

    def test_find_blob_never_reads_past_the_match(self):
        contents = self.versions(2)
        blobs = self.history_blobs(TEXT)
        bogus = [blobs[1], b"not a valid object name"]
        found = workspace.find_blob(self.root, bogus, native.digest(contents[0]))
        self.assertEqual(found, contents[0])

    def test_no_base_search_is_not_repeated_for_the_same_history(self):
        self.versions(2)
        with patch.object(workspace, "find_blob", wraps=workspace.find_blob) as spy:
            for _ in range(2):
                self.assertIsNone(workspace.merge_base(self.root, TEXT, "0" * 64, "x"))
            self.assertEqual(spy.call_count, 1)
            self.assertIsNone(workspace.merge_base(self.root, TEXT, "1" * 64, "x"))
            self.assertEqual(spy.call_count, 2)

    def test_no_base_search_runs_again_after_a_new_commit_and_finds_the_base(self):
        future = b"\n".join(b"future %02d" % i for i in range(5)) + b"\n"
        wanted = native.digest(future)
        with patch.object(workspace, "find_blob", wraps=workspace.find_blob) as spy:
            self.assertIsNone(workspace.merge_base(self.root, TEXT, wanted, "x"))
            self.assertIsNone(workspace.merge_base(self.root, TEXT, wanted, "x"))
            self.assertEqual(spy.call_count, 1)
            self.git_file(TEXT).write_bytes(future)
            self.commit("future")
            self.assertEqual(workspace.merge_base(self.root, TEXT, wanted, "x"), future)
            self.assertEqual(spy.call_count, 2)

    def test_corrupt_no_base_file_is_treated_as_empty(self):
        self.versions(1)
        misses = self.root / ".local/versioning/no-base.json"
        for garbage in ("{not json", ""):
            with self.subTest(garbage=garbage):
                misses.write_text(garbage)
                self.assertIsNone(workspace.merge_base(self.root, TEXT, "0" * 64, "x"))
                self.assertIn(TEXT, json.loads(misses.read_text()))

    def test_no_base_file_holding_a_non_object_json_is_treated_as_empty(self):
        self.versions(1)
        misses = self.root / ".local/versioning/no-base.json"
        misses.write_text("[1, 2]")
        self.assertIsNone(workspace.merge_base(self.root, TEXT, "0" * 64, "x"))
        self.assertIn(TEXT, json.loads(misses.read_text()))

    # 9
    def test_same_conflict_signature_twice_sends_once(self):
        client = Client()
        for _ in range(2):
            workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(10))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.calls[0][:5], ["hermes", "send", "--json", "-t", "telegram:123"])
        self.assertTrue(client.calls[0][5].startswith("[Nyra] "))
        self.assertIn("1 arquivo(s)", client.calls[0][5])
        workspace.notify(self.root, Fake(client), {JSON: ["b"]}, now=at(10))
        self.assertEqual(len(client.calls), 2)

    # 10
    def test_before_nine_in_fortaleza_only_queues(self):
        client = Client()
        workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(8))
        self.assertEqual(client.calls, [])
        queue = self.root / ".local/versioning/notify-queue.jsonl"
        self.assertEqual(len(queue.read_text().splitlines()), 1)
        workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(9))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(queue.read_text(), "")

    def test_without_instance_json_or_target_nothing_is_queued_or_sent(self):
        queue = self.root / ".local/versioning/notify-queue.jsonl"
        (self.root / "instance.json").unlink()
        for data in (None, {"name": "Nyra"}, {"name": "Nyra", "notify_target": ""}):
            with self.subTest(data=data):
                if data is not None:
                    self.instance(data)
                client = Client()
                workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(10))
                self.assertEqual(client.calls, [])
                self.assertFalse(queue.exists())

    def test_prefix_falls_back_to_hermes_without_name(self):
        self.instance({"notify_target": "telegram:123"})
        client = Client()
        workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(10))
        self.assertTrue(client.calls[0][5].startswith("[Hermes] "))

    def test_send_hour_uses_instance_timezone_when_now_is_omitted(self):
        # 12:00 UTC = 09:00 Fortaleza (sends), 02:00 Honolulu (queues only), UTC default sends.
        real = datetime(2026, 12, 15, 12, 0, tzinfo=ZoneInfo("UTC"))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return real.astimezone(tz)

        for zone, sent in (("America/Fortaleza", 1), ("Pacific/Honolulu", 0), (None, 1)):
            with self.subTest(zone=zone), patch("datetime.datetime", Clock):
                self.instance(
                    {"notify_target": "telegram:123"} | ({"timezone": zone} if zone else {})
                )
                for f in ("notify.json", "notify-queue.jsonl"):
                    (self.root / ".local/versioning" / f).unlink(missing_ok=True)
                client = Client()
                workspace.notify(self.root, Fake(client), {JSON: ["a"]})
                self.assertEqual(len(client.calls), sent)

    def test_resolved_conflict_drops_the_queued_notice(self):
        client = Client()
        workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(8))
        workspace.notify(self.root, Fake(client), {}, now=at(10))
        self.assertEqual(client.calls, [])
        self.assertEqual((self.root / ".local/versioning/notify-queue.jsonl").read_text(), "")

    # 11
    def test_failing_execute_keeps_the_notice_queued_and_sync_result_unchanged(self):
        client = Client(fail=True)
        workspace.notify(self.root, Fake(client), {JSON: ["a"]}, now=at(10))
        queue = self.root / ".local/versioning/notify-queue.jsonl"
        self.assertEqual(len(queue.read_text().splitlines()), 1)

        self.edit_json(self.pod(JSON), a=2)
        self.edit_json(self.git_file(JSON), a=3)
        with patch.object(workspace, "NOTIFY_HOUR", 0):
            plain = workspace.reconcile(self.root, self.runtime)
            failing = workspace.reconcile(self.root, WithClient(self.home, client))
        self.assertGreaterEqual(len(client.calls), 1)
        self.assertEqual(failing, plain)
        self.assertEqual(failing["status"], "conflict")
        self.assertEqual(len(queue.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
