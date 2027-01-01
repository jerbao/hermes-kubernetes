"""The Hermes adapter: hooks registered, modes respected, nothing leaves the repo, nothing installed."""

from __future__ import annotations

import base64
import contextlib
import contextvars
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.core import client, switches  # noqa: E402
from aegis.gates import audit, evidence, research, verify
from aegis.fundamentum import audit as shared, terminal as workspace  # noqa: E402
from .test_gates import fake_ask, git_baseline  # noqa: E402


class Env(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent, prefix=".gate-")
        self.addCleanup(t.cleanup)
        self.dir = Path(os.path.realpath(t.name))
        plugin._drain_shadow()  # a shadow worker of the previous test must not write into this one's HERMES_HOME
        env = {
            k: v for k, v in os.environ.items() if k not in ("HERMES_HOME", "OPENROUTER_API_KEY")
        }
        env["HERMES_HOME"] = str(self.dir / "hermes")
        env["HOME"] = env[
            "HERMES_HOME"
        ]  # without hermes_constants, switches.home() is Path.home()/.hermes: the real kill switches
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        # without hermes_constants on sys.path, switches.home and audit._home fall back to the real ~/.hermes; pin both to the test HERMES_HOME
        for target, name in ((switches, "home"), (shared, "_home")):
            p = mock.patch.object(target, name, lambda: Path(os.environ["HERMES_HOME"]))
            p.start()
            self.addCleanup(p.stop)
        before = set(threading.enumerate())

        def settle_workers():  # LIFO: runs before the env is restored
            # a non-shadow worker (a deliberately slow model) is not in _SHADOW and writes its rec late
            plugin._drain_shadow()
            for worker in set(threading.enumerate()) - before:
                worker.join(3)

        self.addCleanup(settle_workers)
        evidence.forget_all()
        self.addCleanup(evidence.forget_all)
        plugin._PENDING.clear()
        plugin._GATE_WORKERS.clear()
        plugin._SNAPSHOT_WORKERS.clear()
        plugin._JAM.clear()
        plugin._SEARCH_COUNTS.clear()
        plugin._REMINDED.clear()
        # _MIDDLEWARE is global: a test that calls register() on a Mock leaves it set for the next one
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        p = mock.patch.object(plugin, "_WORKSPACE", None)  # this machine, even if a test registered
        p.start()
        self.addCleanup(p.stop)
        switches.configure(None)
        self.addCleanup(switches.configure, None)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        (self.repo / "m.py").write_text("x = 1\n")

    def as_origin(self, origin, fn):
        """Run ``fn`` as ``origin`` (e.g. a detached fork), in a context of its own."""
        try:
            from tools import skill_provenance
        except ImportError as e:
            self.skipTest(f"tools.skill_provenance is not importable (no Hermes checkout): {e}")

        def run():
            skill_provenance.set_current_write_origin(origin)
            return fn()

        return contextvars.copy_context().run(run)  # the origin does not leak into other tests

    def mode(self, **modes):
        for feature, value in modes.items():
            switches.set_mode(feature, value)

    def events(self, prefix):
        return list(audit.read(prefix))

    def refusals(self):
        # the shared log (<root>/audit/refusals-*.jsonl); HERMES_HOME of this test is its root
        return list(shared.read(datetime.date.min, datetime.date.max))

    def edit(self):
        return plugin.pre_tool_call(
            "write_file", {"path": str(self.repo / "m.py"), "content": "y"}, "s", "t"
        )


class Registration(unittest.TestCase):
    def setUp(self):
        # register() on a Mock: hasattr(ctx, "register_middleware") is True, so _MIDDLEWARE is set
        # globally and leaks into the next test
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)

    def test_the_seven_hooks_are_registered_and_nothing_else(self):
        seen = {}
        ctx = mock.Mock(register_hook=lambda name, fn: seen.__setitem__(name, fn))
        plugin.register(ctx)
        self.assertEqual(
            sorted(seen),
            [
                "post_compaction",
                "post_tool_call",
                "pre_llm_call",
                "pre_tool_call",
                "pre_verify",
                "subagent_start",
                "transform_llm_output",
            ],
        )

    def test_the_manifest_lists_the_same_hooks_and_a_real_entry_point(self):
        text = (ROOT / "plugin.yaml").read_text()
        for hook in (
            "pre_llm_call",
            "pre_tool_call",
            "post_tool_call",
            "subagent_start",
            "post_compaction",
            "transform_llm_output",
        ):
            self.assertIn(f"- {hook}", text)

    def test_nothing_in_the_repo_installs_itself(self):
        for path in [p for d in (ROOT, ROOT / "core", ROOT / "gates") for p in d.glob("*.py")]:
            src = path.read_text()
            for forbidden in ("plugins/jev", "shutil.copy", "os.symlink", ".hermes/plugins"):
                self.assertNotIn(forbidden, src, f"{path.name}: {forbidden}")

    def test_every_hook_name_exists_in_this_hermes_when_its_source_is_around(self):
        import importlib.util

        spec = importlib.util.find_spec("hermes_cli")
        source = (
            Path(spec.origin).parent / "plugins.py"
            if spec and spec.origin
            else Path.home() / ".hermes/.local/dev-source/hermes_cli/plugins.py"
        )
        if not source.exists():
            self.skipTest("hermes source not on this machine")
        text = source.read_text()
        for hook in (
            "pre_llm_call",
            "pre_tool_call",
            "post_tool_call",
            "subagent_start",
            "post_compaction",
        ):
            self.assertIn(f'"{hook}"', text)


class Gates(Env):
    def test_off_by_default_so_nothing_is_blocked(self):
        self.assertIsNone(self.edit())

    def test_shadow_allows_but_records_what_it_would_have_blocked(self):
        self.mode(gates="shadow")
        self.assertIsNone(self.edit())
        (line,) = self.refusals()
        self.assertEqual(
            (line["plugin"], line["ev"], line["mode"], line["reason"]),
            ("aegis", "would_block", "shadow", "uncovered"),
        )
        self.assertEqual(
            [e for e in self.events("gates") if e["ev"] in ("block", "would_block")], []
        )

    def test_on_blocks_with_the_hook_shape_and_records_it(self):
        self.mode(gates="on")
        out = plugin.pre_tool_call(
            "write_file",
            {"path": str(self.repo / "m.py"), "content": "y"},
            "s",
            "t",
            tool_call_id="call-1",
        )
        self.assertEqual(out["action"], "block")
        self.assertIn("CodeGraph", out["message"])
        (line,) = self.refusals()
        self.assertEqual(
            (line["plugin"], line["ev"], line["mode"], line["tool"], line["reason"]),
            ("aegis", "block", "on", "write_file", "uncovered"),
        )
        self.assertEqual((line["s"], line["call"]), ("s", "call-1"))
        self.assertEqual(
            [e for e in self.events("gates") if e["ev"] in ("block", "would_block")], []
        )

    def test_the_audit_line_holds_no_path_and_no_command(self):
        self.mode(gates="on")
        self.edit()
        (line,) = self.refusals()
        self.assertEqual(
            set(line),
            {
                "ts",
                "profile",
                "plugin",
                "ev",
                "mode",
                "tool",
                "reason",
                "detail",
                "s",
                "call",
                "card",
            },
        )
        self.assertNotIn(str(self.repo), json.dumps(line))

    def test_the_wrapper_registered_for_pre_tool_call_still_returns_the_block(self):
        seen = {}
        plugin.register(mock.Mock(register_hook=lambda name, fn: seen.__setitem__(name, fn)))
        # the timed wrapper, not the bare hook: the slow line is only written by the one Hermes calls
        self.assertIs(seen["pre_tool_call"], plugin._timed)
        self.mode(gates="on")
        out = seen["pre_tool_call"](
            tool_name="write_file",
            args={"path": str(self.repo / "m.py"), "content": "y"},
            session_id="s",
            turn_id="t",
            tool_call_id="c",
        )
        self.assertEqual(out["action"], "block")
        self.assertEqual([r["ev"] for r in self.refusals()], ["block"])

    def test_a_hook_that_takes_the_limit_leaves_a_slow_line(self):
        ticks = iter([100.0, 100.0 + shared.HOOK_LIMIT])
        with mock.patch.object(plugin.time, "monotonic", lambda: next(ticks)):
            self.assertIsNone(
                plugin._timed(tool_name="read_file", args={}, session_id="s", tool_call_id="c")
            )
        (line,) = self.refusals()
        self.assertEqual(
            (line["plugin"], line["ev"], line["reason"], line["tool"], line["call"]),
            ("aegis", "slow", "over_hook_limit", "read_file", "c"),
        )

    def test_a_hook_under_the_limit_leaves_nothing(self):
        ticks = iter([100.0, 100.0 + shared.HOOK_LIMIT - 0.1])
        with mock.patch.object(plugin.time, "monotonic", lambda: next(ticks)):
            plugin._timed(tool_name="read_file", args={}, session_id="s", tool_call_id="c")
        self.assertEqual(self.refusals(), [])

    def test_a_slow_hook_that_raises_still_leaves_the_slow_line_and_the_error_surfaces(self):
        ticks = iter([100.0, 200.0])
        with (
            mock.patch.object(plugin.time, "monotonic", lambda: next(ticks)),
            mock.patch.object(plugin, "pre_tool_call", side_effect=RuntimeError("x")),
        ):
            with self.assertRaises(RuntimeError):
                plugin._timed(tool_name="terminal", session_id="s")
        self.assertEqual([r["ev"] for r in self.refusals()], ["slow"])

    def test_a_ctypes_spawn_refusal_logs_ctypes_spawn_with_the_command_and_answers_with_the_sentence(
        self,
    ):
        self.mode(gates="on")
        got, stricts = {}, []

        def fake_run(args, next_call, run, check, on=True, strict=True):
            stricts.append(strict)
            got.update(check("ctypes system()", "/", True))

        with mock.patch.object(plugin.spawn, "run", fake_run):
            plugin._spawn_gate({"session_id": "s", "tool_call_id": "c", "next_call": None})
        self.assertEqual(stricts, [True])
        (line,) = self.refusals()
        self.assertEqual(
            (line["ev"], line["reason"], line["detail"], line["tool"]),
            ("block", "ctypes_spawn", "ctypes system()", "execute_code.spawn"),
        )
        self.assertEqual(
            got,
            {
                "allow": False,
                "reason": "Aegis: ctypes system() through ctypes is blocked; use subprocess.",
            },
        )

    def test_codegraph_evidence_persists_across_recent_turns_in_same_session(self):
        self.mode(gates="on")
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "m"},
            "s",
            "t1",
            "ok",
        )
        # same turn
        self.assertIsNone(self.edit())
        # subsequent turn in same session retains coverage
        self.assertIsNone(
            plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py")}, "s", "t2")
        )
        # a different session is still blocked
        self.assertEqual(
            plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py")}, "s_other", "t1")[
                "action"
            ],
            "block",
        )

    def test_an_unindexed_root_does_not_count_until_search_files_covers_it(self):
        self.mode(gates="on")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "m"},
            "s",
            "t",
            "ok",
        )
        self.assertEqual(self.edit()["action"], "block")
        plugin.post_tool_call(
            "search_files", {"path": str(self.repo), "pattern": "x"}, "s", "t", "ok"
        )
        self.assertIsNone(self.edit())

    def test_a_failed_tool_call_records_nothing(self):
        self.mode(gates="on")
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "m"},
            "s",
            "t",
            "error",
        )
        self.assertEqual(self.edit()["action"], "block")

    def test_a_subagent_inherits_the_parent_turn(self):
        self.mode(gates="on")
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call(
            "mcp__codegraph__codegraph_explore",
            {"projectPath": str(self.repo), "query": "m"},
            "parent",
            "t1",
            "ok",
        )
        plugin.subagent_start(
            parent_session_id="parent", child_session_id="child", parent_turn_id="t1"
        )
        self.assertIsNone(
            plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py")}, "child", "x")
        )

    def test_the_kill_switch_wins_over_on(self):
        self.mode(gates="on")
        marker = switches.kill_switch("gates")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertIsNone(self.edit())

    def test_a_hook_that_raises_inside_gate_blocks_it_does_not_crash(self):
        self.mode(gates="on")
        with mock.patch.object(plugin.evidence, "seen", side_effect=RuntimeError("boom")):
            self.assertEqual(self.edit()["action"], "block")


FORKS = ("background_review", "side_question", "plugin_fork:x")


class Compaction(Env):
    """An exploration lasts while the session's context holds it."""

    def setUp(self):
        super().setUp()
        self.mode(gates="on")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def explore(self, session="s", turn="t", repo=None):
        path = (repo or self.repo) / "m.py"
        plugin.post_tool_call(
            "read_file", {"path": str(path)}, session, turn, "ok", result="x = 1\n"
        )

    def verdict(self, session, turn):
        args = {"path": str(self.repo / "m.py"), "content": "y"}
        return plugin.pre_tool_call("write_file", args, session, turn)

    def assertAllowed(self, session="s", turn="t"):
        self.assertIsNone(self.verdict(session, turn))

    def assertBlocked(self, session="s", turn="t"):
        self.assertEqual((self.verdict(session, turn) or {}).get("action"), "block")

    def test_an_exploration_outlasts_many_turns_spent_reading_other_repositories(self):
        other = self.dir / "other"
        other.mkdir()
        (other / "m.py").write_text("x = 1\n")
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.explore(turn="t0")
        for i in range(1, 30):
            self.explore(turn=f"t{i}", repo=other)
        self.assertAllowed(turn="t30")

    def test_the_same_edit_is_refused_after_a_compaction_until_explored_again(self):
        self.assertBlocked()
        self.explore()
        self.assertAllowed()
        plugin.post_compaction(session_id="s", old_session_id="", kind="summarize")
        self.assertBlocked()
        self.explore(turn="t2")
        self.assertAllowed(turn="t2")

    def test_both_session_ids_forget_and_no_other_session_does(self):
        for session in ("new", "old", "bystander"):
            self.explore(session)
        plugin.post_compaction(session_id="new", old_session_id="old", kind="summarize")
        self.assertBlocked("new")
        self.assertBlocked("old")
        self.assertAllowed("bystander")

    def test_pruning_tool_results_forgets_too(self):
        self.explore()
        plugin.post_compaction(session_id="s", old_session_id="", kind="prune_tool_results")
        self.assertBlocked()

    def test_empty_session_ids_forget_nothing(self):
        self.explore()
        plugin.post_compaction(session_id="", old_session_id="", kind="summarize")
        plugin.post_compaction()
        self.assertAllowed()

    def spawn_after_exploring(self):
        self.explore("parent", "t1")
        plugin.subagent_start(
            parent_session_id="parent", child_session_id="child", parent_turn_id="t1"
        )

    def test_compacting_the_parent_takes_nothing_from_the_child(self):
        self.spawn_after_exploring()
        plugin.post_compaction(session_id="parent", kind="summarize")
        self.assertBlocked("parent")
        self.assertAllowed("child")

    def test_compacting_the_child_takes_nothing_from_the_parent(self):
        self.spawn_after_exploring()
        plugin.post_compaction(session_id="child", kind="summarize")
        self.assertBlocked("child")
        self.assertAllowed("parent")

    def test_what_either_side_looks_at_after_the_spawn_stays_on_that_side(self):
        self.spawn_after_exploring()
        # same parent turn as the spawn: a shared set would leak this to the child
        evidence.record("parent", "t1", "codegraph", str(self.dir / "later"))
        evidence.record("child", "c1", "codegraph", str(self.dir / "mine"))
        later, mine = str(self.dir / "later" / "m.py"), str(self.dir / "mine" / "m.py")
        self.assertFalse(evidence.covers(evidence.seen("child"), "codegraph", later))
        self.assertFalse(evidence.covers(evidence.seen("parent"), "codegraph", mine))

    def explore_as(self, origin, session, turn="t"):
        self.as_origin(origin, lambda: self.explore(session, turn))

    def test_what_a_detached_fork_reads_does_not_release_the_parent(self):
        for origin in ("background_review", "side_question", "plugin_fork:x"):
            with self.subTest(origin=origin):
                self.explore_as(origin, origin)
                self.assertBlocked(origin)

    def test_what_a_regular_agent_reads_releases_its_edit(self):
        for origin in ("assistant_tool", "foreground"):
            with self.subTest(origin=origin):
                self.explore_as(origin, origin)
                self.assertAllowed(origin)

    def test_a_detached_fork_edits_what_it_explored_in_the_same_turn(self):
        for origin in FORKS:
            with self.subTest(origin=origin):

                def explore_and_edit():
                    self.assertBlocked(origin)
                    self.explore(origin)
                    self.assertAllowed(origin)

                self.as_origin(origin, explore_and_edit)

    def test_what_only_a_fork_read_releases_no_turn_of_the_parent(self):
        self.explore_as("background_review", "s", "fork")
        self.assertBlocked(turn="fork")
        self.assertBlocked(turn="t2")

    def test_a_fork_edits_what_its_parent_explored(self):
        self.explore()
        for origin in FORKS:
            with self.subTest(origin=origin):
                self.as_origin(origin, lambda: self.assertAllowed(turn=origin))

    def test_a_fork_does_not_use_what_another_fork_read(self):
        self.explore_as("background_review", "s", "f1")
        self.as_origin("background_review", lambda: self.assertAllowed(turn="f1"))
        self.as_origin("side_question", lambda: self.assertBlocked(turn="f2"))

    def test_a_compaction_forgets_even_with_a_fork_origin_in_the_context(self):
        for origin in FORKS:
            with self.subTest(origin=origin):
                self.explore()
                self.assertAllowed()
                self.as_origin(origin, lambda: plugin.post_compaction("s", "s", kind="summarize"))
                self.assertBlocked()

    def spawn_check(self, turn):
        """The check execute_code hands to the spawn gate for a script of session "s"."""
        with mock.patch.object(plugin.spawn, "run") as run:
            plugin._spawn_gate({"session_id": "s", "turn_id": turn, "next_call": None})
        return run.call_args.args[3]

    def test_the_spawn_check_keeps_the_origin_it_was_created_in(self):
        self.explore_as("background_review", "s", "f1")
        in_fork = self.as_origin("background_review", lambda: self.spawn_check("f1"))
        outside = self.spawn_check("f1")

        def write(check):
            return check("sed -i s/1/2/ m.py", str(self.repo))["allow"]

        # an empty context, as in a thread that did not copy the fork's
        self.assertTrue(contextvars.Context().run(write, in_fork))
        self.assertFalse(self.as_origin("background_review", lambda: write(outside)))


