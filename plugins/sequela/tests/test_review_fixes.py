"""Regressions of the review backlog: size, shared cleaners and rebuilding the index."""

from __future__ import annotations

import contextvars
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import sequela
from sequela import rules
from sequela.__main__ import index

COUPLINGS = "docs/architecture/couplings.md"

HEADER = "| resource | kind | component | role | what | notes |\n|---|---|---|---|---|---|\n"


class Size(unittest.TestCase):
    def test_pending_md_has_no_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / "docs"
            docs.mkdir()
            (docs / "pending.md").write_text("word " * 30000)
            self.assertEqual(rules.size(Path(tmp)), [])


class SharedCleaner(unittest.TestCase):
    def missing(self, resource):
        with tempfile.TemporaryDirectory() as tmp:
            repos = []
            for name, role in (("generator", "generates-disposable"), ("cleaner", "cleans")):
                repo = Path(tmp) / name
                (repo / COUPLINGS).parent.mkdir(parents=True)
                (repo / COUPLINGS).write_text(
                    f"{HEADER}| `{resource}` | path | c | {role} | any | |\n"
                )
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                repos.append(str(repo))
            return [v for v in index(repos)["violations"] if "no cleaner" in v["message"]]

    def test_cleaner_of_another_repo_counts_for_absolute_home_and_variable_paths(self):
        for resource in ("/var/bench", "~/bench", "$BENCH/out"):
            with self.subTest(resource=resource):
                self.assertEqual(self.missing(resource), [])

    def test_relative_path_is_not_shared(self):
        self.assertEqual(len(self.missing("build/out")), 1)


class Rebuild(unittest.TestCase):
    def setUp(self):
        for name, value in (("_index", None), ("_building", False), ("_again", False)):
            p = mock.patch.object(sequela, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        self.profile = contextvars.ContextVar("profile", default="other")
        self.seen: list = []
        self.gate = threading.Event()
        self.built = threading.Semaphore(0)

        def run(command, task_id, timeout=120):
            self.seen.append(self.profile.get())
            self.gate.wait(10)
            self.built.release()
            return sequela.MARKER + json.dumps({"violations": [], "cleaners": []})

        for name, value in (("_run", run), ("_command", lambda: "true")):
            p = mock.patch.object(sequela, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.settle)

    def settle(self):
        self.gate.set()
        for thread in threading.enumerate():
            if thread.name == "sequela-index":
                thread.join(10)

    def touch(self):
        sequela.transform_tool_result(tool_name="write_file", args={"path": COUPLINGS}, result="ok")

    def test_index_thread_sees_the_caller_context(self):
        token = self.profile.set("mine")
        self.addCleanup(self.profile.reset, token)
        self.gate.set()
        sequela.on_session_start()
        self.assertTrue(self.built.acquire(timeout=10))
        self.assertEqual(self.seen, ["mine"])

    def test_touching_couplings_rebuilds_and_changes_during_a_build_cause_one_more(self):
        self.touch()
        self.touch()
        self.touch()
        self.gate.set()
        self.assertTrue(self.built.acquire(timeout=10))
        self.assertTrue(self.built.acquire(timeout=10))
        self.assertFalse(self.built.acquire(timeout=0.5))
        self.assertEqual(len(self.seen), 2)


class MissingRepository(unittest.TestCase):
    def test_is_logged_once_across_builds(self):
        reply = sequela.MARKER + json.dumps({"violations": [], "missing": ["/gone"]})
        with (
            mock.patch.object(sequela, "_index", None),
            mock.patch.object(sequela, "_warned", set(), create=True),
            mock.patch.object(sequela, "_command", lambda: "true"),
            mock.patch.object(sequela, "_run", lambda *a, **k: reply),
            self.assertLogs(sequela.logger, "WARNING") as logs,
        ):
            for _ in range(3):
                sequela.build("")
        self.assertEqual(len([line for line in logs.output if "/gone" in line]), 1, logs.output)


class PatchText(unittest.TestCase):
    def started(self, header):
        patch = f"*** Begin Patch\n{header}\n@@\n-a\n+b\n*** End Patch"
        with (
            mock.patch.object(sequela, "_start") as start,
            mock.patch.object(sequela, "_index", None),
        ):
            sequela.transform_tool_result(
                tool_name="patch", args={"mode": "patch", "patch": patch}, result="ok"
            )
        return start.call_args_list

    def headers(self, path):
        return (
            f"*** Update File: {path}",
            f"*** Add File: {path}",
            f"*** Delete File: {path}",
            f"*** Move File: a -> {path}",
            f"*** Move File: {path} -> b",
        )

    def test_a_patch_on_couplings_rebuilds_the_index(self):
        for header in self.headers(COUPLINGS):
            with self.subTest(header=header):
                self.assertEqual(self.started(header), [mock.call(changed=True)])

    def test_a_patch_on_another_file_does_not(self):
        for header in self.headers("docs/architecture/other.md"):
            with self.subTest(header=header):
                self.assertEqual(self.started(header), [])
