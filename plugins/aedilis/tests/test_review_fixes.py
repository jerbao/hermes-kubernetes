"""Regressions of the review backlog: the background check's context and a ``~`` scratch dir."""

from __future__ import annotations

import contextvars
import subprocess
import threading
from unittest import mock

import aedilis

from .test_sweep import Home, age, put


class Context(Home):
    def test_background_check_sees_the_caller_context(self):
        profile = contextvars.ContextVar("profile", default="other")
        seen, done = [], threading.Event()

        def check(task_id):
            seen.append(profile.get())
            done.set()

        token = profile.set("mine")
        self.addCleanup(profile.reset, token)
        with (
            mock.patch.object(aedilis, "_check", check),
            mock.patch.object(aedilis, "_last_check", -1e9),
        ):
            aedilis.on_session_end(task_id="t")
            self.assertTrue(done.wait(10))
        self.assertEqual(seen, ["mine"])


class TildeScratch(Home):
    def test_stale_entry_under_a_tilde_scratch_dir_with_spaces_starts_a_sweep(self):
        entry = self.home / "my bench" / "old"
        put(entry / "f")
        age(entry / "f")
        age(entry)
        with (
            mock.patch.object(aedilis, "_scratch", lambda: ["~/my bench"]),
            mock.patch.object(aedilis, "_threshold", lambda: 101),
            mock.patch.object(aedilis, "_SWEEP", "def main(payload): pass"),
        ):
            command = aedilis._launch_command(force=False)
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30)
        self.assertIn("AEDILIS-STARTED", done.stdout)