class GateStall(Env):
    """The gate check runs in a worker: a hung terminal must not hold the turn forever."""

    def setUp(self):
        super().setUp()
        # cleanups run last-in first-out: after each test released its own threads
        for state in (
            plugin._GATE_WORKERS,
            plugin._SNAPSHOT_WORKERS,
            plugin._JAM,
            plugin._PENDING,
            plugin._CHECKS,
        ):
            state.clear()
            self.addCleanup(state.clear)

    def test_a_stuck_check_refuses_the_call_and_records_a_stall(self):
        # Covers: the check does not answer in time; the call is refused and the audit marks 'stalled'.
        # Breaks: a pre_tool_call that hangs the turn (or Hermes) waiting for the check.
        self.mode(gates="on")
        release = threading.Event()
        entered = threading.Event()
        workers = []

        def cleanup():
            release.set()
            for worker in workers:
                worker.join(5)

        self.addCleanup(cleanup)

        def stuck(*_a, **_k):
            entered.set()
            release.wait(30)  # the check never ends: bounded, so a broken wait cannot hang the test
            return plugin.gate.ALLOW

        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin.gate, "check", side_effect=stuck),
        ):
            started = time.monotonic()
            out = self.edit()
            elapsed = time.monotonic() - started
            self.assertTrue(entered.wait(5), "the worker never reached the check")
        workers.extend(plugin._GATE_WORKERS)
        self.assertEqual(out, {"action": "block", "message": plugin.STALLED})
        # The check was still running when the hook gave up: it did not wait for the verdict.
        self.assertTrue(workers and workers[0].is_alive(), "the hook waited for the stuck check")
        self.assertLess(elapsed, 20.0)  # nowhere near the 30 s Hermes allows the hook
        events = self.events("gates")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ev"], "stalled")
        self.assertEqual(set(events[0]), {"ev", "tool", "s", "t"})
        self.assertEqual(
            (events[0]["tool"], events[0]["s"], events[0]["t"]), ("write_file", "s", "t")
        )

    def hold(self, result):
        """A stand-in that hangs until cleanup, then answers ``result``."""
        release, entered = threading.Event(), threading.Event()

        def cleanup():
            release.set()
            for worker in plugin._GATE_WORKERS:
                worker.join(5)

        self.addCleanup(cleanup)

        def stuck(*_a, **_k):
            entered.set()
            release.wait(30)
            return result

        return stuck, entered, release

    def command(self):
        return plugin.pre_tool_call(
            "terminal", {"command": "true", "workdir": str(self.repo)}, "s", "t"
        )

    def stalls(self):
        return [e["ev"] for e in self.events("gates") if e["ev"] == "stalled"]

    def test_shadow_gates_let_a_stuck_check_through(self):
        self.mode(gates="shadow")
        stuck, entered, _ = self.hold(plugin.gate.ALLOW)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin.gate, "check", side_effect=stuck),
        ):
            self.assertIsNone(self.edit())
            self.assertTrue(entered.wait(5), "the worker never reached the check")
        self.assertEqual(self.stalls(), ["stalled"])
        self.assertEqual(self.refusals(), [])

    def test_gates_off_lets_a_stuck_snapshot_through(self):
        self.mode(gates="off", verify="on")
        stuck, entered, _ = self.hold(None)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 1.0),
            mock.patch.object(plugin.verify, "snapshot", side_effect=stuck),
        ):
            self.assertIsNone(self.command())
            self.assertTrue(entered.is_set(), "the worker never reached the snapshot")
        self.assertEqual(self.refusals(), [])

    def test_an_allowed_command_passes_when_only_the_snapshot_is_stuck(self):
        self.mode(gates="on", verify="on")
        stuck, entered, _ = self.hold(None)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 1.0),
            mock.patch.object(plugin.gate, "check", return_value=plugin.gate.ALLOW),
            mock.patch.object(plugin.verify, "snapshot", side_effect=stuck),
        ):
            self.assertIsNone(self.command())
            self.assertTrue(entered.is_set(), "the worker never reached the snapshot")
        self.assertEqual(self.stalls(), ["stalled"])
        self.assertEqual(self.refusals(), [])

    def test_a_refusal_verdict_after_the_deadline_finds_the_call_already_refused(self):
        self.mode(gates="on")
        stuck, entered, release = self.hold(plugin.gate.Verdict(False, "late", "uncovered"))
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin.gate, "check", side_effect=stuck),
        ):
            out = self.edit()
            self.assertTrue(entered.wait(5), "the worker never reached the check")
            release.set()
            for worker in plugin._GATE_WORKERS:
                worker.join(5)
        self.assertEqual(out, {"action": "block", "message": plugin.STALLED})

    def test_a_refusal_by_deadline_is_recorded_as_stalled(self):
        self.mode(gates="on")
        stuck, _, _ = self.hold(plugin.gate.ALLOW)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin.gate, "check", side_effect=stuck),
        ):
            plugin.pre_tool_call(
                "write_file",
                {"path": str(self.repo / "m.py"), "content": "y"},
                "s",
                "t",
                tool_call_id="c1",
            )
        lines = self.refusals()
        self.assertEqual(len(lines), 1)
        self.assertEqual(
            {k: lines[0][k] for k in ("plugin", "ev", "tool", "reason", "mode", "s", "call")},
            {
                "plugin": "aegis",
                "ev": "block",
                "tool": "write_file",
                "reason": "stalled",
                "mode": "on",
                "s": "s",
                "call": "c1",
            },
        )

    def late_refusal(self, mode):
        """A check held past the deadline that then refuses; returns the answer once the worker ended."""
        self.mode(gates=mode)
        stuck, entered, release = self.hold(plugin.gate.Verdict(False, "late", "uncovered"))
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin.gate, "check", side_effect=stuck),
        ):
            out = self.edit()
            self.assertTrue(entered.wait(5), "the worker never reached the check")
            (worker,) = plugin._GATE_WORKERS
            self.assertTrue(worker.is_alive(), "the hook waited for the stuck check")
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "the worker never finished")
        return out

    def test_a_late_refusal_is_not_recorded_twice(self):
        self.assertEqual(self.late_refusal("on"), {"action": "block", "message": plugin.STALLED})
        self.assertEqual([(r["ev"], r["reason"]) for r in self.refusals()], [("block", "stalled")])

    def test_shadow_records_a_refusal_that_arrives_after_the_deadline(self):
        self.assertIsNone(self.late_refusal("shadow"))
        self.assertEqual(
            [(r["ev"], r["reason"]) for r in self.refusals()], [("would_block", "uncovered")]
        )

    def test_the_stall_message_asks_to_split_and_not_to_retry(self):
        self.assertIn("split the command", plugin.STALLED)
        self.assertNotIn("retry", plugin.STALLED.lower())

    def test_a_normal_check_still_blocks_through_the_gate_worker(self):
        # Covers: the check that answers in time still blocks, now inside the new thread.
        # Breaks: a new path that returns the wrong answer (or lets it pass) in the thread.
        # The deadline is generous: the real check runs git and the machine is loaded.
        self.mode(gates="on")
        real = plugin.gate.check
        where = []

        def spy(*a, **k):
            where.append(threading.current_thread())
            return real(*a, **k)

        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 15.0),
            mock.patch.object(plugin.gate, "check", side_effect=spy),
        ):
            out = self.edit()
        self.assertEqual(out["action"], "block")
        self.assertTrue(where)
        self.assertIsNot(where[0], threading.current_thread())

    def test_an_exception_in_the_gate_worker_reaches_the_caller(self):
        # Covers: an exception in the check keeps propagating as before, and does not become 'stalled'.
        # Breaks: the thread swallowing the exception and returning a silent block/None.
        self.mode(gates="on")
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 10.0),
            mock.patch.object(plugin.gate, "check", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaises(RuntimeError):
                self.edit()
        self.assertEqual(self.events("gates"), [])

    def jam(self):
        """Fill every slot with a hung check; ``release`` frees them all."""
        release = threading.Event()
        stuck = [
            threading.Thread(target=release.wait, args=(30,), daemon=True)
            for _ in range(plugin.MAX_STUCK_GATES)
        ]

        def cleanup():
            release.set()
            for worker in stuck:
                worker.join(5)

        self.addCleanup(cleanup)
        for worker in stuck:
            worker.start()
        plugin._GATE_WORKERS[:] = stuck
        return stuck, release

    def test_three_stuck_gate_workers_stop_the_next_check(self):
        # Covers: with every slot taken until the deadline the next call is refused, unchecked.
        # Breaks: a call passing without a check, or a new worker on top of the full table.
        self.mode(gates="on")
        self.jam()
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin.gate, "check") as check,
        ):
            out = self.edit()
        self.assertEqual(out, {"action": "block", "message": plugin.BUSY})
        check.assert_not_called()
        events = self.events("gates")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ev"], "stalled")
        self.assertEqual(events[0]["tool"], "write_file")
        self.assertEqual([(r["ev"], r["reason"]) for r in self.refusals()], [("block", "busy")])

    def edit_while_a_slot_opens(self, verdict):
        """The slots are freed only after the hook was turned away once."""
        self.mode(gates="on")
        stuck, release = self.jam()
        real = plugin._start_gate
        turned_away = []

        def start(worker):
            started = real(worker)
            if not started:
                turned_away.append(worker)
                release.set()
                for held in stuck:
                    held.join(5)
            return started

        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 15.0),
            mock.patch.object(plugin, "_start_gate", side_effect=start),
            mock.patch.object(plugin.gate, "check", return_value=verdict) as check,
        ):
            out = self.edit()
        self.assertEqual(len(turned_away), 1)
        check.assert_called_once()
        self.assertEqual(self.stalls(), [])
        return out

    def test_a_slot_that_opens_during_the_wait_lets_an_allowed_call_through(self):
        self.assertIsNone(self.edit_while_a_slot_opens(plugin.gate.ALLOW))
        self.assertEqual(self.refusals(), [])

    def test_a_slot_that_opens_during_the_wait_gives_the_real_refusal(self):
        verdict = plugin.gate.Verdict(False, "no", "uncovered")
        self.assertEqual(self.edit_while_a_slot_opens(verdict), verdict.as_hook())
        self.assertEqual(
            [(r["ev"], r["reason"]) for r in self.refusals()], [("block", "uncovered")]
        )

    def test_the_wait_for_a_slot_and_the_check_share_one_deadline(self):
        # A fake clock spends all but 0.2 s of the deadline waiting for the slot.
        self.mode(gates="on")
        stuck, release = self.jam()
        check_stuck, entered, _ = self.hold(plugin.gate.ALLOW)
        now = [0.0]

        def sleep(_seconds):
            now[0] = 29.8
            release.set()
            for held in stuck:
                held.join(5)

        clock = mock.Mock(monotonic=lambda: now[0], sleep=sleep)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 30.0),
            mock.patch.object(plugin, "time", clock),
            mock.patch.object(plugin.gate, "check", side_effect=check_stuck),
        ):
            started = time.monotonic()
            out = self.edit()
            elapsed = time.monotonic() - started
        self.assertTrue(entered.wait(5), "the worker never reached the check")
        self.assertEqual(out, {"action": "block", "message": plugin.BUSY})
        self.assertEqual([r["reason"] for r in self.refusals()], ["busy"])
        self.assertLess(elapsed, 15.0)  # a second full deadline would be 30 s

    def test_a_call_the_gate_does_not_look_at_never_waits_for_a_slot(self):
        self.mode(gates="on")
        stuck, _ = self.jam()
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin, "_start_gate", wraps=plugin._start_gate) as start,
        ):
            for tool, args in (
                ("read_file", {"path": str(self.repo / "m.py")}),
                ("process_manage", {"action": "poll", "session_id": "p"}),
            ):
                with self.subTest(tool=tool):
                    self.assertIsNone(plugin.pre_tool_call(tool, args, "s", "t"))
        start.assert_not_called()
        self.assertEqual(plugin._GATE_WORKERS, stuck)
        self.assertEqual(self.events("gates"), [])
        self.assertEqual(self.refusals(), [])

    def command_with_full_slots(self):
        self.jam()
        clock = mock.Mock(wraps=time)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin, "time", clock),
            mock.patch.object(plugin.gate, "check") as check,
            mock.patch.object(plugin.verify, "snapshot") as snapshot,
        ):
            self.assertIsNone(self.command())
        clock.sleep.assert_not_called()
        check.assert_not_called()
        snapshot.assert_not_called()
        self.assertEqual(self.refusals(), [])

    def test_shadow_gates_do_not_wait_for_a_slot(self):
        self.mode(gates="shadow")
        self.command_with_full_slots()

    def test_a_snapshot_alone_does_not_wait_for_a_slot(self):
        self.mode(gates="off", verify="on")
        self.command_with_full_slots()

    def test_simultaneous_calls_all_get_a_verdict_within_the_limit(self):
        self.mode(gates="on")
        calls = 8
        verdict = plugin.gate.Verdict(False, "no", "uncovered")
        lock, go = threading.Lock(), threading.Event()
        running, peak, entered, turned_away = [0], [0], [0], set()

        def settle():  # under lock: every call is either in the check or waiting for a slot
            if entered[0] + len(turned_away) >= calls:
                go.set()

        def check(*_a, **_k):
            with lock:
                running[0] += 1
                entered[0] += 1
                peak[0] = max(peak[0], running[0])
                settle()
            go.wait(10)
            with lock:
                running[0] -= 1
            return verdict

        real = plugin._start_gate

        def start(worker):
            started = real(worker)
            if not started:
                with lock:
                    turned_away.add(worker)
                    settle()
            return started

        out = [None] * calls

        def call(i):
            out[i] = self.edit()

        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 15.0),
            mock.patch.object(plugin, "_start_gate", side_effect=start),
            mock.patch.object(plugin.gate, "check", side_effect=check),
        ):
            threads = [threading.Thread(target=call, args=(i,)) for i in range(calls)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(out, [verdict.as_hook()] * calls)
        self.assertEqual(peak[0], plugin.MAX_STUCK_GATES)
        self.assertEqual(self.stalls(), [])
        self.assertEqual([r["reason"] for r in self.refusals()], ["uncovered"] * calls)

    def test_a_refusal_the_worker_recorded_at_the_deadline_is_not_recorded_again(self):
        # The other order (the hook records first) is test_a_late_refusal_is_not_recorded_twice.
        self.mode(gates="on")
        written, release = threading.Event(), threading.Event()
        record, start = plugin.refusals.refusal, plugin._start_gate
        hook = threading.current_thread()

        def refusal(*a, **k):
            record(*a, **k)
            if threading.current_thread() is not hook:
                written.set()
                release.wait(30)  # recorded, but the verdict has not reached the hook

        def start_then_wait(worker):
            started = start(worker)
            self.assertTrue(written.wait(10), "the worker never recorded")
            return started

        verdict = plugin.gate.Verdict(False, "no", "uncovered")
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            mock.patch.object(plugin, "_start_gate", side_effect=start_then_wait),
            mock.patch.object(plugin.refusals, "refusal", side_effect=refusal),
            mock.patch.object(plugin.gate, "check", return_value=verdict),
        ):
            try:
                out = self.edit()
            finally:
                release.set()
                for worker in plugin._GATE_WORKERS:
                    worker.join(5)
        self.assertEqual(out, {"action": "block", "message": plugin.STALLED})
        self.assertEqual(
            [(r["ev"], r["reason"]) for r in self.refusals()], [("block", "uncovered")]
        )

    def stuck_snapshots(self):
        """MAX_STUCK_GATES allowed commands left hanging in the snapshot for `verify`."""
        self.mode(gates="on", verify="on")
        release, entered = threading.Event(), threading.Semaphore(0)

        def stuck(*_a, **_k):
            entered.release()
            release.wait(30)

        p = mock.patch.object(plugin.verify, "snapshot", side_effect=stuck)
        snapshot = p.start()
        self.addCleanup(p.stop)
        self.addCleanup(release.set)  # LIFO: released before the mock goes away
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.5),
            mock.patch.object(plugin.gate, "check", return_value=plugin.gate.ALLOW),
        ):
            for _ in range(plugin.MAX_STUCK_GATES):
                self.assertIsNone(self.command())
                self.assertTrue(entered.acquire(timeout=5), "the snapshot was never reached")
        return snapshot

    def test_stuck_snapshots_do_not_hold_the_slots_of_the_checks(self):
        self.stuck_snapshots()
        verdict = plugin.gate.Verdict(False, "no", "uncovered")
        clock = mock.Mock(wraps=time)
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 5.0),
            mock.patch.object(plugin, "time", clock),
            mock.patch.object(plugin.gate, "check", return_value=verdict) as check,
        ):
            out = plugin.pre_tool_call(
                "write_file", {"path": str(self.repo / "m.py"), "content": "y"}, "other", "t"
            )
        self.assertEqual(out, verdict.as_hook())
        check.assert_called_once()
        clock.sleep.assert_not_called()

    def test_past_the_snapshot_limit_an_allowed_command_passes_without_a_snapshot(self):
        snapshot = self.stuck_snapshots()
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 5.0),
            mock.patch.object(plugin.gate, "check", return_value=plugin.gate.ALLOW),
        ):
            started = time.monotonic()
            self.assertIsNone(self.command())
            elapsed = time.monotonic() - started
        self.assertEqual(snapshot.call_count, plugin.MAX_STUCK_GATES)
        self.assertLess(elapsed, 4.0)
        self.assertEqual([w for w in plugin._GATE_WORKERS if w.is_alive()], [])

    def hung(self, start=True):
        """A hung check of its own, to take or end one slot at a time."""
        release = threading.Event()
        worker = threading.Thread(target=release.wait, args=(30,), daemon=True)
        self.addCleanup(lambda: worker.ident and worker.join(5))
        self.addCleanup(release.set)
        if start:
            worker.start()
        return worker, release

    def fill_slots(self):
        slots = [self.hung() for _ in range(plugin.MAX_STUCK_GATES)]
        plugin._GATE_WORKERS[:] = [worker for worker, _ in slots]
        return slots

    def end(self, slot):
        worker, release = slot
        release.set()
        worker.join(5)

    def edit_with_clock(self, on_sleep=None, on_next_look=None):
        """An edit on a fake clock, each look for a slot spending the whole deadline.

        Returns the answer, how many times it slept and how many times it was checked.
        """
        now, after_sleep = [0.0], []

        def sleep(_seconds):
            now[0] += 100.0
            if on_sleep:
                on_sleep()
            if on_next_look:
                after_sleep.append(on_next_look)

        def monotonic():  # the first read after a sleep is the loop's look at the deadline
            if after_sleep:
                after_sleep.pop()()
            return now[0]

        clock = mock.Mock(monotonic=monotonic, sleep=mock.Mock(side_effect=sleep))
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 30.0),
            mock.patch.object(plugin, "time", clock),
            mock.patch.object(plugin.gate, "check", return_value=plugin.gate.ALLOW) as check,
        ):
            out = self.edit()
        return out, clock.sleep.call_count, check.call_count

    def test_after_a_whole_wait_on_the_same_checks_the_next_calls_are_refused_at_once(self):
        self.mode(gates="on")
        slots = self.fill_slots()
        busy = {"action": "block", "message": plugin.BUSY}
        self.assertEqual(self.edit_with_clock(), (busy, 1, 0))
        for _ in range(2):
            self.assertEqual(self.edit_with_clock(), (busy, 0, 0))
        self.assertEqual([r["reason"] for r in self.refusals()], ["busy"] * 3)
        self.end(slots[0])
        self.assertEqual(self.edit_with_clock(), (None, 0, 1))
        # every slot is taken again, but by other checks: the old jam says nothing about these
        plugin._start_gate(self.hung(start=False)[0])
        self.assertEqual(self.edit_with_clock(lambda: self.end(slots[1])), (None, 1, 1))

    def test_a_queue_that_moved_during_the_wait_does_not_refuse_the_next_call_at_once(self):
        self.mode(gates="on")
        slots = self.fill_slots()
        newcomer, _ = self.hung()

        def move():  # one check ends and another call takes its slot
            self.end(slots[0])
            plugin._GATE_WORKERS[0] = newcomer

        busy = {"action": "block", "message": plugin.BUSY}
        self.assertEqual(self.edit_with_clock(move), (busy, 1, 0))
        self.assertEqual(self.edit_with_clock(lambda: self.end(slots[1])), (None, 1, 1))

    def test_a_wait_on_a_moved_queue_keeps_the_jam_another_call_recorded(self):
        self.mode(gates="on")
        slots = self.fill_slots()
        newcomer, _ = self.hung()

        def move():
            self.end(slots[0])
            plugin._GATE_WORKERS[0] = newcomer

        def record():  # another call, on another thread, outlasted a whole wait on the new checks
            plugin._JAM[:] = plugin._GATE_WORKERS

        busy = {"action": "block", "message": plugin.BUSY}
        self.assertEqual(self.edit_with_clock(move, record), (busy, 1, 0))
        self.assertEqual(self.edit_with_clock(), (busy, 0, 0))

    def test_with_no_slot_taken_and_no_jam_every_call_is_checked(self):
        self.mode(gates="on")
        self.assertEqual(
            (plugin._GATE_WORKERS, plugin._SNAPSHOT_WORKERS, plugin._JAM), ([], [], [])
        )
        for _ in range(2):
            self.assertEqual(self.edit_with_clock(), (None, 0, 1))

    def test_a_tracked_source_swapped_for_a_link_to_a_device_is_a_change(self):
        git_baseline(self.repo)
        path = self.repo / "m.py"
        before = verify.snapshot(str(self.repo))
        path.unlink()
        path.symlink_to("/dev/null")
        after = verify.snapshot(str(self.repo), track=before)
        self.assertEqual(verify.changed(before, after), [str(path)])

    def fill_snapshot_slots(self):
        plugin._SNAPSHOT_WORKERS[:] = [self.hung()[0] for _ in range(plugin.MAX_STUCK_GATES)]

    def test_past_the_snapshot_limit_the_check_still_counts_for_the_repo_it_ran_in(self):
        other = self.dir / "other"
        (other / "sub").mkdir(parents=True)
        (other / "sub" / "m.py").write_text("x = 1\n")
        git_baseline(self.repo)
        git_baseline(other)
        self.mode(verify="on")
        here = workspace.LocalWorkspace(str(self.repo))  # the session sits in the first repo
        self.fill_snapshot_slots()
        for command in ("pytest", "cd sub && pytest"):
            with (
                self.subTest(command=command),
                mock.patch.object(plugin, "_WORKSPACE", lambda _task: here),
            ):
                plugin._CHECKS["s"] = {str(self.repo): True, str(other): True}
                args = {"command": command, "workdir": str(other)}
                self.assertIsNone(plugin.pre_tool_call("terminal", args, "s", "t"))
                plugin.post_tool_call("terminal", args, "s", "t", "ok")
                self.assertEqual(plugin._CHECKS["s"], {str(self.repo): True, str(other): False})

    def skipped_snapshots(self):
        return [e for e in self.events("verify") if e["ev"] == "snapshot_skipped"]

    def test_each_command_past_the_snapshot_limit_leaves_one_skipped_line(self):
        self.mode(verify="on")
        self.fill_snapshot_slots()
        for n in (1, 2):
            self.assertIsNone(self.command())
            self.assertEqual(
                self.skipped_snapshots(), [{"ev": "snapshot_skipped", "s": "s", "t": "t"}] * n
            )

    def test_with_a_free_snapshot_slot_nothing_is_marked_skipped(self):
        self.mode(verify="on")
        self.fill_snapshot_slots()
        plugin._SNAPSHOT_WORKERS.pop()
        self.assertIsNone(self.command())
        self.assertEqual(self.skipped_snapshots(), [])

    def test_past_the_snapshot_limit_the_worker_never_reaches_for_the_terminal(self):
        self.mode(gates="on", verify="on")
        self.fill_snapshot_slots()
        release = threading.Event()
        self.addCleanup(release.set)
        host = mock.Mock(side_effect=lambda _task: release.wait(30))  # space.get() hangs
        before = set(threading.enumerate())
        with (
            mock.patch.object(plugin, "GATE_WAIT_SECONDS", 2.0),
            mock.patch.object(plugin, "_WORKSPACE", host),
            mock.patch.object(plugin.gate, "check", return_value=plugin.gate.ALLOW),
        ):
            for _ in range(plugin.MAX_STUCK_GATES + 1):
                self.assertIsNone(self.command())
        host.assert_not_called()
        self.assertEqual([w for w in set(threading.enumerate()) - before if w.is_alive()], [])
        self.assertEqual(self.stalls(), [])
        self.assertEqual(plugin._PENDING, {})

    def test_past_the_snapshot_limit_only_a_call_that_can_write_is_marked_skipped(self):
        self.mode(verify="on")
        self.fill_snapshot_slots()
        line = {"ev": "snapshot_skipped", "s": "s", "t": "t"}
        for action, lines in (("diff", 0), ("apply", 1)):
            with self.subTest(action=action):
                args = {"action": action, "id": "a"}
                self.assertIsNone(plugin.pre_tool_call("agent_integrate", args, "s", "t"))
                self.assertEqual(self.skipped_snapshots(), [line] * lines)
        self.assertIsNone(self.command())
        self.assertEqual(self.skipped_snapshots(), [line] * 2)

    def stale_pair(self):
        """The session's repo and another one; returns the other and a factory sitting in the first."""
        other = self.dir / "other"
        other.mkdir()
        (other / "m.py").write_text("x = 1\n")
        git_baseline(self.repo)
        git_baseline(other)
        here = workspace.LocalWorkspace(str(self.repo))
        return other, mock.patch.object(plugin, "_WORKSPACE", lambda _task: here)

    def assert_only_the_other_is_fresh(self, other, args, during_pre):
        plugin._CHECKS["s"] = {str(self.repo): True, str(other): True}
        with during_pre:
            self.assertIsNone(plugin.pre_tool_call("terminal", args, "s", "t", tool_call_id="c"))
        self.assertNotIn(("s", "t", "c"), plugin._PENDING)
        plugin.post_tool_call("terminal", args, "s", "t", "ok", tool_call_id="c")
        self.assertEqual(plugin._CHECKS["s"], {str(self.repo): True, str(other): False})

    def test_a_snapshot_that_outlasts_the_call_still_counts_the_check_in_its_workdir(self):
        other, here = self.stale_pair()
        self.mode(verify="on")
        for workdir in (str(other), "../other"):
            release, workers = threading.Event(), []
            self.addCleanup(release.set)

            def stuck(*_a, **_k):
                workers.append(threading.current_thread())
                release.wait(30)

            with (
                self.subTest(workdir=workdir),
                here,
                mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2),
            ):
                try:
                    self.assert_only_the_other_is_fresh(
                        other,
                        {"command": "pytest", "workdir": workdir},
                        mock.patch.object(plugin.verify, "snapshot", side_effect=stuck),
                    )
                finally:
                    release.set()
                    for worker in workers:
                        worker.join(5)
                    plugin._PENDING.clear()  # the late worker writes its entry after the post

    def test_with_every_check_slot_taken_the_check_still_counts_in_its_workdir(self):
        other, here = self.stale_pair()
        self.jam()
        for gates in ("shadow", "off"):
            self.mode(gates=gates, verify="on")
            for workdir in (str(other), "../other"):
                with self.subTest(gates=gates, workdir=workdir), here:
                    self.assert_only_the_other_is_fresh(
                        other,
                        {"command": "pytest", "workdir": workdir},
                        contextlib.nullcontext(),
                    )

    def assert_only_the_edited_repo_is_stale(self, other, args, edited):
        plugin._CHECKS["s"] = {str(self.repo): False, str(other): False}
        self.assertIsNone(plugin.pre_tool_call("terminal", args, "s", "t", tool_call_id="c"))
        self.assertNotIn(("s", "t", "c"), plugin._PENDING)
        plugin.post_tool_call("terminal", args, "s", "t", "ok", tool_call_id="c")
        self.assertEqual(plugin._CHECKS["s"], {str(r): r == edited for r in (self.repo, other)})

    def explore(self, *repos):
        for repo in repos:  # lets gates "on" allow the edit
            evidence.record("s", "t", "codegraph", str(repo))

    def test_past_the_snapshot_limit_a_relative_edit_marks_the_session_repo_stale(self):
        other, here = self.stale_pair()
        self.explore(self.repo)
        self.fill_snapshot_slots()
        for gates in ("off", "shadow", "on"):
            self.mode(gates=gates, verify="on")
            with self.subTest(gates=gates), here:
                self.assert_only_the_edited_repo_is_stale(
                    other, {"command": "sed -i s/1/1/ m.py"}, self.repo
                )

    def test_past_the_snapshot_limit_an_edit_marks_the_repo_of_its_workdir_or_cd(self):
        other, here = self.stale_pair()
        self.explore(self.repo, other)
        self.fill_snapshot_slots()
        sed = "sed -i s/1/1/ m.py"
        for gates in ("off", "shadow", "on"):
            self.mode(gates=gates, verify="on")
            for args in (
                {"command": sed, "workdir": str(other)},
                {"command": sed, "workdir": "../other"},
                {"command": f"cd ../other && {sed}"},
            ):
                with self.subTest(gates=gates, args=args), here:
                    self.assert_only_the_edited_repo_is_stale(other, args, other)

    def test_with_every_check_slot_taken_a_relative_edit_marks_the_session_repo_stale(self):
        other, here = self.stale_pair()
        self.jam()
        for gates in ("off", "shadow"):
            self.mode(gates=gates, verify="on")
            with self.subTest(gates=gates), here:
                self.assert_only_the_edited_repo_is_stale(
                    other, {"command": "sed -i s/1/1/ m.py"}, self.repo
                )

    def test_without_a_snapshot_a_command_with_nothing_to_note_never_reaches_the_terminal(self):
        self.mode(verify="on")
        host = mock.Mock(return_value=workspace.LocalWorkspace(str(self.repo)))
        with mock.patch.object(plugin, "_WORKSPACE", host):
            plugin.post_tool_call("terminal", {"command": "ls"}, "s", "t", "ok")
        host.assert_not_called()

    def test_without_a_snapshot_the_folder_is_read_once_after_a_reading_with_no_cwd(self):
        other, here = self.stale_pair()
        self.mode(verify="on")
        args = {"command": "sed -i s/1/1/ m.py", "workdir": str(other)}
        with here, mock.patch.object(plugin.shell, "parse", wraps=plugin.shell.parse) as parse:
            plugin.post_tool_call("terminal", args, "s", "t", "ok")
        self.assertEqual([c.args[1] for c in parse.call_args_list], [None, str(other)])

    def test_without_a_snapshot_an_unresolved_write_to_no_source_changes_no_mark(self):
        other, _ = self.stale_pair()
        self.mode(verify="on")
        here = workspace.LocalWorkspace(str(self.repo))
        marks = {str(self.repo): False, str(other): True}
        plugin._CHECKS["s"] = dict(marks)
        with (
            mock.patch.object(plugin, "_WORKSPACE", lambda _task: here),
            mock.patch.object(here, "inspect", wraps=here.inspect) as inspect,
        ):
            args = {"command": "sed -i s/1/1/ README.md"}
            plugin.post_tool_call("terminal", args, "s", "t", "ok")
        inspect.assert_not_called()
        self.assertEqual(plugin._CHECKS["s"], marks)

    def test_edits_in_one_folder_send_it_to_the_probe_once(self):
        other, _ = self.stale_pair()
        (other / "n.py").write_text("x = 1\n")
        self.mode(gates="off", verify="on")
        here = workspace.LocalWorkspace(str(self.repo))
        args = {"command": "sed -i s/1/2/ m.py n.py", "workdir": str(other)}
        for entry in (True, False):
            with (
                self.subTest(entry=entry),
                mock.patch.object(plugin, "_WORKSPACE", lambda _task: here),
                mock.patch.object(here, "inspect", wraps=here.inspect) as inspect,
            ):
                plugin._CHECKS["s"] = {str(other): False}
                if entry:
                    plugin.pre_tool_call("terminal", args, "s", "t", tool_call_id="c")
                self.assertEqual(("s", "t", "c") in plugin._PENDING, entry)
                inspect.reset_mock()
                plugin.post_tool_call("terminal", args, "s", "t", "ok", tool_call_id="c")
                sent = [c.args[0] for c in inspect.call_args_list]
                self.assertEqual([q["repos"] for q in sent if q.get("repos")], [[str(other)]])
                self.assertEqual(plugin._CHECKS["s"], {str(other): True})

    def test_a_jam_recorded_meanwhile_does_not_cut_short_a_call_already_waiting(self):
        self.mode(gates="on")
        slots = self.fill_slots()
        real = plugin._start_gate
        tries, looked = {}, threading.Condition()

        def start(worker):
            started = real(worker)
            with looked:
                name = threading.current_thread().name
                tries[name] = tries.get(name, 0) + 1
                looked.notify_all()
            return started

        def waits_for(count):
            with looked:
                self.assertTrue(
                    looked.wait_for(
                        lambda: tries.get("early", 0) >= count or not early.is_alive(), 10
                    )
                )

        out = []
        early = threading.Thread(target=lambda: out.append(self.edit()), name="early", daemon=True)
        busy = {"action": "block", "message": plugin.BUSY}
        with (
            mock.patch.object(plugin, "_start_gate", side_effect=start),
            mock.patch.object(plugin.gate, "check", return_value=plugin.gate.ALLOW),
        ):
            with mock.patch.object(plugin, "GATE_WAIT_SECONDS", 15.0):
                early.start()
                waits_for(2)  # in the loop, its deadline already set
            me = threading.current_thread().name
            with mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2):
                self.assertEqual(self.edit(), busy)  # outlasts its wait and records the jam
                self.assertEqual(plugin._JAM, [worker for worker, _ in slots])
                tries[me] = 0
                self.assertEqual(self.edit(), busy)
                self.assertEqual(tries[me], 1, "a call that found the jam waited")
            waits_for(tries["early"] + 2)  # it looks again with the jam recorded
            self.end(slots[0])
            early.join(20)
        self.assertEqual(out, [None])

    def test_the_busy_message_asks_to_retry_only_once(self):
        self.assertIn("try again once", plugin.BUSY)
        self.assertIn("if it is refused again", plugin.BUSY)

    def test_finished_gate_workers_leave_the_table(self):
        # Covers: workers that finished leave _GATE_WORKERS on the next call.
        # Breaks: the table accumulating dead threads (every worker stuck forever).
        self.mode(gates="on")
        verdict = plugin.gate.Verdict(False, "bloqueado", "uncovered")
        with mock.patch.object(plugin.gate, "check", return_value=verdict):
            self.edit()
            first = list(plugin._GATE_WORKERS)
            self.assertEqual(len(first), 1)
            self.assertFalse(first[0].is_alive())
            self.edit()
        self.assertEqual(len(plugin._GATE_WORKERS), 1)
        self.assertIsNot(plugin._GATE_WORKERS[0], first[0])


class VerifyHook(Env):
    def run_command(self, command, mutate):
        args = {"command": command, "workdir": str(self.repo)}
        plugin.pre_tool_call("terminal", args, "s", "t")
        mutate()
        plugin.post_tool_call("terminal", args, "s", "t", "ok")

    def test_a_script_that_edits_source_is_reported_even_though_the_gate_could_not_see_it(self):
        git_baseline(self.repo)
        self.mode(gates="on", verify="on")
        self.run_command("python3 fix.py", lambda: (self.repo / "m.py").write_text("x = 2\n"))
        self.assertEqual(
            [(e["ev"], e["n"]) for e in self.events("verify")], [("uncovered_change", 1)]
        )

    def test_nothing_is_reported_when_the_file_was_covered(self):
        git_baseline(self.repo)
        self.mode(gates="on", verify="on")
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.run_command("python3 fix.py", lambda: (self.repo / "m.py").write_text("x = 2\n"))
        self.assertEqual(self.events("verify"), [])

    def test_a_change_in_what_the_fork_explored_is_not_reported_as_uncovered(self):
        git_baseline(self.repo)
        self.mode(gates="on", verify="on")

        def explore_and_run():
            path = str(self.repo / "m.py")
            plugin.post_tool_call("read_file", {"path": path}, "s", "t", "ok", result="x = 1\n")
            self.run_command("python3 fix.py", lambda: Path(path).write_text("x = 2\n"))

        self.as_origin("background_review", explore_and_run)
        self.assertEqual(self.events("verify"), [])
        # the same change by the parent, which never saw that read, is reported
        self.run_command("python3 fix.py", lambda: (self.repo / "m.py").write_text("x = 3\n"))
        self.assertEqual([e["ev"] for e in self.events("verify")], ["uncovered_change"])

    def test_off_means_no_snapshot_is_taken(self):
        git_baseline(self.repo)
        self.mode(gates="on")
        with mock.patch.object(verify, "snapshot") as snap:
            self.run_command("ls", lambda: None)
        snap.assert_not_called()

    def test_the_pending_table_is_bounded(self):
        self.mode(gates="on", verify="on")
        with mock.patch.object(plugin.verify, "snapshot", return_value={}):
            for i in range(300):
                plugin.pre_tool_call(
                    "terminal", {"command": "ls", "workdir": str(self.repo)}, "s", str(i)
                )
        self.assertLessEqual(len(plugin._PENDING), 256)


class SlashCommands(Env):
    def test_commands_registered_with_context(self):
        cmds = {}
        ctx = mock.Mock(
            register_hook=mock.Mock(),
            register_command=lambda name, fn, **kw: cmds.__setitem__(name, fn),
        )
        plugin.register(ctx)
        self.assertEqual(
            sorted(cmds), ["aegis-reset", "aegis-shadow-off", "aegis-shadow-on", "aegis-status"]
        )

    def test_cmd_status_outputs_features_and_limits(self):
        text = plugin.cmd_status()
        self.assertIn("Aegis status:", text)
        self.assertIn("gates", text)
        self.assertIn("research", text)
        self.assertIn("verify", text)
        self.assertIn("Limits:", text)

    def test_cmd_shadow_on_and_off(self):
        out_on = plugin.cmd_shadow_on()
        self.assertIn("shadow mode on", out_on)
        self.assertEqual(switches.mode("gates"), "shadow")
        self.assertEqual(switches.mode("verify"), "on")

        out_off = plugin.cmd_shadow_off()
        self.assertIn("every feature off", out_off)
        for f in plugin.FEATURES:
            self.assertEqual(switches.mode(f), "off")


class Isolation(unittest.TestCase):
    def test_importing_the_plugin_touches_no_file_outside_the_repo(self):
        home = Path.home() / ".hermes" / "aegis"
        before = home.exists()
        __import__("importlib").reload(plugin)
        self.assertEqual(home.exists(), before)


class TerminalHost(Env):
    """Inside Hermes the files are wherever its terminal runs; the hooks must ask there."""

    def factory(self, seen=None):
        def make(task_id):
            if seen is not None:
                seen.append(task_id)
            return workspace.LocalWorkspace(str(self.repo))

        return make

    def test_the_gate_asks_the_workspace_of_the_calling_task(self):
        self.mode(gates="on")
        seen = []
        with mock.patch.object(plugin, "_WORKSPACE", self.factory(seen)):
            out = plugin.pre_tool_call(
                "write_file", {"path": "m.py", "content": "y"}, "s", "t", task_id="task-1"
            )
        self.assertEqual(out["action"], "block")
        self.assertEqual(seen, ["task-1"])

    def test_search_evidence_is_resolved_where_the_files_are(self):
        self.mode(gates="on")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        with mock.patch.object(plugin, "_WORKSPACE", self.factory()):
            plugin.post_tool_call("search_files", {"path": ".", "pattern": "x"}, "s", "t", "ok")
            self.assertIsNone(plugin.pre_tool_call("write_file", {"path": "m.py"}, "s", "t"))

    def test_nothing_is_asked_when_gates_and_verify_are_off(self):
        seen = []
        with mock.patch.object(plugin, "_WORKSPACE", self.factory(seen)):
            plugin.pre_tool_call("write_file", {"path": "m.py"}, "s", "t", task_id="x")
            plugin.post_tool_call(
                "search_files", {"path": ".", "pattern": "x"}, "s", "t", "ok", task_id="x"
            )
        self.assertEqual(seen, [])

    def test_register_points_the_hooks_at_hermes_only_inside_hermes(self):
        plugin.register(mock.Mock())
        try:
            import tools.file_tools  # noqa: F401  find_spec is not enough: a spec can exist and still fail to import

            inside = True
        except ImportError:
            inside = False
        self.assertEqual(plugin._WORKSPACE is workspace.for_task, inside)


class RemoteRunSkipsFileSync(Env):
    """_terminal_workspace's remote run() executes inside Hermes' without_file_sync, when Hermes has it."""

    def remote_run(self, log, file_sync, results=()):
        import types
        import contextlib

        answers = list(results)

        class Ops:
            env = types.SimpleNamespace(cwd="/r")

            def _exec(self, command, timeout, stdin_data=None, **kw):
                log.append(("exec", command, timeout, stdin_data, *([kw] if kw else [])))
                if answers:
                    return types.SimpleNamespace(**answers.pop(0))
                return types.SimpleNamespace(exit_code=3, stdout="out")

        def mod(name, **attrs):
            m = types.ModuleType(name)
            m.__dict__.update(attrs)
            return m

        mods = {
            "tools": mod("tools"),
            "tools.file_tools": mod("tools.file_tools", _get_file_ops=lambda task_id: Ops()),
            "tools.terminal_tool": mod(
                "tools.terminal_tool",
                _get_env_config=lambda: {"env_type": "ssh"},
                tool_session_cwd=lambda task_id: {"task-1": "/r"}.get(task_id),
                session_cwd_key=lambda task_id: task_id,
                _plan_execution=lambda *a, **kw: types.SimpleNamespace(
                    cwd="/default", env_type="ssh", host_cwd=None
                ),
                _resolve_command_cwd=lambda default_cwd, session_key, **kw: {"task-1": "/r"}.get(
                    session_key, default_cwd
                ),
            ),
            "tools.environments": mod("tools.environments"),
        }
        if file_sync:

            @contextlib.contextmanager
            def without_file_sync():
                log.append(("enter",))
                try:
                    yield
                finally:
                    log.append(("exit",))

            mods["tools.environments.file_sync"] = mod(
                "tools.environments.file_sync", without_file_sync=without_file_sync
            )
        else:
            mods["tools.environments.file_sync"] = (
                None  # None in sys.modules makes the import raise ImportError
            )
        # run() imports file_sync when called, so the fake modules must outlive _terminal_workspace
        with (
            mock.patch.dict(sys.modules, mods),
            mock.patch.object(workspace, "RemoteWorkspace") as remote,
        ):
            workspace.for_task("task-1")
            self.assertEqual(remote.call_args.args[0], "/r")
            return remote.call_args.args[1]("ls", 7, *(["in"] if results else []))

    def test_exec_runs_inside_without_file_sync(self):
        log = []
        self.assertEqual(self.remote_run(log, file_sync=True), (3, "out"))
        self.assertEqual(log, [("enter",), ("exec", "ls", 7, None), ("exit",)])

    def test_exec_still_runs_on_a_hermes_without_the_opt_out(self):
        log = []
        self.assertEqual(self.remote_run(log, file_sync=False), (3, "out"))
        self.assertEqual(log, [("exec", "ls", 7, None)])

    GONE = {"exit_code": 126, "stdout": "cd: gone", "cwd_error": "working directory gone"}

    def test_a_gone_session_folder_is_retried_once_from_the_root(self):
        log = []
        ok = {"exit_code": 0, "stdout": "facts", "cwd_error": ""}
        self.assertEqual(self.remote_run(log, True, [self.GONE, ok]), (0, "facts"))
        first = ("exec", "ls", 7, "in")
        self.assertEqual(log, [("enter",), first, (*first, {"cwd": "/"}), ("exit",)])

    def test_a_second_cwd_error_is_not_retried_again(self):
        log = []
        self.assertEqual(self.remote_run(log, True, [self.GONE] * 3), (126, "cd: gone"))
        self.assertEqual([e[0] for e in log], ["enter", "exec", "exec", "exit"])

    def test_a_failure_that_is_not_about_the_folder_is_not_retried(self):
        log = []
        failed = {"exit_code": 126, "stdout": "denied", "cwd_error": ""}
        self.assertEqual(self.remote_run(log, True, [failed]), (126, "denied"))
        self.assertEqual(log, [("enter",), ("exec", "ls", 7, "in"), ("exit",)])


class RemoteProbeOnHermesShell(Env):
    """The retry against Hermes' own file ops and shell, with the session folder deleted."""

    def test_the_gate_still_inspects_after_the_session_folder_is_deleted(self):
        try:
            from hermes_agent.compat import install

            install()
            from tools import file_tools, terminal_tool
            from tools.environments.local import LocalEnvironment
            from tools.file_operations import ShellFileOperations
        except ImportError as e:
            self.skipTest(f"Hermes is not importable (no Hermes checkout): {e}")
        gone = self.dir / "gone"
        gone.mkdir()
        env = LocalEnvironment(cwd=str(gone), timeout=30)
        self.addCleanup(env.cleanup)
        ops = ShellFileOperations(env)
        config = terminal_tool._get_env_config()
        for target, name, value in (
            (file_tools, "_get_file_ops", lambda task_id="default": ops),
            (terminal_tool, "_get_env_config", lambda: {**config, "env_type": "ssh"}),
        ):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        key = terminal_tool.session_cwd_key("gone-folder")
        terminal_tool.record_session_cwd(key, str(gone))
        self.addCleanup(terminal_tool.clear_session_cwd, key)
        gone.rmdir()
        self.assertTrue(ops._exec("true").cwd_error, "Hermes no longer reports a gone cwd")
        spy = mock.patch.object(ops, "_exec", wraps=ops._exec)
        execs = spy.start()
        self.addCleanup(spy.stop)
        remote = workspace.for_task("gone-folder")
        facts = remote.inspect({"paths": [str(self.repo / "m.py")]})
        self.assertIs(facts["cwd_gone"], True)
        self.assertTrue(facts["paths"][str(self.repo / "m.py")]["exists"])
        self.assertIs(remote.inspect({})["cwd_gone"], True)
        self.assertEqual(execs.call_count, 3, "the second probe tried the gone folder again")
        from aegis.gates import gate

        def check(tool, args):
            # a new workspace per call, as the plugin builds it: it reads the session folder then
            space = workspace.Lazy(lambda: workspace.for_task("gone-folder"))
            return gate.check(tool, args, "s", workspace=space)

        write = {"command": f"mkdir -p {gone}/src"}
        v = check("terminal", write)
        self.assertEqual((v.allow, v.reason), (False, "cwd_gone"), v.message)
        self.assertEqual(v.message, gate.CWD_GONE)
        self.assertEqual(env.cwd, str(gone), "the probe moved the session")
        v = check("write_file", {"path": f"{gone}/new.py"})
        self.assertEqual((v.allow, v.reason), (True, "ok"), v.message)

        way_out = f"cd {self.repo}"
        v = check("terminal", {"command": way_out})
        self.assertEqual((v.allow, v.reason), (True, "ok"), v.message)
        # as Hermes' terminal tool runs a command without workdir: only then may it leave a gone cwd
        self.assertEqual(env.execute(way_out, allow_cwd_fallback=True)["returncode"], 0)
        self.assertEqual(env.cwd, str(self.repo), "the cd did not move the session")
        terminal_tool.record_session_cwd(key, env.cwd)  # as the terminal tool records it
        v = check("terminal", write)
        self.assertEqual((v.allow, v.reason), (True, "ok"), v.message)


class DelegatedChildFolder(Env):
    """A delegated child shares its parent's session key but runs in its own folder (real Hermes)."""

    def setUp(self):
        super().setUp()
        try:
            from hermes_agent.compat import install

            install()
            from agent.delegation_context import delegated_child_context
            from approval.context import reset_current_session_key, set_current_session_key
            from tools import terminal_tool
        except ImportError as e:
            self.skipTest(f"Hermes is not importable (no Hermes checkout): {e}")
        self.delegated, self.record = delegated_child_context, terminal_tool.record_session_cwd
        self.parent, self.child = self.dir / "parent", self.dir / "child"
        self.parent.mkdir()
        (self.child / "src").mkdir(parents=True)
        (self.child / "src" / "app.py").write_text("a = 1\n")
        git_baseline(self.child)
        key, self.task = f"parent-{self.dir.name}", f"sa-{self.dir.name}"
        self.addCleanup(reset_current_session_key, set_current_session_key(key))
        for owner, folder in ((key, self.parent), (self.task, self.child)):
            self.record(owner, str(folder))
            self.addCleanup(terminal_tool.clear_session_cwd, owner)

    def check(self, command):
        from aegis.gates import gate

        space = workspace.Lazy(lambda: workspace.for_task(self.task))
        v = gate.check("terminal", {"command": command}, "s", "t", workspace=space)
        return v.allow, v.reason

    def test_the_child_is_judged_in_its_own_folder(self):
        with self.delegated("child-session"):
            self.assertEqual(workspace.for_task(self.task).cwd, str(self.child))
            self.assertEqual(self.check("rm -rf src"), (False, "uncovered"))

    def test_a_child_whose_folder_is_gone_is_refused_while_the_parents_lives(self):
        with self.delegated("child-session"):
            gone = self.child / "gone"
            gone.mkdir()
            self.record(self.task, str(gone))
            gone.rmdir()
            self.assertEqual(self.check("rm -rf src"), (False, "cwd_gone"))

    def test_the_parents_gone_folder_does_not_refuse_the_childs_write(self):
        self.parent.rmdir()
        with self.delegated("child-session"):
            self.assertEqual(self.check("echo x > new.txt"), (True, "ok"))

    def test_outside_a_subagent_the_session_key_still_rules(self):
        self.assertEqual(workspace.for_task(self.task).cwd, str(self.parent))


class SessionFolder(Env):
    """A command without workdir is judged where the terminal tool runs it, though another session
    moved the shared terminal (real Hermes)."""

    @classmethod
    def setUpClass(cls):
        modules = mock.patch.dict(sys.modules)  # later tests fake Hermes
        modules.start()
        cls.addClassCleanup(modules.stop)

    def setUp(self):
        super().setUp()
        for name in [n for n in os.environ if n.startswith(("TERMINAL_", "HERMES_SESSION"))]:
            del os.environ[name]
        try:
            from hermes_agent.compat import install

            install()
            from agent.delegation_context import delegated_child_context
            from approval.context import set_current_session_key
            from cron.scheduler import _CronRunScope
            from gateway.session_context import _VAR_MAP
            from tools import file_tools, terminal_tool
            from tools.terminal_tool_lifecycle import cleanup_all_environments
        except ImportError as e:
            self.skipTest(f"Hermes is not importable (no Hermes checkout): {e}")
        self.tt, self.file_tools = terminal_tool, file_tools
        self.delegated, self.scope = delegated_child_context, _CronRunScope
        self.set_key, self.vars = set_current_session_key, _VAR_MAP
        self.start, self.moved = self.dir / "start", self.dir / "moved"
        self.moved.mkdir()
        (self.start / "src").mkdir(parents=True)
        (self.start / "src" / "app.py").write_text("a = 1\n")
        git_baseline(self.start)
        # Hermes' first import may have created it
        Path(os.environ["HOME"]).mkdir(parents=True, exist_ok=True)
        os.environ.update(TERMINAL_ENV="local", TERMINAL_CWD=str(self.start))
        self.tag = self.dir.name

        def forget():
            cleanup_all_environments()
            file_tools.clear_file_ops_cache()
            terminal_tool.clear_session_cwd("default")

        forget()
        self.addCleanup(forget)

    def bind_chat(self):
        key = f"chat-{self.tag}"
        self.set_key(key)
        self.vars["HERMES_SESSION_KEY"].set(key)
        self.addCleanup(self.tt.clear_session_cwd, key)

    def terminal(self, command, task_id):
        out = json.loads(self.tt.terminal_tool(command, task_id=task_id, force=True))
        self.assertEqual(out["exit_code"], 0, out)
        return out["output"].strip()

    def cron(self, body, workdir=None):
        def run():
            scope = self.scope({"id": f"j-{self.tag}", "workdir": workdir}, "job", None)
            scope.enter()
            try:
                body(scope.task_id)
            finally:
                scope.exit()
                self.tt.clear_session_cwd(scope.task_id)

        contextvars.copy_context().run(run)

    def judged_where_it_runs(self, task_id, folder):
        judged = workspace.for_task(task_id).cwd
        ran = self.terminal("pwd", task_id)  # after: a command records the session's folder
        self.assertEqual((judged, ran), (str(folder), str(folder)))

    def check(self, command, task_id, **args):
        from aegis.gates import gate

        space = workspace.Lazy(lambda: workspace.for_task(task_id))
        return gate.check("terminal", {"command": command, **args}, "s", "t", workspace=space)

    def refuses_the_delete(self, task_id, command="rm -rf src", repo=None):
        v = self.check(command, task_id)
        if v.allow:
            self.terminal(command, task_id)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertEqual(((repo or self.start) / "src" / "app.py").read_text(), "a = 1\n")

    def scheduled(self, body):
        def run():
            self.terminal(f"cd {self.moved}", f"mover-{self.tag}")
            self.cron(body)

        contextvars.copy_context().run(run)

    def from_a_chat(self, body):
        def run():
            # an earlier cron run moves the terminal cron runs share; the chat has one of its own
            self.cron(lambda task: self.terminal(f"cd {self.moved}", task))
            self.bind_chat()
            self.terminal(f"cd {self.moved}", "chat-turn")
            self.cron(body)

        contextvars.copy_context().run(run)

    def test_a_scheduled_cron_without_workdir(self):
        self.scheduled(lambda task: self.judged_where_it_runs(task, self.start))

    def test_a_cron_started_from_a_chat_without_workdir(self):
        self.from_a_chat(lambda task: self.judged_where_it_runs(task, self.start))

    def test_a_scheduled_cron_cannot_delete_in_an_unexplored_repo(self):
        self.scheduled(self.refuses_the_delete)

    def test_a_chats_cron_cannot_delete_in_an_unexplored_repo(self):
        self.from_a_chat(self.refuses_the_delete)

    def test_a_cron_with_workdir(self):
        os.environ["TERMINAL_CWD"] = str(self.moved)

        def run():
            self.bind_chat()
            self.terminal(f"cd {self.moved}", "chat-turn")
            self.cron(lambda task: self.judged_where_it_runs(task, self.start), str(self.start))

        contextvars.copy_context().run(run)

    def test_a_subagent_without_a_record(self):
        def run():
            self.bind_chat()
            self.terminal(f"cd {self.moved}", "chat-turn")
            with self.delegated("child-session"):
                self.judged_where_it_runs(f"sa-{self.tag}", self.start)

        contextvars.copy_context().run(run)

    def test_a_new_session_without_a_record(self):
        self.terminal(f"cd {self.moved}", f"mover-{self.tag}")
        self.judged_where_it_runs(f"new-{self.tag}", self.start)

    def test_a_chat_and_its_subagent_keep_their_records(self):
        def run():
            self.bind_chat()
            self.terminal(f"cd {self.moved}", "turn-1")
            self.judged_where_it_runs("turn-2", self.moved)  # the key outlives the task id
            with self.delegated("child-session"):
                child = f"sa-{self.tag}"
                self.addCleanup(self.tt.clear_session_cwd, child)
                self.tt.record_session_cwd(child, str(self.start))
                self.judged_where_it_runs(child, self.start)

        contextvars.copy_context().run(run)

    def test_an_empty_task_id(self):
        for task_id in ("", None):
            with self.subTest(task_id=task_id):
                self.tt.clear_session_cwd("default")
                self.terminal(f"cd {self.moved}", f"mover-{self.tag}")
                self.judged_where_it_runs(task_id, self.start)
                self.terminal(f"cd {self.moved}", task_id)
                self.judged_where_it_runs(task_id, self.moved)

    def test_a_relative_folder_is_refused_until_a_cd_records_a_full_path(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.start)
        proj = self.start / "proj"
        for configured, nested in (("proj", False), ("proj", True), ("../start/proj", False)):
            with self.subTest(configured=configured, nested=nested):
                shutil.rmtree(proj, ignore_errors=True)
                (proj / "src").mkdir(parents=True)
                (proj / "src" / "app.py").write_text("a = 1\n")
                git_baseline(proj)
                if nested:
                    (proj / "proj").mkdir()
                os.environ["TERMINAL_CWD"] = configured
                task = f"rel-{nested}-{len(configured)}-{self.tag}"
                self.addCleanup(self.tt.clear_session_cwd, task)
                for background in (True, False):
                    v = self.check("rm -rf src", task, background=background)
                    self.assertEqual((v.allow, v.reason), (False, "cwd_gone"), v.message)
                    self.assertEqual((proj / "src" / "app.py").read_text(), "a = 1\n")
                v = self.check(f"cd {proj}", task)
                self.assertEqual((v.allow, v.reason), (True, "ok"), v.message)
                self.terminal(f"cd {proj}", task)
                self.refuses_the_delete(task, repo=proj)
                self.judged_where_it_runs(task, proj)

    def test_a_deleted_configured_folder_refuses_the_delete_and_allows_the_cd(self):
        gone = self.dir / "gone"
        os.environ["TERMINAL_CWD"] = str(gone)
        for record in (None, str(gone)):
            with self.subTest(record=record):
                task = f"gone-{self.tag}"
                self.tt.record_session_cwd(task, record)
                self.addCleanup(self.tt.clear_session_cwd, task)
                v = self.check("rm -rf src", task)
                self.assertEqual((v.allow, v.reason), (False, "cwd_gone"), v.message)
                v = self.check(f"cd {self.start}", task)
                self.assertEqual((v.allow, v.reason), (True, "ok"), v.message)

    def test_over_ssh_the_tilde_stays_and_the_gate_still_inspects(self):
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        # no ssh server: a local shell stands for the remote one, and its HOME for the remote ~
        shutil.copytree(self.start, Path(os.environ["HOME"]) / "proj")
        del os.environ["TERMINAL_CWD"]
        os.environ["TERMINAL_ENV"] = "ssh"
        env = LocalEnvironment(cwd=str(self.moved), timeout=30)
        self.addCleanup(env.cleanup)
        ops = ShellFileOperations(env)
        p = mock.patch.object(self.file_tools, "_get_file_ops", lambda task_id="default": ops)
        p.start()
        self.addCleanup(p.stop)
        task = f"ssh-{self.tag}"
        self.addCleanup(self.tt.clear_session_cwd, task)
        from aegis.gates import gate

        home = os.path.realpath(os.environ["HOME"])  # without a record the host resolves ~
        for record, folder in ((None, home), ("~/proj", "~/proj")):
            with self.subTest(record=record):
                self.tt.record_session_cwd(task, record)
                space = workspace.for_task(task)
                self.assertTrue(space.remote)
                expected = self.tt._resolve_command_cwd(
                    workdir=None,
                    default_cwd=self.tt._get_env_config()["cwd"],
                    session_key=task,
                    env_type="ssh",
                )
                self.assertEqual((space.cwd, expected), (folder, record or "~"))
        lazy = workspace.Lazy(lambda: workspace.for_task(task))
        v = gate.check("terminal", {"command": "rm -rf src"}, "s", "t", workspace=lazy)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)

    WRITES = (("rm -rf src", "."), ("rm -rf ../src", "in"), ("echo x > src/app.py", "."))

    def moved_by_another(self):
        """A repo here and one where another session left the shared terminal; a task with no record."""
        (self.moved / "src").mkdir()
        (self.moved / "in").mkdir()
        (self.moved / "src" / "app.py").write_text("a = 1\n")
        git_baseline(self.moved)
        self.terminal(f"cd {self.moved}", f"mover-{self.tag}")
        task = f"new-{self.tag}"
        self.addCleanup(self.tt.clear_session_cwd, task)
        return task

    def verdict(self, command, task_id, **args):
        v = self.check(command, task_id, **args)
        return v.allow, v.reason

    def test_on_a_moved_terminal_a_relative_workdir_write_is_refused(self):
        from aegis.gates import gate

        task = self.moved_by_another()
        for command, workdir in self.WRITES:
            for background in (False, True):
                with self.subTest(command=command, background=background):
                    v = self.check(command, task, workdir=workdir, background=background)
                    self.assertEqual((v.allow, v.reason), (False, "cwd_moved"), v.message)
                    self.assertEqual(v.message, gate.CWD_MOVED)
        # the premise, last because it records a folder: Hermes starts a relative workdir over there
        out = json.loads(self.tt.terminal_tool("pwd", task_id=task, workdir=".", force=True))
        self.assertEqual(out["output"].strip(), str(self.moved), out)

    def test_on_a_moved_terminal_reads_full_paths_and_no_workdir_get_no_moved_refusal(self):
        task = self.moved_by_another()
        for command in ("ls", "cat src/app.py", "git status"):
            with self.subTest(command=command):
                self.assertEqual(self.verdict(command, task, workdir="."), (True, "ok"))
        for args in ({"workdir": str(self.start)}, {}):
            with self.subTest(args=args):
                self.assertEqual(self.verdict("rm -rf src", task, **args), (False, "uncovered"))
        home = os.environ["HOME"]
        for workdir in (home, "~"):
            with self.subTest(workdir=workdir):
                got = self.verdict("rm -rf nothing", task, workdir=workdir)
                self.assertEqual(got, (True, "ok"))

    def test_a_recorded_session_is_not_refused_on_a_moved_terminal(self):
        task = self.moved_by_another()
        self.tt.record_session_cwd(task, str(self.start))
        self.assertFalse(workspace.for_task(task).moved)
        for command, workdir in self.WRITES:
            with self.subTest(command=command):
                self.assertNotEqual(self.verdict(command, task, workdir=workdir)[1], "cwd_moved")
        self.assertEqual(self.verdict("rm -rf src", task, workdir="."), (False, "uncovered"))

    def test_an_unmoved_terminal_takes_a_relative_workdir(self):
        self.terminal("true", f"other-{self.tag}")
        task = f"new-{self.tag}"
        self.assertFalse(workspace.for_task(task).moved)
        self.assertEqual(self.verdict("rm -rf src", task, workdir="."), (False, "uncovered"))

    def test_one_session_repeating_a_relative_workdir_is_not_refused(self):
        task = f"solo-{self.tag}"
        self.addCleanup(self.tt.clear_session_cwd, task)
        for turn in range(3):
            with self.subTest(turn=turn):
                self.assertEqual(self.verdict("touch new.txt", task, workdir="src"), (True, "ok"))
                out = json.loads(
                    self.tt.terminal_tool("pwd", task_id=task, workdir="src", force=True)
                )
                self.assertEqual(out["output"].strip(), str(self.start / "src"), out)

    def test_a_remote_terminal_gets_no_moved_refusal(self):
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        # no ssh server or container: a local shell another session moved stands for both
        env = LocalEnvironment(cwd=str(self.moved), timeout=30)
        self.addCleanup(env.cleanup)
        ops = ShellFileOperations(env)
        p = mock.patch.object(self.file_tools, "_get_file_ops", lambda task_id="default": ops)
        p.start()
        self.addCleanup(p.stop)
        for backend in ("ssh", "docker"):
            with self.subTest(backend=backend):
                os.environ["TERMINAL_ENV"] = backend
                task = f"{backend}-{self.tag}"
                space = workspace.for_task(task)
                self.assertEqual((space.remote, space.moved), (True, False))
                self.assertNotEqual(self.verdict("rm -rf src", task, workdir=".")[1], "cwd_moved")

    def test_a_lost_folder_stays_cwd_gone_on_a_moved_terminal(self):
        task = self.moved_by_another()
        for configured in (str(self.dir / "deleted"), "proj"):
            os.environ["TERMINAL_CWD"] = configured
            for command, workdir in self.WRITES:
                with self.subTest(configured=configured, command=command):
                    got = self.verdict(command, task, workdir=workdir)
                    self.assertEqual(got, (False, "cwd_gone"))

    def test_terminal_moved_needs_a_folder_and_a_terminal_that_left_it(self):
        task = f"new-{self.tag}"
        start, at = str(self.start), types.SimpleNamespace(cwd=str(self.moved))
        self.assertTrue(workspace.terminal_moved(task, start, at))
        for folder, env in (("", at), (start, None), (start, types.SimpleNamespace())):
            with self.subTest(folder=folder, env=env):
                self.assertFalse(workspace.terminal_moved(task, folder, env))

        home = types.SimpleNamespace(cwd=os.environ["HOME"])
        self.assertFalse(workspace.terminal_moved(task, "~", home))
        self.assertTrue(workspace.terminal_moved(task, "~", at))

        link = self.dir / "link"
        link.symlink_to(self.start)
        for folder, cwd in ((link, self.start), (self.start, link)):
            with self.subTest(folder=folder):
                env = types.SimpleNamespace(cwd=str(cwd))
                self.assertFalse(workspace.terminal_moved(task, str(folder), env))

        self.tt.record_session_cwd(task, start)
        self.addCleanup(self.tt.clear_session_cwd, task)
        self.assertFalse(workspace.terminal_moved(task, start, at))

    def linked(self):
        """terminal.cwd is a link to a folder of the repo: from there `..` is the repo."""
        (self.start / "a").mkdir()
        link = self.dir / "link"
        link.symlink_to(self.start / "a")
        os.environ["TERMINAL_CWD"] = str(link)
        return link

    def refuses_the_writes_through_the_link(self, label):
        from aegis.gates import gate

        calls = [
            ("terminal", {"command": command, **how})
            for command in ("rm -rf ../src", "echo x > ../src/app.py")
            for how in ({}, {"workdir": "."}, {"background": True})
        ]
        calls.append(("write_file", {"path": "../src/app.py", "content": "x"}))
        calls.append(("patch", {"path": "../src/app.py", "old_string": "a", "new_string": "b"}))
        for n, (tool, args) in enumerate(calls):
            with self.subTest(label=label, tool=tool, args=args):
                task = f"w{n}-{len(label)}-{self.tag}"
                space = workspace.Lazy(lambda: workspace.for_task(task))
                v = gate.check(tool, args, "s", "t", workspace=space)
                self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)

    def test_a_linked_terminal_cwd_is_judged_in_the_links_target(self):
        self.linked()
        for label in ("new", "used"):
            if label == "used":
                self.terminal("ls", f"other-{self.tag}")
            self.refuses_the_writes_through_the_link(label)
            self.assertEqual(workspace.for_task(f"new-{self.tag}").cwd, str(self.start / "a"))
        # the premise, last because it records a folder: the shell's `..` is the repo
        self.assertEqual(self.terminal("ls ../src", f"ran-{self.tag}"), "app.py")

    def ssh_shell(self, cwd):
        """No ssh server: a local shell standing in ``cwd`` plays the remote one."""
        from tools.environments.local import LocalEnvironment
        from tools.file_operations import ShellFileOperations

        os.environ["TERMINAL_ENV"] = "ssh"
        env = LocalEnvironment(cwd=str(cwd), timeout=30)
        self.addCleanup(env.cleanup)
        ops = ShellFileOperations(env)
        p = mock.patch.object(self.file_tools, "_get_file_ops", lambda task_id="default": ops)
        p.start()
        self.addCleanup(p.stop)
        return env, ops

    def test_over_ssh_a_linked_terminal_cwd_is_judged_in_the_links_target(self):
        link = self.linked()
        home_link = Path(os.environ["HOME"]) / "link"
        home_link.symlink_to(self.start / "a")
        for configured, at in ((str(link), link), ("~/link", home_link)):
            os.environ["TERMINAL_CWD"] = configured
            env, _ = self.ssh_shell(at)
            before = env.cwd
            self.assertEqual(workspace.for_task(f"new-{self.tag}").cwd, str(self.start / "a"))
            self.refuses_the_writes_through_the_link(configured)
            self.assertEqual(env.cwd, before, "the check moved the session")

    def test_over_ssh_a_deleted_configured_folder_stays_cwd_gone(self):
        os.environ["TERMINAL_CWD"] = str(self.dir / "gone")
        self.ssh_shell(self.moved)
        got = self.verdict("rm -rf src", f"new-{self.tag}")
        self.assertEqual(got, (False, "cwd_gone"))

    def test_over_ssh_a_recorded_folder_is_not_asked_to_the_host(self):
        link = self.linked()
        _, ops = self.ssh_shell(link)
        task = f"ssh-{self.tag}"
        self.tt.record_session_cwd(task, str(link))
        self.addCleanup(self.tt.clear_session_cwd, task)
        with mock.patch.object(ops, "_exec", wraps=ops._exec) as execs:
            self.assertEqual(workspace.for_task(task).cwd, str(link))
        self.assertEqual(execs.call_count, 0)

    def over_ssh_at(self, configured, at):
        os.environ["TERMINAL_CWD"] = configured
        return self.ssh_shell(at)

    def test_over_ssh_a_linked_home_is_judged_in_the_links_target(self):
        (self.start / "a").mkdir()
        home = self.dir / "home-link"
        home.symlink_to(self.start / "a")
        os.environ["HOME"] = str(home)
        self.over_ssh_at("~", home)
        task = f"new-{self.tag}"
        self.assertEqual(workspace.for_task(task).cwd, str(self.start / "a"))
        # the gate only: the command is never run
        self.assertEqual(self.verdict("rm -rf ../src", task), (False, "uncovered"))

    def test_over_ssh_a_relative_folder_is_read_where_the_shell_stands(self):
        (self.start / "start" / "src").mkdir(parents=True)
        self.over_ssh_at("start", self.start)
        task = f"new-{self.tag}"
        self.assertEqual(workspace.for_task(task).cwd, str(self.start))
        self.assertEqual(self.verdict("rm -rf src", task), (False, "uncovered"))

    def test_over_ssh_an_unreadable_folder_refuses_the_write(self):
        link = self.linked()
        _, ops = self.over_ssh_at(str(link), link)
        real = ops._exec
        for code in (124, 0):  # a timeout, and an exit 0 that lost its output

            def lost(command, *args, **kwargs):
                if "pwd -P" in command:
                    return types.SimpleNamespace(exit_code=code, stdout="")
                return real(command, *args, **kwargs)

            with self.subTest(code=code), mock.patch.object(ops, "_exec", lost):
                task = f"lost{code}-{self.tag}"
                with self.assertRaises(workspace.ProbeError):
                    workspace.for_task(task).cwd
                self.assertEqual(self.verdict("rm -rf ../src", task), (False, "uncovered"))

    def test_over_ssh_a_plain_home_stays_usable(self):
        home = Path(os.environ["HOME"])
        self.over_ssh_at("~", home)
        task = f"new-{self.tag}"
        self.assertEqual(workspace.for_task(task).cwd, str(home))
        self.assertEqual(self.verdict("ls", task), (True, "ok"))

    def outside_any_repo(self):
        return Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))

    def test_over_ssh_a_retargeted_link_is_read_again_though_the_terminal_stays(self):
        link = self.linked()
        (self.moved / "a").mkdir()
        (self.moved / "src").mkdir()
        (self.moved / "src" / "app.py").write_text("a = 1\n")
        git_baseline(self.moved)
        env, _ = self.over_ssh_at(str(link), link)
        env.cwd = str(self.start / "a")  # a remote shell reports the link's target
        task = f"new-{self.tag}"
        v = self.check("rm -rf ../src", task)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertIn(f"{self.start / 'src'}:", v.message)

        link.unlink()
        link.symlink_to(self.moved / "a")
        self.assertEqual(workspace.for_task(task).cwd, str(self.moved / "a"))

        env.cwd = str(self.moved / "a")
        v = self.check("rm -rf ../src", task)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertIn(f"{self.moved / 'src'}:", v.message)
        self.assertEqual(workspace.for_task(task).cwd, str(self.moved / "a"))

    def second_repo(self):
        (self.moved / "a").mkdir()
        (self.moved / "src").mkdir()
        (self.moved / "src" / "app.py").write_text("a = 1\n")
        git_baseline(self.moved)

    def retarget(self, link, to):
        link.unlink()
        link.symlink_to(to)

    def refuses_the_delete_above(self, task, repo):
        # the gate only: the command is never run
        v = self.check("rm -rf ../src", task)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertIn(f"{repo / 'src'}:", v.message)

    def test_over_ssh_a_link_retargeted_to_where_the_terminal_stands_is_read_again(self):
        link = self.linked()
        self.second_repo()
        env, _ = self.over_ssh_at(str(link), link)
        env.cwd = str(self.moved / "a")
        task = f"new-{self.tag}"
        self.refuses_the_delete_above(task, self.moved)
        self.retarget(link, self.moved / "a")
        self.refuses_the_delete_above(task, self.moved)

    def test_over_ssh_a_removed_link_refuses_the_delete(self):
        link = self.linked()
        env, _ = self.over_ssh_at(str(link), link)
        env.cwd = str(self.start)  # where the command would run: `src` there is the repo's
        task = f"new-{self.tag}"
        self.refuses_the_delete_above(task, self.start)
        link.unlink()
        self.assertEqual(self.verdict("rm -rf src", task), (False, "uncovered"))

    def test_over_ssh_one_lost_answer_does_not_clear_a_deleted_relative_folder(self):
        target = self.outside_any_repo() / "app.py"
        target.write_text("a = 1\n")
        command, args = f"rm -f {target}", {"workdir": str(self.moved)}
        folder = self.dir / "proj"
        folder.mkdir()
        env, ops = self.over_ssh_at("proj", folder)
        task = f"new-{self.tag}"
        self.assertEqual(self.verdict(command, task, **args), (True, "ok"))
        folder.rmdir()
        real, lost = ops._exec, []

        def first_pwd_times_out(sent, *a, **kwargs):
            if "pwd -P" in sent and not lost:
                lost.append(sent)
                return types.SimpleNamespace(exit_code=124, stdout="")
            return real(sent, *a, **kwargs)

        with mock.patch.object(ops, "_exec", first_pwd_times_out):
            self.assertEqual(self.verdict(command, task, **args), (False, "cwd_gone"))
        self.assertEqual(len(lost), 0)  # the terminal's folder refuses: no lookup goes out

        # a shell that has told no full folder yet: only the host can say where terminal.cwd leads
        env.cwd, os.environ["TERMINAL_CWD"] = "~", str(folder)
        self.assertEqual(self.verdict(command, task), (False, "cwd_gone"))
        env.cwd = "~"  # the lookup above left the shell in a full folder
        with mock.patch.object(ops, "_exec", first_pwd_times_out):
            self.assertEqual(self.verdict(command, task), (False, "error"))
        self.assertEqual(len(lost), 1)

    def test_over_ssh_a_test_run_after_a_retargeted_link_credits_the_new_repo(self):
        link = self.linked()
        self.second_repo()
        env, _ = self.over_ssh_at(str(link), link)
        env.cwd = str(self.start / "a")
        self.mode(verify="on")
        p = mock.patch.object(plugin, "_WORKSPACE", workspace.for_task)
        p.start()
        self.addCleanup(p.stop)
        marks = {str(self.start): True, str(self.moved): True}
        call = {"task_id": f"new-{self.tag}", "tool_call_id": "c"}
        args = {"command": "pytest -q"}
        for repo in (self.start, self.moved):
            with self.subTest(repo=repo.name):
                if repo == self.moved:
                    self.retarget(link, self.moved / "a")
                plugin._CHECKS["s"] = dict(marks)
                plugin.pre_tool_call("terminal", args, "s", "t", **call)
                plugin.post_tool_call("terminal", args, "s", "t", "ok", **call)
                self.assertEqual(plugin._CHECKS["s"], {**marks, str(repo): False})

    def test_a_repo_the_probes_tops_had_no_time_for_is_still_refused(self):
        from aegis.gates import gate

        root = self.outside_any_repo()
        files = [root / "a" / "app.py", root / "zz" / "app.py"]
        for path in files:
            path.parent.mkdir()
            path.write_text("a = 1\n")
        git_baseline(root / "zz")
        asked = []

        def host(command, timeout, stdin=None):
            # the probe runs in this process, where its budget can be set to spent
            asked.append(json.loads(base64.b64decode(stdin)))
            return 0, workspace.MARKER + json.dumps(workspace.probe.inspect(asked[-1]))

        space = workspace.Lazy(lambda: workspace.RemoteWorkspace(str(root), host))
        command = "rm -f " + " ".join(map(str, files))
        with mock.patch.object(workspace.probe, "TOPS_BUDGET", 0):
            v = gate.check("terminal", {"command": command}, "s", "t", workspace=space)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertIn(str(files[-1]), v.message)
        self.assertEqual(len(asked), 2)

    def test_over_ssh_the_first_check_takes_at_most_two_trips(self):
        from aegis.gates import gate

        plain = self.outside_any_repo()
        (plain / "src").mkdir()
        (plain / "src" / "app.py").write_text("a = 1\n")
        ok, uncovered = (True, "ok"), (False, "uncovered")
        for root, in_repo in ((self.start, True), (plain, False)):
            (root / "a").mkdir()
            link = self.dir / f"link-{in_repo}"
            link.symlink_to(root / "a")
            env, ops = self.over_ssh_at(str(link), link)
            env.cwd = str(root / "a")  # a remote shell reports the link's target
            file_verdict = uncovered if in_repo else ok
            calls = (
                ("write_file", {"path": "../src/app.py", "content": "x"}, file_verdict),
                ("terminal", {"command": "rm -rf ../src"}, uncovered),  # a tree: outside too
                ("terminal", {"command": "rm -f ../src/app.py"}, file_verdict),
                ("terminal", {"command": "rm -f src/app.py", "workdir": str(root)}, file_verdict),
            )
            for n, (tool, args, expected) in enumerate(calls):
                with self.subTest(in_repo=in_repo, tool=tool, args=args):
                    task = f"trips{n}-{in_repo}-{self.tag}"
                    space = workspace.Lazy(lambda: workspace.for_task(task))
                    with mock.patch.object(ops, "_exec", wraps=ops._exec) as execs:
                        v = gate.check(tool, args, "s", "t", workspace=space)
                    self.assertEqual((v.allow, v.reason), expected, v.message)
                    self.assertIn(execs.call_count, (1, 2), execs.call_args_list)

    def lost_pwd(self, ops):
        """The host answers everything but ``pwd -P``, which times out."""
        real = ops._exec

        def exec_(command, *args, **kwargs):
            if "pwd -P" in command:
                return types.SimpleNamespace(exit_code=124, stdout="")
            return real(command, *args, **kwargs)

        return mock.patch.object(ops, "_exec", exec_)

    def deleted_over_ssh(self, relative):
        """The session's folder is configured, entered and then deleted."""
        folder = self.dir / "proj"
        folder.mkdir(exist_ok=True)
        _, ops = self.over_ssh_at("proj" if relative else str(folder), folder)
        folder.rmdir()
        return ops

    def test_over_ssh_a_delete_from_a_deleted_folder_is_refused(self):
        # allowed from any folder that exists: only the lost folder can refuse it
        target = self.outside_any_repo() / "app.py"
        target.write_text("a = 1\n")
        command = f"rm -f {target}"
        for relative in (False, True):
            ops = self.deleted_over_ssh(relative)
            for n, args in enumerate(({"workdir": str(self.moved)}, {})):
                with self.subTest(relative=relative, args=args):
                    got = self.verdict(command, f"del{n}-{relative}-{self.tag}", **args)
                    self.assertEqual(got, (False, "cwd_gone"))
            with self.subTest(relative=relative, pwd=124), self.lost_pwd(ops):
                task = f"del124-{relative}-{self.tag}"
                got = self.verdict(command, task, workdir=str(self.moved))
                self.assertEqual(got, (False, "cwd_gone"))

    def test_over_ssh_the_answer_from_the_root_is_never_the_deleted_relative_folder(self):
        self.deleted_over_ssh(relative=True)
        task = f"new-{self.tag}"
        for turn in range(2):  # nothing wrong may have been kept by the first
            with self.subTest(turn=turn):
                cwd = workspace.for_task(task).cwd
                self.assertNotEqual(cwd, "/")
                self.assertFalse(os.path.exists(cwd), cwd)
                self.assertEqual(self.verdict("rm -rf tmp", task), (False, "cwd_gone"))

    def test_over_ssh_a_repo_past_the_probes_tops_is_still_refused(self):
        root = self.outside_any_repo()
        files = [root / f"d{n:02}" / "app.py" for n in range(workspace.probe.MAX_TOPS)]
        files.append(root / "zz" / "app.py")  # last both as written and sorted
        for path in files:
            path.parent.mkdir()
            path.write_text("a = 1\n")
        git_baseline(root / "zz")
        link = self.linked()
        self.over_ssh_at(str(link), link)
        command = "rm -f " + " ".join(map(str, files))
        v = self.check(command, f"new-{self.tag}")
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertIn(str(files[-1]), v.message)

    def test_on_a_moved_terminal_a_test_run_with_a_relative_workdir_credits_no_repo(self):
        task = self.moved_by_another()
        self.mode(verify="on")
        marks = {str(self.start): True, str(self.moved): True}
        p = mock.patch.object(plugin, "_WORKSPACE", workspace.for_task)
        p.start()
        self.addCleanup(p.stop)
        for extra, expected in (
            ({"workdir": "."}, marks),
            ({}, {**marks, str(self.start): False}),
        ):
            with self.subTest(extra=extra):
                plugin._CHECKS["s"] = dict(marks)
                args = {"command": "pytest -q", **extra}
                call = {"task_id": task, "tool_call_id": "c"}
                plugin.pre_tool_call("terminal", args, "s", "t", **call)
                plugin.post_tool_call("terminal", args, "s", "t", "ok", **call)
                self.assertEqual(plugin._CHECKS["s"], expected)

    def test_one_session_that_left_its_folder_with_a_workdir_is_refused(self):
        (self.start / "a").mkdir()
        task = f"solo-{self.tag}"
        self.addCleanup(self.tt.clear_session_cwd, task)
        out = json.loads(
            self.tt.terminal_tool("cd a && ls", task_id=task, workdir=str(self.start), force=True)
        )
        self.assertEqual(out["exit_code"], 0, out)
        v = self.check("echo x > src/app.py", task, workdir=".")
        self.assertEqual((v.allow, v.reason), (False, "cwd_moved"), v.message)
        self.assertIn("this terminal stands in another folder", v.message)

    def over_ssh_apart(self, configured, stands):
        """terminal.cwd and a shared terminal standing in ``stands``, for a session with no record."""
        env, ops = self.over_ssh_at(str(configured), stands)
        return env, ops, f"apart-{self.tag}"

    def code_folder(self, folder):
        (folder / "src").mkdir(parents=True)
        (folder / "src" / "app.py").write_text("a = 1\n")
        git_baseline(folder)
        return folder

    def refuses_in(self, task, repo):
        # the gate only: the command is never run
        v = self.check("rm -rf src", task)
        self.assertEqual((v.allow, v.reason), (False, "uncovered"), v.message)
        self.assertIn(f"{repo / 'src'}:", v.message)

    def test_over_ssh_the_configured_folder_refuses_when_the_terminal_stands_in_an_empty_one(self):
        _, _, task = self.over_ssh_apart(self.start, self.outside_any_repo())
        self.refuses_in(task, self.start)

    def test_over_ssh_the_terminals_folder_refuses_when_the_configured_one_is_empty(self):
        _, _, task = self.over_ssh_apart(self.outside_any_repo(), self.start)
        self.refuses_in(task, self.start)

    def test_over_ssh_an_odd_folder_name_reaches_the_configured_check_whole(self):
        base, empty = self.outside_any_repo(), self.outside_any_repo()
        (base / "proj").mkdir()  # what trimming "proj " would name: nothing to lose there
        for n, name in enumerate(("proj ", "u\u2028v", "x\x0by")):
            with self.subTest(name=name):
                folder = self.code_folder(base / name)
                # by a link: Hermes itself trims the configured text (coerce_ssh_remote_cwd)
                link = base / f"link{n}"
                link.symlink_to(folder)
                _, _, task = self.over_ssh_apart(link, empty)
                self.refuses_in(task, folder)

    def lost_lookup(self, ops, code):
        real = ops._exec

        def exec_(command, *args, **kwargs):
            if "pwd -P" in command:
                return types.SimpleNamespace(exit_code=code, stdout="")
            return real(command, *args, **kwargs)

        return mock.patch.object(ops, "_exec", mock.Mock(side_effect=exec_))

    def test_over_ssh_a_lost_configured_folder_leaves_the_terminals_verdict(self):
        empty = self.outside_any_repo()
        for code in (124, 255, 0):
            for stands, expected in ((empty, (True, "ok")), (self.start, (False, "uncovered"))):
                configured = self.start if stands == empty else empty
                _, ops, task = self.over_ssh_apart(configured, stands)
                with self.subTest(code=code, stands=stands.name), self.lost_lookup(ops, code):
                    for _turn in range(2):  # a failure must not be kept as a refusal
                        command = "echo x > new.txt" if expected[0] else "rm -rf src"
                        self.assertEqual(self.verdict(command, task), expected)
                    asked = [c for c in ops._exec.call_args_list if "pwd -P" in c.args[0]]
                    self.assertEqual(len(asked), 2 if expected[0] else 0, asked)

    def test_over_ssh_a_spent_deadline_keeps_the_terminals_verdict(self):
        from aegis.gates import gate

        _, ops, task = self.over_ssh_apart(self.start, self.outside_any_repo())
        real = ops._exec
        for cost, expected, lookups in ((0, (False, "uncovered"), 1), (19, (True, "ok"), 0)):
            now = [1000.0]
            clock = types.SimpleNamespace(monotonic=lambda: now[0])

            def slow(command, *args, **kwargs):
                now[0] += cost
                return real(command, *args, **kwargs)

            with (
                self.subTest(cost=cost),
                mock.patch.object(ops, "_exec", mock.Mock(side_effect=slow)),
                mock.patch.object(gate, "time", clock),
                mock.patch.object(workspace, "time", clock),
            ):
                space = workspace.Lazy(lambda: workspace.for_task(task))
                args = {"command": "rm -rf src"}
                v = gate.check("terminal", args, "s", "t", workspace=space, deadline=1020.0)
                self.assertEqual((v.allow, v.reason), expected, v.message)
                asked = [c for c in ops._exec.call_args_list if "pwd -P" in c.args[0]]
                self.assertEqual(len(asked), lookups, asked)

    def test_over_ssh_a_full_workdir_gets_no_second_check(self):
        empty = self.outside_any_repo()
        _, ops, task = self.over_ssh_apart(self.start, empty)
        with mock.patch.object(ops, "_exec", wraps=ops._exec) as execs:
            self.assertEqual(self.verdict("rm -rf src", task, workdir=str(empty)), (True, "ok"))
        asked = [c for c in execs.call_args_list if "pwd -P" in c.args[0]]
        self.assertEqual(asked, [])


class ProfileConfig(Env):
    def test_register_reads_the_modes_from_the_profile_config(self):
        ctx = mock.Mock(
            get_config=lambda key, default=None: {"gates": "on"} if key == "modes" else default
        )
        plugin.register(ctx)
        # register() points _WORKSPACE at Hermes' terminal when Hermes is importable; that imports
        # tools.approval, whose threads keep writing HERMES_HOME/logs while the temp dir is removed.
        # This test is about modes, so the edits stay on this machine (Env's patch restores it after).
        plugin._WORKSPACE = None
        self.assertEqual(switches.mode("gates"), "on")
        self.assertEqual(self.edit()["action"], "block")
        self.assertIn("gates   : on (profile config)", plugin.cmd_status())
        plugin.cmd_shadow_on()
        self.assertIsNone(self.edit())
        self.assertIn("Aegis: modes set by command dropped", plugin.cmd_reset())
        self.assertEqual(self.edit()["action"], "block")


class Snapshot(unittest.TestCase):
    """Hermes loads a plugin by path as a package of its own; a copy must run from its own files."""

    PROBE = (
        "import importlib.util, sys\n"
        "for name, path in zip(('copy_a', 'copy_b'), sys.argv[1:]):\n"
        "    spec = importlib.util.spec_from_file_location(name, path + '/__init__.py',\n"
        "                                                  submodule_search_locations=[path])\n"
        "    module = importlib.util.module_from_spec(spec); sys.modules[name] = module\n"
        "    spec.loader.exec_module(module)\n"
        "    print(module.research.__file__.startswith(path), hasattr(module.research, 'UPDATED'),\n"
        "          sys.modules[name + '.core.switches'].__file__.startswith(path))\n"
    )

    def test_each_copy_uses_its_own_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            copies = [Path(tmp) / name / "aegis" for name in ("a", "b")]
            for dest in copies:
                shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns("__pycache__", "tests"))
            with (copies[1] / "gates" / "research.py").open("a") as research:
                research.write("\nUPDATED = True\n")
            out = subprocess.run(
                [sys.executable, "-c", self.PROBE, *map(str, copies)],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            ).stdout.split("\n")
        self.assertEqual(out[:2], ["True False True", "True True True"])

    def test_a_copy_without_tests_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "aegis"
            shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns("__pycache__", "tests"))
            self.assertEqual(
                sorted(p.name for p in dest.iterdir()),
                [
                    "__init__.py",
                    "core",
                    "eval_skills.py",
                    "fundamentum",
                    "gates",
                    "plugin.yaml",
                    "skills_report.py",
                ],
            )
            out = subprocess.run(
                [sys.executable, "-c", self.PROBE, str(dest), str(dest)],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=True,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            ).stdout.split("\n")
        self.assertEqual(out[0], "True False True")


class SkillLoadedAudit(Env):
    def call(self, status, name="deploy"):
        plugin.post_tool_call(
            tool_name="skill_view",
            args={"name": name},
            status=status,
            session_id="s1",
            turn_id="t1",
        )

    def test_an_ok_skill_view_is_recorded(self):
        # Breaks if: the loaded event is not written, or lacks name/s/t.
        self.call("ok", "x:deploy")
        self.assertEqual(
            self.events("skills"), [{"ev": "loaded", "name": "x:deploy", "s": "s1", "t": "t1"}]
        )

    def test_a_failed_skill_view_is_not_recorded(self):
        # Breaks if: the status check moved after the skills write.
        self.call("error")
        self.call(None)
        self.assertEqual(self.events("skills"), [])


ANSWER = "In Python 3.11, asyncio.TaskGroup cancels the other tasks when one fails."


class Research(Env):
    """Facts are looked up, not recalled: remind before, flag an unsourced answer after."""

    def answers(self, need=None):
        return mock.patch.object(plugin.research, "needs_source", lambda text, **k: (need, 0.0))

    def test_off_by_default_asks_nothing_and_changes_nothing(self):
        with mock.patch.object(plugin.research, "needs_source") as needs:
            self.assertIsNone(
                plugin.pre_llm_call(
                    user_message="como uso o TaskGroup?", session_id="s", turn_id="t"
                )
            )
        needs.assert_not_called()

    def test_on_reminds_when_the_request_depends_on_facts(self):
        self.mode(research="on")
        with self.answers(need=0.97):
            out = plugin.pre_llm_call(
                user_message="como uso asyncio.TaskGroup no python 3.11?",
                session_id="s",
                turn_id="t",
            )
        self.assertIn("Do not answer from memory", out["context"])
        self.assertIn('agent_spawn(bot="research-bot"', out["context"])
        with self.answers(need=0.02):
            self.assertIsNone(
                plugin.pre_llm_call(user_message="good morning", session_id="s", turn_id="t2")
            )

    def test_runtime_notices_are_not_user_requests(self):
        # Covers: Hermes/mesh notices come in as a user message, but nobody asked anything.
        self.mode(research="on")
        notices = (
            "[IMPORTANT: Background process proc_1 exited (exit code 0).]",
            "[agent-mesh] helper-bot (helper-bot-1) done after 3m, 1 run(s).",
            "[ASYNC DELEGATION RESULT] ok",
            "[System: The active model for this chat has changed to x]",
            "  [STILL IN PROGRESS] still running",
        )
        with mock.patch.object(plugin.research, "needs_source") as needs:
            for i, text in enumerate(notices):
                with self.subTest(text=text):
                    self.assertIsNone(
                        plugin.pre_llm_call(user_message=text, session_id="s", turn_id=f"t{i}")
                    )
        needs.assert_not_called()

    def test_the_reminder_is_not_repeated_on_consecutive_turns(self):
        # Covers: the same reminder every turn becomes noise; it comes back after a pause of turns.
        self.mode(research="on")
        with self.answers(need=0.97):
            first = plugin.pre_llm_call(
                user_message="como uso o TaskGroup?", session_id="s", turn_id="t1"
            )
            second = plugin.pre_llm_call(
                user_message="e o timeout dele?", session_id="s", turn_id="t2"
            )
            other = plugin.pre_llm_call(
                user_message="e o timeout dele?", session_id="s2", turn_id="t1"
            )
        self.assertIn("Do not answer from memory", first["context"])
        self.assertIsNone(second)
        self.assertIn("Do not answer from memory", other["context"])
        with self.answers(need=0.97):
            for i in range(plugin.REMINDER_QUIET_TURNS):
                plugin.pre_llm_call(user_message="ok", session_id="s3", turn_id=f"q{i}")
        with self.answers(need=0.02):
            for i in range(plugin.REMINDER_QUIET_TURNS):
                plugin.pre_llm_call(user_message="ok", session_id="s", turn_id=f"z{i}")
        with self.answers(need=0.97):
            again = plugin.pre_llm_call(
                user_message="e o cancelamento?", session_id="s", turn_id="t9"
            )
        self.assertIn("Do not answer from memory", again["context"])

    def test_the_reminder_speaks_to_who_is_asking(self):
        self.assertEqual(plugin._role(), "main")
        root = Path(os.environ["HERMES_HOME"])
        with mock.patch.dict(os.environ, {"HERMES_MESH_AGENT_ID": "helper-bot"}):
            self.assertEqual(plugin._role(), "bot")
            self.assertIn('agent_request(bot="research-bot"', research.guidance(plugin._role()))
        with mock.patch.dict(
            os.environ,
            {
                "HERMES_HOME": str(root / "profiles" / "research-bot"),
                "HERMES_MESH_AGENT_ID": "research-bot",
            },
        ):
            self.assertEqual(plugin._role(), "research")
            self.assertNotIn("agent_request", research.guidance(plugin._role()))


class SearchLoopBreaker(Env):
    def test_search_files_is_blocked_after_threshold_in_same_turn(self):
        for i in range(plugin.MAX_SEARCHES_PER_TURN):
            res = plugin.pre_tool_call(
                "search_files", {"pattern": f"p{i}"}, session_id="s1", turn_id="t1"
            )
            self.assertIsNone(res)
        # 9th consecutive search in the same turn
        blocked = plugin.pre_tool_call(
            "search_files", {"pattern": "overflow"}, session_id="s1", turn_id="t1"
        )
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("Aegis loop breaker", blocked["message"])
        self.assertEqual(
            [(e["plugin"], e["ev"], e["reason"], e["tool"]) for e in self.refusals()],
            [("aegis", "block", "search_loop", "search_files")],
        )
        self.assertEqual([e for e in self.events("gates") if e["ev"] == "block"], [])

    def test_search_files_count_is_scoped_per_turn(self):
        for _ in range(plugin.MAX_SEARCHES_PER_TURN):
            self.assertIsNone(
                plugin.pre_tool_call(
                    "search_files", {"pattern": "p"}, session_id="s1", turn_id="t1"
                )
            )
        # New turn: independent counter
        self.assertIsNone(
            plugin.pre_tool_call("search_files", {"pattern": "p"}, session_id="s1", turn_id="t2")
        )


class StaleTestClaim(Env):
    ANSWER = "Rodei os testes e todos passam agora, tudo verde."

    def setUp(self):
        super().setUp()
        plugin._CHECKS.clear()
        self.addCleanup(plugin._CHECKS.clear)
        self.other = self.dir / "other"
        self.other.mkdir()
        (self.other / "m.py").write_text("x = 1\n")
        git_baseline(self.repo)
        git_baseline(self.other)
        self.mode(verify="on")
        self.asked = mock.Mock(return_value=(0.95, 0.0))
        for target, new in ((plugin.limits, "admit"), (plugin.verify, "claims_checks_pass")):
            p = mock.patch.object(
                target, new, (lambda shadow=False: (True, "ok")) if new == "admit" else self.asked
            )
            p.start()
            self.addCleanup(p.stop)

    def term(self, command, repo=None):
        args = {"command": command, "workdir": str(repo or self.repo)}
        plugin.pre_tool_call("terminal", args, "s", "t")
        plugin.post_tool_call("terminal", args, "s", "t", "ok")

    def write(self, name, repo=None):
        plugin.post_tool_call(
            "write_file", {"path": str((repo or self.repo) / name), "content": "y"}, "s", "t", "ok"
        )

    def answer(self):
        return plugin.transform_llm_output(response_text=self.ANSWER, session_id="s", turn_id="t9")

    def test_source_edit_after_a_test_flags_a_passing_claim(self):
        for runner in ("pytest -q", "go test ./...", "cargo test", "npm test", "make test"):
            with self.subTest(runner=runner):
                plugin._CHECKS.clear()
                self.term(runner)
                self.write("m.py")
                self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_doc_edit_after_a_test_is_not_stale(self):
        self.term("pytest")
        self.write("README.md")
        self.assertIsNone(self.answer())
        self.asked.assert_not_called()

    def test_edit_in_another_repo_is_not_stale(self):
        self.term("pytest")
        self.write("m.py", self.other)
        self.assertIsNone(self.answer())

    def test_running_the_test_again_after_the_edit_clears_it(self):
        self.term("pytest")
        self.write("m.py")
        self.term("pytest")
        self.assertIsNone(self.answer())

    def test_edit_before_the_test_is_not_stale(self):
        self.write("m.py")
        self.term("pytest")
        self.assertIsNone(self.answer())

    def test_edit_with_no_test_run_is_not_stale(self):
        self.term("ls")
        self.write("m.py")
        self.assertIsNone(self.answer())

    def shell(self, command):
        args = {"command": command, "workdir": str(self.repo)}
        plugin.pre_tool_call("terminal", args, "s", "t")
        subprocess.run(command, shell=True, cwd=self.repo, check=True, capture_output=True)
        plugin.post_tool_call("terminal", args, "s", "t", "ok")

    def test_a_check_that_ran_elsewhere_keeps_the_mark(self):
        a, b, w = self.dir / "a", self.other, self.repo
        a.mkdir()
        t = "t() { pytest; }; "
        for command in (  # bash runs pytest in <b> in all of them
            f"cd {a}; f() {{ cd {b} || cd {w}; }}; cd {w}; f; pytest",
            f"cd {a}; f() {{ cd {b}; false && cd {w}; }}; cd {w}; f; pytest",
            f"cd {a}; f() {{ cd {b}; cd {w} | cat; }}; cd {w}; f; pytest",
            f"{t}f() {{ false && cd {w}; }}; cd {b}; f; t",
            f"{t}f() {{ cd {w} | cat; }}; cd {b}; f; t",
            f"{t}cd {a}; f() {{ false && cd {w}; }}; cd {b}; f; t",
        ):
            with self.subTest(command):
                plugin._CHECKS.clear()
                self.term("pytest")
                self.write("m.py")
                self.term(command)
                self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_git_commit_after_a_passing_check_is_not_stale(self):
        (self.repo / "m.py").write_text("x = 2\n")
        self.term("pytest")
        self.shell("git -c user.email=t@t -c user.name=t commit -qam c")
        self.assertIsNone(self.answer())

    def test_git_checkout_after_a_passing_check_is_stale(self):
        (self.repo / "m.py").write_text("x = 2\n")
        self.term("pytest")
        self.shell("git checkout -q -- m.py")
        self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_a_shell_write_after_the_test_is_stale(self):
        self.term("pytest")
        self.term("sed -i s/1/2/ m.py")
        self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_a_claim_below_the_cut_is_not_flagged(self):
        self.asked.return_value = (verify.CLAIM_CUT - 0.01, 0.0)
        self.term("pytest")
        self.write("m.py")
        self.assertIsNone(self.answer())
        self.asked.assert_called_once()

    def test_verify_off_asks_nothing(self):
        self.term("pytest")
        self.write("m.py")
        self.mode(verify="off")  # state is stale; only the switch keeps the answer clean
        self.assertIsNone(self.answer())
        self.asked.assert_not_called()

    def echoed(self):
        return plugin.transform_llm_output(
            response_text=self.ANSWER + verify.FLAG, session_id="s", turn_id="t9"
        )

    def test_echoed_flag_on_a_flagged_turn_is_not_doubled(self):
        self.term("pytest")
        self.write("m.py")
        out = self.echoed()
        self.assertEqual(out, self.ANSWER + verify.FLAG)
        self.assertEqual(out.count("Aegis:"), 1)
        self.asked.assert_called_once()
        self.assertEqual(self.asked.call_args.args, (self.ANSWER,))

    def test_echoed_flag_on_an_unflagged_turn_is_stripped(self):
        self.term("ls")
        self.write("m.py")
        self.assertEqual(self.echoed(), self.ANSWER)

    def reply(self, text):
        return plugin.transform_llm_output(response_text=text, session_id="s", turn_id="t9")

    def test_paraphrased_flag_line_is_stripped_and_the_answer_loses_the_trailing_blank(self):
        self.term("ls")
        self.assertEqual(
            self.reply(self.ANSWER + "\n\n⚠️ Aegis: the code changed after the last test.\n"),
            self.ANSWER,
        )

    def test_flag_line_without_the_variation_selector_is_stripped(self):
        self.term("ls")
        self.assertEqual(
            self.reply(self.ANSWER + "\n\n⚠ Aegis: changed after the last run"), self.ANSWER
        )

    def test_an_answer_that_is_only_the_warning_gets_the_placeholder(self):
        self.term("ls")
        out = self.reply("⚠️ Aegis: aviso copiado")
        self.assertEqual(out, plugin.FLAG_ONLY_REPLY)
        self.assertTrue(out.strip())

    def test_aegis_prefix_inside_a_sentence_is_kept(self):
        self.term("ls")
        self.assertIsNone(self.reply("O prefixo ⚠️ Aegis: aparece no meio da frase."))

    def test_flag_copy_in_a_quote_is_stripped(self):
        self.term("ls")
        self.assertEqual(self.reply("Pronto.\n\n> " + verify.FLAG.strip()), "Pronto.")

    def test_flag_copy_in_a_list_item_is_stripped(self):
        self.term("ls")
        self.assertEqual(self.reply("Pronto.\n- " + verify.FLAG.strip()), "Pronto.")

    def test_flag_copy_inside_a_sentence_is_dropped(self):
        self.term("ls")
        out = self.reply("Pronto, veja " + verify.FLAG.strip() + " e siga.")
        self.assertIsNotNone(out)
        self.assertNotIn(verify.FLAG.strip(), out)

    def test_paraphrased_flag_wrapped_on_two_lines_is_stripped_whole(self):
        self.term("ls")
        text = (
            "Done.\n\n⚠️ Aegis: the code changed after the last test;\nrun it again before trusting"
        )
        self.assertEqual(self.reply(text), "Done.")

    def test_a_blank_line_ends_the_flag_copy(self):
        self.term("ls")
        out = self.reply(verify.FLAG.strip() + "\n\nReal answer.")
        self.assertIn("Real answer.", out)
        self.assertNotIn("Aegis:", out)

    def test_real_lines_glued_to_a_list_item_warning_survive(self):
        self.term("ls")
        out = self.reply("- ⚠️ Aegis: note\nThis is the real answer.\nMore real.")
        self.assertIn("This is the real answer.", out)
        self.assertIn("More real.", out)

    def test_next_list_item_after_a_warning_survives(self):
        self.term("ls")
        self.assertIn("2. real step", self.reply("1. ⚠️ Aegis: x\n2. real step"))

    def test_heading_and_code_after_a_warning_survive(self):
        self.term("ls")
        out = self.reply("Answer.\n⚠️ Aegis: x\n## Title\ncode")
        self.assertIn("## Title", out)
        self.assertIn("code", out)

    def test_lowercase_line_after_a_finished_warning_survives(self):
        self.term("ls")
        self.assertIn(
            "real answer in lowercase", self.reply("⚠️ Aegis: notice.\nreal answer in lowercase")
        )

    def test_a_lone_warning_line_before_the_real_answer_keeps_the_answer(self):
        self.term("ls")
        out = self.reply("⚠️ Aegis: note\nreal answer")
        self.assertIn("real answer", out)
        self.assertNotEqual(out, plugin.FLAG_ONLY_REPLY)

    def test_a_warning_line_inside_a_code_fence_keeps_the_code(self):
        self.term("ls")
        out = self.reply("text\n```\n⚠️ Aegis: in the code\nprint(1)\n```\nend")
        self.assertIn("print(1)", out)

    def test_a_copy_cut_at_a_comma_before_a_markdown_line_break_is_removed_whole(self):
        self.term("ls")
        for text in ("⚠️ Aegis: a,  \nb real", "⚠️ Aegis: a,\t\t\nb real"):
            with self.subTest(text=text):
                self.assertEqual(self.reply(text), plugin.FLAG_ONLY_REPLY)

    def test_a_copy_cut_at_a_dash_before_a_markdown_line_break_is_removed_whole(self):
        # Covers: the flag copy cut at a dash also comes out whole, no half is left.
        self.term("ls")
        for dash in ("-", "–", "—"):
            with self.subTest(dash=dash):
                self.assertEqual(self.reply(f"⚠️ Aegis: a{dash}  \nb real"), plugin.FLAG_ONLY_REPLY)

    def test_only_three_continuations_of_a_cut_copy_are_removed(self):
        # Covers: the copy broken over more than three lines stops being removed; the rest of the reply stays.
        self.term("ls")
        out = self.reply("⚠️ Aegis: a,\nb,\nc,\nd,\ne real")
        self.assertIn("e real", out)
        self.assertNotIn("b,", out)

    def test_an_uppercase_line_after_a_comma_does_not_continue_the_copy(self):
        # Covers: only a lowercase line continues the broken copy; uppercase is a real reply.
        self.term("ls")
        self.assertIn("B real", self.reply("⚠️ Aegis: a,\nB real"))

    def test_list_and_quote_without_a_warning_are_untouched(self):
        self.term("ls")
        self.assertIsNone(self.reply("Done.\n- item\n> quote"))

    def test_paraphrased_copy_on_a_stale_turn_leaves_one_true_flag(self):
        self.term("pytest")
        self.write("m.py")
        out = self.reply(self.ANSWER + "\n\n⚠️ Aegis: the code changed after the tests.")
        self.assertEqual(out, self.ANSWER + verify.FLAG)
        self.assertEqual(out.count("Aegis:"), 1)

    def test_is_check_takes_runners_of_several_languages_and_refuses_a_grep(self):
        for yes in (
            "pytest -q",
            "python -m pytest",
            "go test ./...",
            "cargo test",
            "cargo clippy",
            "npm test",
            "CI=1 npm test",
            "make test",
            "make check-all",
            "ruff check .",
            "cd hk-kody2 && for i in 1 2 3; do env -u PYTHONPATH python3 -m unittest tests.aegis.test_spawn_gate 2>&1 | tail -1; done",
            "uvx ruff@0.14.0 check hermes_kubernetes tests",
        ):
            self.assertTrue(verify.is_check(yes), yes)
        for no in (
            "bash run.sh",
            "grep pytest README",
            "echo pytest",
            "git commit -m test",
            "ls",
            "cat go.mod",
        ):
            self.assertFalse(verify.is_check(no), no)

    def test_check_run_from_a_non_repo_dir_with_cd_clears_the_repo_it_cd_into(self):
        outside = self.dir / "outside"
        outside.mkdir()
        self.term("pytest")
        self.write("m.py")
        self.term(f"cd {self.repo} && env -u X python3 -m pytest", repo=outside)
        self.assertIsNone(self.answer())

    def test_check_after_a_function_cd_to_the_same_folder_clears_the_mark(self):
        self.term("pytest")
        self.write("m.py")
        self.term(f"f() {{ cd {self.repo}; }}; f; pytest")
        self.assertIsNone(self.answer())

    def test_check_run_in_another_repo_after_the_edit_still_flags(self):
        self.term("pytest")
        self.write("m.py")
        self.term("pytest", repo=self.other)
        self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_check_behind_a_cd_it_cannot_follow_does_not_clear_the_mark(self):
        self.term("pytest")
        self.write("m.py")
        self.term('cd "$D" && pytest')
        self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_check_without_a_pre_call_snapshot_still_clears_the_mark(self):
        self.term("pytest")
        self.write("m.py")
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.repo)
        plugin.post_tool_call("terminal", {"command": "pytest"}, "s", "t", "ok")
        self.assertIsNone(self.answer())

    def post_without_snapshot(self, command, cwd):
        self.term("pytest")
        self.write("m.py")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(cwd)
        plugin.post_tool_call("terminal", {"command": command}, "s", "t", "ok")

    def test_cd_into_the_repo_with_no_snapshot_clears_it_from_a_non_repo_dir(self):
        outside = self.dir / "outside"
        outside.mkdir()
        self.post_without_snapshot(f"cd {self.repo} && pytest", outside)
        self.assertIsNone(self.answer())

    def test_cd_into_another_repo_with_no_snapshot_leaves_this_one_flagged(self):
        self.post_without_snapshot(f"cd {self.other} && pytest", self.repo)
        self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)

    def test_is_check_refuses_help_plans_and_a_format_that_rewrites(self):
        for yes in (
            "pytest -n 4",
            "uvx ruff@0.14.0 format --check x",
            "ruff check .",
            "timeout 5 pytest",
            "nohup pytest",
            "xargs pytest",
            "bash <<EOF\npytest\nEOF",
        ):
            self.assertTrue(verify.is_check(yes), yes)
        for no in (
            "pytest --help",
            "pytest -h",
            "pytest --version",
            "cargo test -V",
            "pytest --collect-only",
            "pytest --co",
            "go test --dry-run",
            "make -n test",
            "make --just-print test",
            "make --recon test",
            "ruff format .",
            "uvx ruff@0.14.0 format x",
            "pytest -V",
            "mvn --version",
        ):
            self.assertFalse(verify.is_check(no), no)

    def test_maven_show_version_still_builds(self):
        for yes in ("mvn -V test", "./mvnw -V test"):
            self.assertTrue(verify.is_check(yes), yes)


class ResearchBot(Env):
    def test_bot_for_reads_only_the_research_entry_of_aegis_bots(self):
        for value, want in (
            ("", None),
            ("reviewer=r-bot", None),
            ("reviewer=r-bot, research=res-bot", "res-bot"),
            ("research=", None),
        ):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"AEGIS_BOTS": value}):
                self.assertEqual(research.bot_for(), want)

    def test_guidance_points_at_the_research_bot_when_there_is_one(self):
        with mock.patch.dict(os.environ, {"AEGIS_BOTS": "research=res-bot"}):
            self.assertIn('agent_spawn(bot="res-bot"', research.guidance("main"))
            self.assertIn('agent_request(bot="res-bot"', research.guidance("bot"))
        with mock.patch.dict(os.environ, {"AEGIS_BOTS": ""}):
            self.assertNotIn("agent_", research.guidance("main"))
