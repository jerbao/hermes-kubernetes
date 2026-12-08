"""The Hermes adapter: hooks registered, modes respected, nothing leaves the repo, nothing installed."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.core import client, switches  # noqa: E402
from aegis.gates import audit, bots, evidence, followup, research, verify
from aegis.fundamentum import terminal as workspace  # noqa: E402
from .test_gates import fake_ask, git_baseline  # noqa: E402


class Env(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent, prefix=".gate-")
        self.addCleanup(t.cleanup)
        self.dir = Path(os.path.realpath(t.name))
        plugin._drain_shadow()      # a shadow worker of the previous test must not write into this one's HERMES_HOME
        env = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME", "OPENROUTER_API_KEY")}
        env["HERMES_HOME"] = str(self.dir / "hermes")
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        before = set(threading.enumerate())

        def settle_workers():     # LIFO: runs before the env is restored
            # a non-shadow worker (a deliberately slow model) is not in _SHADOW and writes its rec late
            plugin._drain_shadow()
            for worker in set(threading.enumerate()) - before:
                worker.join(3)

        self.addCleanup(settle_workers)
        evidence.forget_all()
        self.addCleanup(evidence.forget_all)
        plugin._PENDING.clear()
        plugin._GATE_WORKERS.clear()
        plugin._SEARCH_COUNTS.clear()
        plugin._REQUESTS.clear()
        plugin._RESEARCHED.clear()
        plugin._REMINDED.clear()
        plugin._LAST.clear()
        plugin._SPAWNED.clear()
        plugin._TOOL_RECS.clear()
        plugin._TOOL_HINTS.clear()
        # _MIDDLEWARE is global: a test that calls register() on a Mock leaves it set for the next one
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        p = mock.patch.object(plugin, "_WORKSPACE", None)       # this machine, even if a test registered
        p.start()
        self.addCleanup(p.stop)
        switches.configure(None)
        self.addCleanup(switches.configure, None)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        (self.repo / "m.py").write_text("x = 1\n")

    def mode(self, **modes):
        for feature, value in modes.items():
            switches.set_mode(feature, value)

    def events(self, prefix):
        return list(audit.read(prefix))

    def edit(self):
        return plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py"), "content": "y"}, "s", "t")


class Registration(unittest.TestCase):
    def setUp(self):
        # register() on a Mock: hasattr(ctx, "register_middleware") is True, so _MIDDLEWARE is set
        # globally and leaks into the next test
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)

    def test_the_six_hooks_are_registered_and_nothing_else(self):
        seen = {}
        ctx = mock.Mock(register_hook=lambda name, fn: seen.__setitem__(name, fn))
        plugin.register(ctx)
        self.assertEqual(sorted(seen), ["post_tool_call", "pre_llm_call", "pre_tool_call", "subagent_start",
                                        "transform_llm_output", "transform_tool_result"])

    def test_the_manifest_lists_the_same_hooks_and_a_real_entry_point(self):
        text = (ROOT / "plugin.yaml").read_text()
        for hook in ("pre_llm_call", "pre_tool_call", "post_tool_call", "subagent_start", "transform_llm_output",
                     "transform_tool_result"):
            self.assertIn(f"- {hook}", text)

    def test_nothing_in_the_repo_installs_itself(self):
        for path in [p for d in (ROOT, ROOT / "core", ROOT / "gates") for p in d.glob("*.py")]:
            src = path.read_text()
            for forbidden in ("plugins/jev", "shutil.copy", "os.symlink", ".hermes/plugins"):
                self.assertNotIn(forbidden, src, f"{path.name}: {forbidden}")
            # config.yaml may only be READ, and only inside bots._members_from_config
            body = ""
            if path.name == "bots.py":
                body = src.split("def _members_from_config")[1].split("\ndef ")[0]
                src = src.replace(body, "")
            self.assertNotIn("config.yaml", src, f"{path.name}: config.yaml outside _members_from_config")
            import re
            self.assertIsNone(re.search(r"write_|open\([^)]*['\"][wa]|dump\(|replace\(|unlink|rename", body), body)

    def test_every_hook_name_exists_in_this_hermes_when_its_source_is_around(self):
        import importlib.util
        spec = importlib.util.find_spec("hermes_cli")
        source = Path(spec.origin).parent / "plugins.py" if spec and spec.origin else \
            Path.home() / ".hermes/.local/dev-source/hermes_cli/plugins.py"
        if not source.exists():
            self.skipTest("hermes source not on this machine")
        text = source.read_text()
        for hook in ("pre_llm_call", "pre_tool_call", "post_tool_call", "subagent_start", "transform_llm_output"):
            self.assertIn(f'"{hook}"', text)


class Gates(Env):
    def test_off_by_default_so_nothing_is_blocked(self):
        self.assertIsNone(self.edit())

    def test_shadow_allows_but_records_what_it_would_have_blocked(self):
        self.mode(gates="shadow")
        self.assertIsNone(self.edit())
        self.assertEqual([e["ev"] for e in self.events("gates")], ["would_block"])

    def test_on_blocks_with_the_hook_shape_and_records_it(self):
        self.mode(gates="on")
        out = self.edit()
        self.assertEqual(out["action"], "block")
        self.assertIn("CodeGraph", out["message"])
        self.assertEqual([e["ev"] for e in self.events("gates")], ["block"])

    def test_the_audit_line_holds_no_path_and_no_command(self):
        self.mode(gates="on")
        self.edit()
        self.assertEqual(set(self.events("gates")[0]), {"ev", "tool", "reason", "s", "t"})

    def test_codegraph_evidence_persists_across_recent_turns_in_same_session(self):
        self.mode(gates="on")
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "s", "t1", "ok")
        # same turn
        self.assertIsNone(self.edit())
        # subsequent turn in same session retains coverage
        self.assertIsNone(plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py")}, "s", "t2"))
        # a different session is still blocked
        self.assertEqual(plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py")}, "s_other", "t1")["action"], "block")

    def test_an_unindexed_root_does_not_count_until_search_files_covers_it(self):
        self.mode(gates="on")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "s", "t", "ok")
        self.assertEqual(self.edit()["action"], "block")
        plugin.post_tool_call("search_files", {"path": str(self.repo), "pattern": "x"}, "s", "t", "ok")
        self.assertIsNone(self.edit())

    def test_a_failed_tool_call_records_nothing(self):
        self.mode(gates="on")
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "s", "t", "error")
        self.assertEqual(self.edit()["action"], "block")

    def test_a_subagent_inherits_the_parent_turn(self):
        self.mode(gates="on")
        (self.repo / ".codegraph").mkdir()
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "parent", "t1", "ok")
        plugin.subagent_start(parent_session_id="parent", child_session_id="child", parent_turn_id="t1")
        self.assertIsNone(plugin.pre_tool_call("write_file", {"path": str(self.repo / "m.py")}, "child", "x"))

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


class GateStall(Env):
    """The gate check runs in a worker: a hung terminal must not hold the turn forever."""

    def test_a_stuck_check_lets_the_call_through_and_records_a_stall(self):
        # Cobre: a checagem não responde a tempo; a chamada passa e o audit marca 'stalled'.
        # Derruba: um pre_tool_call que trava o turno (ou o Hermes) esperando a checagem.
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
            release.wait(30)      # a checagem não termina: bounded, so a broken wait cannot hang the test
            return plugin.gate.ALLOW

        with mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2), \
                mock.patch.object(plugin.gate, "check", side_effect=stuck):
            started = time.monotonic()
            out = self.edit()
            elapsed = time.monotonic() - started
            self.assertTrue(entered.wait(5), "the worker never reached the check")
        workers.extend(plugin._GATE_WORKERS)
        self.assertIsNone(out)
        # The check was still running when the hook gave up: it did not wait for the verdict.
        self.assertTrue(workers and workers[0].is_alive(), "the hook waited for the stuck check")
        self.assertLess(elapsed, 20.0)     # nowhere near the 30 s Hermes allows the hook
        events = self.events("gates")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ev"], "stalled")
        self.assertEqual(set(events[0]), {"ev", "tool", "s", "t"})
        self.assertEqual((events[0]["tool"], events[0]["s"], events[0]["t"]), ("write_file", "s", "t"))

    def test_a_normal_check_still_blocks_through_the_gate_worker(self):
        # Cobre: a checagem que responde a tempo continua bloqueando, agora dentro da thread nova.
        # Derruba: um caminho novo que devolve a resposta errada (ou deixa passar) na thread.
        # O prazo é folgado: a checagem real roda o git e a máquina está carregada.
        self.mode(gates="on")
        real = plugin.gate.check
        where = []

        def spy(*a, **k):
            where.append(threading.current_thread())
            return real(*a, **k)

        with mock.patch.object(plugin, "GATE_WAIT_SECONDS", 15.0), \
                mock.patch.object(plugin.gate, "check", side_effect=spy):
            out = self.edit()
        self.assertEqual(out["action"], "block")
        self.assertTrue(where)
        self.assertIsNot(where[0], threading.current_thread())

    def test_an_exception_in_the_gate_worker_reaches_the_caller(self):
        # Cobre: exceção na checagem continua propagando como antes, e não vira 'stalled'.
        # Derruba: a thread engolindo a exceção e devolvendo um bloqueio/None silencioso.
        self.mode(gates="on")
        with mock.patch.object(plugin, "GATE_WAIT_SECONDS", 10.0), \
                mock.patch.object(plugin.gate, "check", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.edit()
        self.assertEqual(self.events("gates"), [])

    def test_three_stuck_gate_workers_stop_the_next_check(self):
        # Cobre: com MAX_STUCK_GATES checagens penduradas a próxima nem é iniciada e a chamada passa.
        # Derruba: um worker novo a cada chamada, mesmo com a tabela cheia de checagens presas.
        self.mode(gates="on")
        release = threading.Event()
        stuck = []
        for _ in range(plugin.MAX_STUCK_GATES):
            worker = threading.Thread(target=lambda: release.wait(30), daemon=True)
            worker.start()
            stuck.append(worker)

        def cleanup():
            release.set()
            for worker in stuck:
                worker.join(5)

        self.addCleanup(cleanup)
        plugin._GATE_WORKERS[:] = stuck
        with mock.patch.object(plugin, "GATE_WAIT_SECONDS", 0.2), \
                mock.patch.object(plugin.gate, "check") as check:
            out = self.edit()
        self.assertIsNone(out)
        check.assert_not_called()
        events = self.events("gates")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ev"], "stalled")
        self.assertEqual(events[0]["tool"], "write_file")

    def test_finished_gate_workers_leave_the_table(self):
        # Cobre: workers que terminaram saem de _GATE_WORKERS na chamada seguinte.
        # Derruba: a tabela acumulando threads mortas (cada worker preso para sempre).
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
        self.assertEqual([(e["ev"], e["n"]) for e in self.events("verify")], [("uncovered_change", 1)])

    def test_nothing_is_reported_when_the_file_was_covered(self):
        git_baseline(self.repo)
        self.mode(gates="on", verify="on")
        evidence.record("s", "t", "codegraph", str(self.repo))
        self.run_command("python3 fix.py", lambda: (self.repo / "m.py").write_text("x = 2\n"))
        self.assertEqual(self.events("verify"), [])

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
                plugin.pre_tool_call("terminal", {"command": "ls", "workdir": str(self.repo)}, "s", str(i))
        self.assertLessEqual(len(plugin._PENDING), 256)


class BotAdvice(Env):
    def run_hook(self, probs, **kw):
        real = bots.rank
        with mock.patch.object(plugin.bots, "rank", lambda text, **k: real(text, ask=fake_ask(probs), **k)):
            out = plugin.pre_llm_call(user_message=kw.get("text", "please review this diff"),
                                      session_id="s", turn_id="t")
            plugin._drain_shadow()
            return out

    def test_off_by_default_and_nothing_is_sent(self):
        with mock.patch.object(plugin.bots, "rank") as rank:
            self.assertIsNone(plugin.pre_llm_call(user_message="hi", session_id="s", turn_id="t"))
        rank.assert_not_called()

    def test_shadow_records_the_ranking_but_adds_nothing_to_the_prompt(self):
        self.mode(bots="shadow")
        self.assertIsNone(self.run_hook({"reviewer-bot": 0.9}))
        rec = [e for e in self.events("bots") if e["ev"] == "rec"]
        self.assertEqual(rec[0]["picks"]["reviewer-bot"], 0.9)

    def test_on_injects_a_recommendation_that_says_it_is_one(self):
        self.mode(bots="on")
        out = self.run_hook({"reviewer-bot": 0.9})
        self.assertIn("reviewer-bot", out["context"])
        self.assertIn("not a requirement", out["context"])

    def test_on_with_nothing_above_the_bar_injects_nothing(self):
        self.mode(bots="on")
        self.assertIsNone(self.run_hook({}))

    def test_using_a_recommended_bot_is_counted(self):
        self.mode(bots="on", gates="off")
        self.run_hook({"reviewer-bot": 0.9})
        plugin.post_tool_call("terminal", {"command": "hermes -p reviewer-bot chat -Q --query-file /tmp/x"}, "s", "t", "ok")
        plugin.post_tool_call("terminal", {"command": "hermes -p unknown chat"}, "s", "t", "ok")
        self.assertEqual(followup.report()["reviewer-bot"], {"recommended": 1, "followed": 1, "unprompted": 0, "follow_rate": 1.0, "brier_score": 0.01, "ece": 0.1})

    def test_a_failure_of_the_model_never_reaches_the_turn(self):
        self.mode(bots="on")
        real = bots.rank
        def boom(text, **k):
            return real(text, ask=mock.Mock(side_effect=client.DecisionError("timeout")), **k)
        with mock.patch.object(plugin.bots, "rank", boom):
            self.assertIsNone(plugin.pre_llm_call(user_message="review", session_id="s", turn_id="t"))

    def test_a_slow_model_cannot_hold_the_turn_past_its_wait(self):
        self.mode(bots="on")
        real = bots.rank
        def slow(text, **k):
            time.sleep(1.0)
            return real(text, ask=fake_ask({"reviewer-bot": 0.9}), **k)
        with mock.patch.object(plugin, "BOT_WAIT_SECONDS", 0.05), mock.patch.object(plugin.bots, "rank", slow):
            t0 = time.monotonic()
            self.assertIsNone(plugin.pre_llm_call(user_message="review", session_id="s", turn_id="t"))
        self.assertLess(time.monotonic() - t0, 0.9)

    def test_the_brakes_stop_the_call_and_say_why(self):
        self.mode(bots="on")
        limits_dir = switches.state_dir(True)
        limits_dir.mkdir(parents=True, exist_ok=True)
        (limits_dir / "limits.json").write_text('{"rpm": 0}')
        with mock.patch.object(plugin.bots, "rank") as rank:
            self.assertIsNone(plugin.pre_llm_call(user_message="review", session_id="s", turn_id="t"))
        rank.assert_not_called()
        self.assertEqual(self.events("bots-skip")[0]["why"], "skipped_rate")

    def test_content_blocks_are_read_and_empty_messages_are_ignored(self):
        self.assertEqual(plugin._text([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]), "a b")
        self.assertEqual(plugin._text(None), "")
        self.mode(bots="on")
        with mock.patch.object(plugin.bots, "rank") as rank:
            self.assertIsNone(plugin.pre_llm_call(user_message="   ", session_id="s", turn_id="t"))
        rank.assert_not_called()


class SkillSelectionPluginHook(Env):
    def setUp(self):
        super().setUp()
        self.skills = [
            {"name": "hunting-dcsync", "category": "security/active-directory", "description": "hunt dcsync"},
            {"name": "test-driven-development", "category": "dev/testing", "description": "write tests"},
        ]
        plugin._SKILLS_OVERRIDE = self.skills

    def tearDown(self):
        plugin._SKILLS_OVERRIDE = None
        super().tearDown()

    def test_skills_off_by_default(self):
        with mock.patch.object(plugin.skills_tree, "traverse_beam_search") as trav:
            out = plugin.pre_llm_call(user_message="audit AD", session_id="s", turn_id="t")
        trav.assert_not_called()
        self.assertIsNone(out)

    def test_skills_shadow_records_without_injecting_to_context(self):
        self.mode(skills="shadow")
        fake_res = plugin.skills_tree.TreeSelectionResult(
            selected=[plugin.skills_tree.SelectedSkill("hunting-dcsync", "hunting-dcsync", "hunt dcsync", 0.95, [], {})],
            separation=2.0, total_calls=2, catalog_hash="dummy", latency_ms=10, cost=0.00001, ok=True
        )
        with mock.patch.object(plugin.skills_tree, "traverse_beam_search", return_value=fake_res):
            out = plugin.pre_llm_call(user_message="audit AD", session_id="s", turn_id="t")
            plugin._drain_shadow()
        self.assertIsNone(out)
        events = self.events("skills")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["selected"], ["hunting-dcsync"])

    def test_skills_on_injects_recommendations_into_context(self):
        self.mode(skills="on")
        fake_res = plugin.skills_tree.TreeSelectionResult(
            selected=[plugin.skills_tree.SelectedSkill("hunting-dcsync", "hunting-dcsync", "hunt dcsync", 0.95, [], {})],
            separation=2.0, total_calls=2, catalog_hash="dummy", latency_ms=10, cost=0.00001, ok=True
        )
        with mock.patch.object(plugin.skills_tree, "traverse_beam_search", return_value=fake_res):
            out = plugin.pre_llm_call(user_message="audit AD", session_id="s", turn_id="t")
        self.assertIsNotNone(out)
        self.assertIn("hunting-dcsync (score=0.95)", out["context"])
        self.assertIn("Aegis - skills recommended by beam search:", out["context"])

    def test_both_bots_and_skills_combine_in_context_when_both_on(self):
        self.mode(bots="on", skills="on")
        fake_ranking = plugin.bots.Ranking(
            picks=[plugin.bots.Pick("reviewer-bot", 0.95, "code review")],
            ok=True, latency_ms=10, cost=0.00001, review_depth="medium"
        )
        fake_skill_res = plugin.skills_tree.TreeSelectionResult(
            selected=[plugin.skills_tree.SelectedSkill("hunting-dcsync", "hunting-dcsync", "hunt dcsync", 0.95, [], {})],
            separation=2.0, total_calls=2, catalog_hash="dummy", latency_ms=10, cost=0.00001, ok=True
        )
        with mock.patch.object(plugin.bots, "rank", return_value=fake_ranking), \
             mock.patch.object(plugin.skills_tree, "traverse_beam_search", return_value=fake_skill_res):
            out = plugin.pre_llm_call(user_message="audit AD", session_id="s", turn_id="t")
        self.assertIn("reviewer-bot", out["context"])
        self.assertIn("hunting-dcsync", out["context"])


class SkillTreeOffTurnPath(Env):
    """The catalog walk (6-65s on CephFS) never blocks a turn and only runs when something moved."""

    def setUp(self):
        super().setUp()
        plugin._SKILLS_OVERRIDE = None
        plugin._TREE = None
        plugin._DIRTY.clear()
        plugin._CHECKING["running"] = False
        self.skills_dir = Path(os.environ["HERMES_HOME"]) / "skills"
        (self.skills_dir / "a").mkdir(parents=True)
        (self.skills_dir / "a" / "SKILL.md").write_text("---\nname: a\ndescription: x\n---\n")

    def tearDown(self):
        plugin._TREE = None
        plugin._DIRTY.clear()
        super().tearDown()

    def settle(self):
        for _ in range(250):
            if not plugin._CHECKING["running"]:
                return
            time.sleep(0.02)
        self.fail("background check never finished")

    def turn(self):
        tree = plugin._current_tree()
        self.settle()
        return tree

    def walks(self, before):
        walk = mock.patch.object(plugin.skills_tree, "discover_skills", wraps=plugin.skills_tree.discover_skills)
        with walk as spy:
            before()
            self.turn()
        return spy.call_count

    def test_turn_uses_stale_manifest_and_walks_in_background(self):
        old = plugin.skills_tree.build_tree_from_skills([{"name": "old-skill", "description": "x"}])
        plugin.skills_tree.save_manifest(old)  # dirs_sig="" -> stale
        gate = threading.Event()

        def slow_walk(*_a, **_k):
            gate.wait(5)
            return [{"name": "new-skill", "description": "y"}]

        with mock.patch.object(plugin.skills_tree, "discover_skills", side_effect=slow_walk):
            box = {}
            turn = threading.Thread(target=lambda: box.update(t=plugin._current_tree()), daemon=True)
            turn.start()
            turn.join(0.5)
            self.assertFalse(turn.is_alive(), "turn blocked on the catalog walk")
            self.assertEqual(box["t"].catalog_hash, old.catalog_hash)
            gate.set()
            self.settle()
        self.assertNotEqual(plugin._current_tree().catalog_hash, old.catalog_hash)

    def test_unchanged_catalog_is_never_walked_again(self):
        self.turn()  # first walk builds the manifest with its folder signature
        self.assertIsNotNone(plugin._TREE)
        self.assertEqual(self.walks(lambda: None), 0)
        self.assertEqual(self.walks(lambda: None), 0)

    def test_added_skill_folder_triggers_one_walk(self):
        self.turn()
        def add():
            (self.skills_dir / "b").mkdir()
            (self.skills_dir / "b" / "SKILL.md").write_text("---\nname: b\ndescription: y\n---\n")
            st = os.stat(self.skills_dir)  # some filesystems keep ns-coarse mtimes: force a move
            os.utime(self.skills_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        self.assertEqual(self.walks(add), 1)
        self.assertEqual(plugin._TREE.total_skills, 2)
        self.assertEqual(self.walks(lambda: None), 0)

    def test_usage_file_rewrite_triggers_no_walk(self):
        self.turn()
        def bump_usage():  # Hermes rewrites skills/.usage.json by rename on every skill_view
            tmp = self.skills_dir / ".usage.json.tmp"
            tmp.write_text("{}")
            os.replace(tmp, self.skills_dir / ".usage.json")
            st = os.stat(self.skills_dir)
            os.utime(self.skills_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        self.assertEqual(self.walks(bump_usage), 0)

    def test_reading_a_skill_marks_nothing(self):
        self.turn()
        def read():
            plugin.post_tool_call(tool_name="skill_view", args={"name": "a", "file_path": "SKILL.md"},
                                  session_id="s", turn_id="t", status="ok")
            plugin.post_tool_call(tool_name="read_file", args={"path": str(self.skills_dir / "a" / "SKILL.md")},
                                  session_id="s", turn_id="t", status="ok")
        self.assertEqual(self.walks(read), 0)

    def test_agent_skill_edit_marks_dirty(self):
        self.turn()
        def edit():
            plugin.post_tool_call(tool_name="patch", args={"path": str(self.skills_dir / "a" / "SKILL.md")},
                                  session_id="s", turn_id="t", status="ok")
        self.assertEqual(self.walks(edit), 1)

    def test_first_run_without_manifest_skips_turn(self):
        self.mode(skills="on")
        with mock.patch.object(plugin.skills_tree, "discover_skills", return_value=[]), \
             mock.patch.object(plugin.skills_tree, "traverse_beam_search") as trav:
            self.assertIsNone(plugin.pre_llm_call(user_message="audit AD", session_id="s", turn_id="t"))
            self.settle()
        trav.assert_not_called()


class SlashCommands(Env):
    def test_commands_registered_with_context(self):
        cmds = {}
        ctx = mock.Mock(
            register_hook=mock.Mock(),
            register_command=lambda name, fn, **kw: cmds.__setitem__(name, fn),
        )
        plugin.register(ctx)
        self.assertEqual(sorted(cmds), ["aegis-report", "aegis-reset", "aegis-shadow-off", "aegis-shadow-on",
                                        "aegis-status"])

    def test_cmd_status_outputs_features_and_limits(self):
        text = plugin.cmd_status()
        self.assertIn("Aegis status:", text)
        self.assertIn("gates", text)
        self.assertIn("bots", text)
        self.assertIn("skills", text)
        self.assertIn("verify", text)
        self.assertIn("Limits:", text)

    def test_cmd_shadow_on_and_off(self):
        out_on = plugin.cmd_shadow_on()
        self.assertIn("shadow mode on", out_on)
        self.assertEqual(switches.mode("gates"), "shadow")
        self.assertEqual(switches.mode("bots"), "shadow")
        self.assertEqual(switches.mode("skills"), "shadow")
        self.assertEqual(switches.mode("verify"), "on")

        out_off = plugin.cmd_shadow_off()
        self.assertIn("every feature off", out_off)
        for f in plugin.FEATURES:
            self.assertEqual(switches.mode(f), "off")

    def test_cmd_report_formats_metrics_or_empty_notice(self):
        self.assertIn("no recommendation recorded", plugin.cmd_report())
        followup.recommended("s", "t1", {"helper-bot": 0.9})
        followup.used("s", "t1", "helper-bot")
        rep = plugin.cmd_report()
        self.assertIn("Aegis report", rep)
        self.assertIn("helper-bot", rep)
        self.assertIn("brier", rep)

class Isolation(unittest.TestCase):
    def test_importing_the_plugin_touches_no_file_outside_the_repo(self):
        home = Path.home() / ".hermes" / "aegis"
        before = home.exists()
        __import__("importlib").reload(plugin)
        self.assertEqual(home.exists(), before)


class CarryOver(Env):
    """A request too short to rank ("feito?") keeps the session's last ranking, without a model call."""

    def turn(self, text, session="s", turn="t", history=None, probs=None):
        real = bots.rank
        self.calls = getattr(self, "calls", [])
        fake = fake_ask(probs if probs is not None else {"reviewer-bot": 0.9}, self.calls)
        with mock.patch.object(plugin.bots, "rank", lambda t, **k: real(t, ask=fake, **k)):
            out = plugin.pre_llm_call(user_message=text, session_id=session, turn_id=turn,
                                      conversation_history=history)
            plugin._drain_shadow()
        return out

    def recs(self, turn):
        return [e["picks"] for e in self.events("bots") if e.get("ev") == "rec" and e["t"] == turn]

    def test_a_short_request_reuses_the_last_ranking_without_calling_the_model(self):
        # Cobre: "feito?" regrava o rec do turno anterior. Derruba: classificar (e pagar) todo "sim"/"feito?".
        self.mode(bots="shadow")
        self.turn("please review this diff", turn="t1")
        n = len(self.calls)
        self.turn("feito?", turn="t2")
        self.assertEqual(len(self.calls), n)
        self.assertEqual(self.recs("t2"), self.recs("t1"))
        self.assertEqual(self.recs("t2")[0]["reviewer-bot"], 0.9)

    def test_on_gives_the_same_advice_again(self):
        self.mode(bots="on")
        first = self.turn("please review this diff", turn="t1")
        self.assertIn("reviewer-bot", first["context"])
        self.assertEqual(self.turn("feito?", turn="t2"), first)

    def test_the_advice_comes_back_once_and_the_second_short_request_gets_none(self):
        # Derruba: remover `if last.get("repeated"): return []` (o aviso repetido a cada "feito?").
        self.mode(bots="on")
        self.turn("please review this diff", turn="t1")
        n = len(self.calls)
        self.assertIn("reviewer-bot", self.turn("feito?", turn="t2")["context"])
        self.assertIsNone(self.turn("feito?", turn="t3"))
        self.assertEqual(len(self.calls), n)

    def test_carried_recs_stay_out_of_the_signal(self):
        # Derruba: signal() contando o rec carried (n=2 em vez de 1).
        self.mode(bots="shadow")
        self.turn("please review this diff", turn="t1")
        self.turn("feito?", turn="t2")
        self.assertEqual(len([e for e in self.events("bots") if e.get("ev") == "rec"]), 2)
        self.assertEqual(followup.signal()["bots"]["n"], 1)

    def test_a_bot_started_on_a_carried_turn_is_not_unprompted(self):
        # Derruba: tirar `+ carried` do unprompted_bot_uses (o spawn recomendado contaria como espontâneo).
        self.mode(bots="shadow")
        self.turn("please review this diff", turn="t1")
        self.turn("feito?", turn="t2")
        plugin.post_tool_call("agent_spawn", {"bot": "reviewer-bot"}, "s", "t2", "ok")
        sig = followup.signal()
        self.assertEqual(sig["unprompted_bot_uses"], 0)
        self.assertEqual(sig["bots"]["n"], 1)

    def test_a_new_session_has_nothing_to_carry_so_the_short_request_is_ranked(self):
        # Derruba: devolver advice vazio/None quando a sessão não tem classificação (o guard de _carry_over).
        self.mode(bots="shadow")
        self.turn("please review this diff", session="s1")
        n = len(self.calls)
        self.turn("feito?", session="s2")
        self.assertEqual(len(self.calls), n + 1)
        self.assertEqual([e["s"] for e in self.events("bots") if e.get("ev") == "rec"], ["s1", "s2"])

    def test_a_session_with_only_a_failed_ranking_is_still_ranked(self):
        # Cobre: _LAST existe mas sem picks/selected -> None. Derruba: remover o `if not (picks or selected)`.
        self.mode(bots="shadow")
        plugin._remember("s", unrelated=1)
        self.turn("feito?")
        self.assertEqual(len(self.calls), 1)


class ContextForRanking(CarryOver):
    HISTORY = [{"role": "user", "content": "u"},
               {"role": "assistant", "content": "START" + "a" * 600 + "END-MARK"}]

    def test_bots_see_the_end_of_the_last_reply_and_research_does_not(self):
        # Cobre: _with_context só para bots/skills. Derruba: passar `ranked` também ao research.
        self.mode(bots="shadow", research="on")
        seen = []
        with mock.patch.object(plugin.research, "needs_source",
                               side_effect=lambda t, **k: (seen.append(t), (0.0, 0.0))[1]):
            self.turn("please review this diff", history=self.HISTORY)
        sent = self.calls[0][0]
        self.assertIn("Assistant's previous reply (end):", sent)
        self.assertIn("END-MARK", sent)
        self.assertNotIn("START", sent)         # only the last CONTEXT_CHARS
        self.assertEqual(seen, ["please review this diff"])


class DefaultSpecs(Env):
    def test_tester_bot_bg_has_its_own_question(self):
        active = bots.get_active_bots()
        self.assertIn("tester-bg-bot", active)
        self.assertNotIn("specifically require or benefit", active["tester-bg-bot"]["when"])
        self.assertNotEqual(active["tester-bg-bot"]["when"], active["tester-bot"]["when"])


class FollowSignal(Env):
    def test_signal_counts_bot_tool_and_skill_follows_and_unprompted_uses(self):
        followup.recommended("s", "t1", {"reviewer-bot": 0.8, "research-bot": 0.3})   # followed; 0.3 is under the bar
        plugin.post_tool_call("agent_spawn", {"bot": "reviewer-bot"}, "s", "t1", "ok")
        followup.recommended("s", "t5", {"reviewer-bot": 0.9})                    # ignored
        followup.tool_recommended("s", "t2", "tester-bot", "patch")           # followed
        plugin.post_tool_call("agent_spawn", {"bot": "tester-bot"}, "s", "t2", "ok")
        audit.write("skills", {"ev": "selection", "s": "s", "t": "t3", "why": "x", "selected": ["nome"]})
        plugin.post_tool_call("skill_view", {"name": "categoria/nome"}, "s", "t3", "ok")
        plugin.post_tool_call("agent_spawn", {"bot": "research-bot"}, "s", "t4", "ok")   # nobody asked
        sig = followup.signal()
        self.assertEqual(sig["bots"], {"n": 2, "followed": 1, "rate": 0.5})
        self.assertEqual(sig["tool"], {"n": 1, "followed": 1, "rate": 1.0})
        self.assertEqual(sig["skills"], {"n": 1, "followed": 1, "rate": 1.0})
        self.assertEqual(sig["unprompted_bot_uses"], 1)


class SkillSignal(Env):
    def selection(self, turn, **extra):
        audit.write("skills", {"ev": "selection", "s": "s", "t": turn, "why": "x", "selected": ["nome"], **extra})

    def test_a_carried_selection_is_not_counted(self):
        self.selection("t1")
        self.selection("t2", carried=True)
        self.assertEqual(followup.signal()["skills"]["n"], 1)

    def test_a_selection_older_than_the_window_is_not_counted_but_one_without_ts_is(self):
        now = time.time()
        self.selection("t1", ts=now - 10 * 86400)
        self.selection("t2")                      # no ts: inside the window
        self.selection("t3", ts=now - 86400)
        self.assertEqual(followup.signal(days=7, now=now)["skills"]["n"], 2)


class ToolRecommendation(Env):
    def call(self, tool, args, turn="t", cid="c1"):
        plugin.post_tool_call(tool, args, "s", turn, "ok", tool_call_id=cid)
        return plugin.transform_tool_result(result="out", session_id="s", turn_id=turn, tool_call_id=cid)

    def tool_recs(self):
        return [(e["bot"], e["tool"]) for e in self.events("bots") if e.get("ev") == "tool_rec"]

    def test_shadow_records_but_never_touches_the_result(self):
        self.mode(bots="shadow")
        self.assertIsNone(self.call("patch", {"path": "tests/test_x.py"}))
        self.assertEqual(self.tool_recs(), [("tester-bot", "patch")])

    def test_on_appends_the_hint_to_that_calls_result(self):
        self.mode(bots="on")
        out = self.call("patch", {"path": "tests/test_x.py"})
        self.assertTrue(out.startswith("out"))
        self.assertIn("tester-bot", out[3:])
        self.assertIsNone(plugin.transform_tool_result(result="out", session_id="s", turn_id="t",
                                                       tool_call_id="other"))

    def test_one_recommendation_per_bot_per_turn(self):
        self.mode(bots="on")
        self.call("patch", {"path": "tests/test_x.py"}, cid="c1")
        self.assertIsNone(self.call("write_file", {"path": "tests/test_y.py"}, cid="c2"))
        self.assertEqual(len(self.tool_recs()), 1)

    def test_a_bot_already_started_this_turn_is_not_recommended(self):
        # Derruba: remover o filtro _SPAWNED.
        self.mode(bots="on")
        plugin.post_tool_call("agent_spawn", {"bot": "tester-bot"}, "s", "t", "ok")
        self.assertIsNone(self.call("patch", {"path": "tests/test_x.py"}))
        self.assertEqual(self.tool_recs(), [])

    def test_a_pull_request_command_goes_to_the_reviewer_bot(self):
        self.mode(bots="shadow")
        self.call("terminal", {"command": "gh pr create --fill"})
        self.assertEqual(self.tool_recs(), [("reviewer-bot", "terminal")])

    def test_which_calls_belong_to_which_bot(self):
        # Derruba: regex sem âncora de segmento, sem lookahead de --help, nem filtro de .md.
        cases = [("terminal", {"command": "gh pr create --fill"}, "reviewer-bot"),
                 ("terminal", {"command": "cd x && gh pr merge 8"}, "reviewer-bot"),
                 ("terminal", {"command": "gh pr create --help"}, None),
                 ("terminal", {"command": "echo gh pr create"}, None),
                 ("terminal", {"command": "npm i -D lodash"}, "security-bot"),
                 ("terminal", {"command": "cd a\nuv add x"}, "security-bot"),
                 ("terminal", {"command": "echo ok\ngh pr create --fill"}, "reviewer-bot"),
                 ("terminal", {"command": 'grep "uv add" README.md'}, None),
                 ("terminal", {"command": "npm install"}, None),
                 ("patch", {"path": "src/foo.test.ts"}, "tester-bot"),
                 ("patch", {"path": "docs/tests/README.md"}, None)]
        for tool, args, bot in cases:
            with self.subTest(tool=tool, args=args):
                self.assertEqual(plugin._bot_for_tool(tool, args), bot)

    def test_spawned_is_pruned_at_256(self):
        # Derruba: remover a poda no próprio post_tool_call do agent_spawn.
        for i in range(300):
            plugin.post_tool_call("agent_spawn", {"bot": "reviewer-bot"}, "s", f"t{i}", "ok")
        self.assertLessEqual(len(plugin._SPAWNED), 256)

    def test_on_without_a_call_id_records_but_keeps_no_hint(self):
        # Derruba: remover `and tool_call_id` (a dica ficaria na chave "" e iria para outro resultado).
        self.mode(bots="on")
        self.assertIsNone(self.call("patch", {"path": "tests/test_x.py"}, cid=""))
        self.assertEqual(plugin._TOOL_HINTS, {})
        self.assertEqual(self.tool_recs(), [("tester-bot", "patch")])

    def test_off_and_non_matching_calls_record_nothing(self):
        self.call("patch", {"path": "tests/test_x.py"})
        self.mode(bots="shadow")
        self.call("patch", {"path": "src/app.py"})
        self.assertEqual(self.tool_recs(), [])


if __name__ == "__main__":
    unittest.main()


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
            out = plugin.pre_tool_call("write_file", {"path": "m.py", "content": "y"}, "s", "t", task_id="task-1")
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
            plugin.post_tool_call("search_files", {"path": ".", "pattern": "x"}, "s", "t", "ok", task_id="x")
        self.assertEqual(seen, [])

    def test_register_points_the_hooks_at_hermes_only_inside_hermes(self):
        import importlib.util
        plugin.register(mock.Mock())
        inside = importlib.util.find_spec("tools") is not None and importlib.util.find_spec("tools.file_tools")
        self.assertEqual(plugin._WORKSPACE is workspace.for_task, bool(inside))


class RemoteRunSkipsFileSync(Env):
    """_terminal_workspace's remote run() executes inside Hermes' without_file_sync, when Hermes has it."""

    def remote_run(self, log, file_sync):
        import types
        import contextlib

        class Ops:
            env = types.SimpleNamespace(cwd="/r")

            def _exec(self, command, timeout):
                log.append(("exec", command, timeout))
                return types.SimpleNamespace(exit_code=3, stdout="out")

        def mod(name, **attrs):
            m = types.ModuleType(name)
            m.__dict__.update(attrs)
            return m

        mods = {
            "tools": mod("tools"),
            "tools.approval": mod("tools.approval", get_current_session_key=lambda default="": "s"),
            "tools.file_tools": mod("tools.file_tools", _get_file_ops=lambda task_id: Ops()),
            "tools.terminal_tool": mod("tools.terminal_tool", get_session_cwd=lambda key: "/r",
                                       _get_env_config=lambda: {"env_type": "ssh"}),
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
            mods["tools.environments.file_sync"] = mod("tools.environments.file_sync",
                                                       without_file_sync=without_file_sync)
        else:
            mods["tools.environments.file_sync"] = None     # None in sys.modules makes the import raise ImportError
        # run() imports file_sync when called, so the fake modules must outlive _terminal_workspace
        with mock.patch.dict(sys.modules, mods), mock.patch.object(workspace, "RemoteWorkspace") as remote:
            workspace.for_task("task-1")
            return remote.call_args.args[1]("ls", 7)

    def test_exec_runs_inside_without_file_sync(self):
        log = []
        self.assertEqual(self.remote_run(log, file_sync=True), (3, "out"))
        self.assertEqual(log, [("enter",), ("exec", "ls", 7), ("exit",)])

    def test_exec_still_runs_on_a_hermes_without_the_opt_out(self):
        log = []
        self.assertEqual(self.remote_run(log, file_sync=False), (3, "out"))
        self.assertEqual(log, [("exec", "ls", 7)])


class AgentMeshAndTiming(Env):
    def test_a_bot_started_through_agent_mesh_is_counted(self):
        plugin.post_tool_call("agent_spawn", {"bot": "reviewer-bot", "task": "review"}, "s", "t", "ok")
        plugin.post_tool_call("agent_spawn", {"bot": "nobody", "task": "x"}, "s", "t", "ok")
        self.assertEqual([(e["ev"], e["bot"]) for e in self.events("bots")], [("use", "reviewer-bot")])

    @unittest.skipUnless(__import__("importlib").util.find_spec("ruamel"), "ruamel.yaml not installed")
    def test_a_bot_the_mesh_would_refuse_is_not_counted_by_hermes_p(self):
        cfg = self.dir / "hermes" / "config.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("plugins:\n  entries:\n    agent-mesh:\n      settings:\n        members: [reviewer-bot]\n")
        bots._CONFIG_CACHE.clear()
        self.addCleanup(bots._CONFIG_CACHE.clear)
        for bot in ("tester-bot", "reviewer-bot"):
            plugin.post_tool_call("terminal", {"command": f"hermes -p {bot} chat -Q"}, "s", "t", "ok")
        self.assertEqual([e["bot"] for e in self.events("bots") if e["ev"] == "use"], ["reviewer-bot"])

    def test_shadow_does_not_hold_the_turn(self):
        self.mode(bots="shadow")
        real = bots.rank

        def slow(text, **k):
            time.sleep(0.5)
            return real(text, ask=fake_ask({"reviewer-bot": 0.9}), **k)

        with mock.patch.object(plugin.bots, "rank", slow):
            started = time.monotonic()
            self.assertIsNone(plugin.pre_llm_call(user_message="review", session_id="s", turn_id="t"))
            self.assertLess(time.monotonic() - started, 0.3)
            plugin._drain_shadow()
        self.assertEqual([e["ev"] for e in self.events("bots")], ["rec"])

    def test_bots_and_skills_are_asked_together_not_one_after_the_other(self):
        self.mode(bots="on", skills="on")

        def slow(answer):
            def evaluate(text, mode, session_id, turn_id):
                time.sleep(0.5)
                return answer
            return evaluate

        with mock.patch.object(plugin, "_evaluate_bots", slow("bots")), \
                mock.patch.object(plugin, "_evaluate_skills", slow("skills")):
            started = time.monotonic()
            out = plugin.pre_llm_call(user_message="review this", session_id="s", turn_id="t")
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertEqual(out["context"], "bots\n\nskills")


class ProfileConfig(Env):
    def test_register_reads_the_modes_from_the_profile_config(self):
        ctx = mock.Mock(get_config=lambda key, default=None: {"gates": "on"} if key == "modes" else default)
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

    def test_the_skills_manifest_belongs_to_the_profile(self):
        root = Path(os.environ["HERMES_HOME"])
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(root / "profiles" / "helper-bot")}):
            self.assertEqual(plugin.skills_tree._manifest_path(),
                             root / "profiles" / "helper-bot" / "aegis" / "skills_manifest.json")
        self.assertEqual(plugin.skills_tree._manifest_path(), root / "aegis" / "skills_manifest.json")


class Snapshot(unittest.TestCase):
    """Hermes loads a plugin by path as a package of its own; a copy must run from its own files."""

    PROBE = ("import importlib.util, sys\n"
             "for name, path in zip(('copy_a', 'copy_b'), sys.argv[1:]):\n"
             "    spec = importlib.util.spec_from_file_location(name, path + '/__init__.py',\n"
             "                                                  submodule_search_locations=[path])\n"
             "    module = importlib.util.module_from_spec(spec); sys.modules[name] = module\n"
             "    spec.loader.exec_module(module)\n"
             "    print(module.research.__file__.startswith(path), hasattr(module.research, 'UPDATED'),\n"
             "          sys.modules[name + '.core.switches'].__file__.startswith(path))\n")

    def test_each_copy_uses_its_own_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            copies = [Path(tmp) / name / "aegis" for name in ("a", "b")]
            for dest in copies:
                shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns("__pycache__", "tests"))
            with (copies[1] / "gates" / "research.py").open("a") as research:
                research.write("\nUPDATED = True\n")
            out = subprocess.run([sys.executable, "-c", self.PROBE, *map(str, copies)], cwd=tmp,
                                 capture_output=True, text=True, check=True,
                                 env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}).stdout.split("\n")
        self.assertEqual(out[:2], ["True False True", "True True True"])

    def test_a_copy_without_tests_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "aegis"
            shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns("__pycache__", "tests"))
            self.assertEqual(sorted(p.name for p in dest.iterdir()),
                             ["__init__.py", "core", "fundamentum", "gates", "plugin.yaml"])
            out = subprocess.run([sys.executable, "-c", self.PROBE, str(dest), str(dest)], cwd=tmp,
                                 capture_output=True, text=True, check=True,
                                 env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}).stdout.split("\n")
        self.assertEqual(out[0], "True False True")


ANSWER = "No Python 3.11, asyncio.TaskGroup cancela as outras tarefas quando uma falha."


class Research(Env):
    """Facts are looked up, not recalled: remind before, flag an unsourced answer after."""

    def answers(self, need=None, facts=None, earlier=None):
        return mock.patch.multiple(plugin.research, needs_source=lambda text, **k: (need, 0.0),
                                   states_facts=lambda request, answer, **k: (facts, 0.0),
                                   covered_earlier=lambda questions, answer, **k: (earlier, 0.0))

    def test_off_by_default_asks_nothing_and_changes_nothing(self):
        with mock.patch.object(plugin.research, "needs_source") as needs, \
                mock.patch.object(plugin.research, "states_facts") as states:
            self.assertIsNone(plugin.pre_llm_call(user_message="como uso o TaskGroup?", session_id="s", turn_id="t"))
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t"))
        needs.assert_not_called()
        states.assert_not_called()

    def test_on_reminds_when_the_request_depends_on_facts(self):
        self.mode(research="on")
        with self.answers(need=0.97):
            out = plugin.pre_llm_call(user_message="como uso asyncio.TaskGroup no python 3.11?",
                                      session_id="s", turn_id="t")
        self.assertIn("Do not answer from memory", out["context"])
        self.assertIn("agent_spawn(bot=\"research-bot\"", out["context"])
        with self.answers(need=0.02):
            self.assertIsNone(plugin.pre_llm_call(user_message="bom dia", session_id="s", turn_id="t2"))

    def test_runtime_notices_are_not_user_requests(self):
        # Cobre: avisos do Hermes/mesh entram como mensagem de usuário, mas ninguém perguntou nada.
        self.mode(research="on", bots="on", skills="on")
        notices = ("[IMPORTANT: Background process proc_1 exited (exit code 0).]",
                   "[agent-mesh] helper-bot (helper-bot-1) done after 3m, 1 run(s).",
                   "[ASYNC DELEGATION RESULT] ok",
                   "[System: The active model for this chat has changed to x]",
                   "  [STILL IN PROGRESS] still running")
        with mock.patch.object(plugin.research, "needs_source") as needs, \
                mock.patch.object(plugin.bots, "rank") as rank:
            for i, text in enumerate(notices):
                with self.subTest(text=text):
                    self.assertIsNone(plugin.pre_llm_call(user_message=text, session_id="s", turn_id=f"t{i}"))
        needs.assert_not_called()
        rank.assert_not_called()

    def test_the_reminder_is_not_repeated_on_consecutive_turns(self):
        # Cobre: o mesmo lembrete a cada turno vira ruído; volta após uma pausa de turnos.
        self.mode(research="on")
        with self.answers(need=0.97):
            first = plugin.pre_llm_call(user_message="como uso o TaskGroup?", session_id="s", turn_id="t1")
            second = plugin.pre_llm_call(user_message="e o timeout dele?", session_id="s", turn_id="t2")
            other = plugin.pre_llm_call(user_message="e o timeout dele?", session_id="s2", turn_id="t1")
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
            again = plugin.pre_llm_call(user_message="e o cancelamento?", session_id="s", turn_id="t9")
        self.assertIn("Do not answer from memory", again["context"])

    def test_an_unsourced_answer_with_facts_is_flagged(self):
        self.mode(research="on")
        with self.answers(need=0.97, facts=0.95):
            plugin.pre_llm_call(user_message="como uso o TaskGroup?", session_id="s", turn_id="t")
            out = plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t")
        self.assertTrue(out.startswith(ANSWER))
        self.assertIn("with no source consulted", out)
        self.assertEqual([e["ev"] for e in self.events("research")], ["request", "answer"])

    def test_a_looked_up_answer_and_a_factless_one_pass_untouched(self):
        self.mode(research="on")
        plugin.post_tool_call("mcp__context7__query-docs", {"libraryId": "/python/cpython"}, "s", "t", "ok")
        with self.answers(facts=0.95):
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t"))
        with self.answers(facts=0.03):
            self.assertIsNone(plugin.transform_llm_output(response_text="Enviei o email avisando do atraso ao "
                                                                        "cliente, como combinado.",
                                                          session_id="s", turn_id="t2"))

    def test_the_flag_needs_p_above_answer_cut(self):
        # Cobre: ANSWER_CUT=0.7. Derruba: voltar a 0.5 (0.65 passaria a ser sinalizado).
        self.mode(research="on")
        with self.answers(facts=0.65):
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t"))
        with self.answers(facts=0.75):
            out = plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t2")
        self.assertTrue(out.endswith(research.FLAG))

    def test_a_subagent_lookup_sources_the_parent_turn(self):
        self.mode(research="on")
        plugin.subagent_start(parent_session_id="parent", child_session_id="child", parent_turn_id="t1")
        plugin.post_tool_call("web_search", {"query": "asyncio TaskGroup"}, "child", "c1", "ok")
        with self.answers(facts=0.95):
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="parent", turn_id="t1"))

    def test_reading_skills_or_files_sources_the_answer(self):
        self.mode(research="on")
        for turn, tool, args in (("t1", "skill_view", {"name": "delegate-bot"}),
                                 ("t2", "read_file", {"path": "/srv/u/notes.md"}),
                                 ("t3", "session_search", {"query": "release notes"})):
            plugin.post_tool_call(tool, args, "s", turn, "ok")
            with self.answers(facts=0.95):
                self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id=turn))

    def test_an_answer_reusing_an_earlier_lookup_is_not_flagged(self):
        self.mode(research="on")
        with self.answers(need=0.99, facts=0.95, earlier=0.9):
            plugin.pre_llm_call(user_message="o que há de novo no hermes 0.22.1?", session_id="s", turn_id="t1")
            plugin.post_tool_call("web_search", {"query": "hermes 0.22.1"}, "s", "t1", "ok")
            plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t1")
            plugin.pre_llm_call(user_message="quais itens são mais úteis pra mim?", session_id="s", turn_id="t2")
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t2"))
        self.assertEqual(plugin._RESEARCHED["s"], ["o que há de novo no hermes 0.22.1?"])
        last = self.events("research")[-1]
        self.assertEqual((last["sourced"], last["earlier"]), ("earlier", 0.9))

    def test_an_unrelated_answer_after_a_lookup_is_still_flagged(self):
        self.mode(research="on")
        with self.answers(need=0.99, facts=0.95, earlier=0.1):
            plugin.pre_llm_call(user_message="o que há de novo no hermes 0.22.1?", session_id="s", turn_id="t1")
            plugin.post_tool_call("web_search", {"query": "hermes 0.22.1"}, "s", "t1", "ok")
            plugin.pre_llm_call(user_message="e o TaskGroup do python?", session_id="s", turn_id="t2")
            out = plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t2")
        self.assertIn("with no source consulted", out)

    def test_the_earlier_check_runs_only_when_a_flag_would_fire(self):
        self.mode(research="on")
        plugin._RESEARCHED["s"] = ["o que há de novo no hermes 0.22.1?"]
        with self.answers(facts=0.05), mock.patch.object(plugin.research, "covered_earlier") as covered:
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t"))
        covered.assert_not_called()

    def test_a_failed_lookup_does_not_count(self):
        self.mode(research="on")
        plugin.post_tool_call("web_search", {"query": "x"}, "s", "t", "error")
        with self.answers(facts=0.95):
            self.assertIsNotNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t"))

    def test_shadow_records_without_changing_the_answer(self):
        self.mode(research="shadow")
        with self.answers(facts=0.95):
            self.assertIsNone(plugin.transform_llm_output(response_text=ANSWER, session_id="s", turn_id="t"))
            plugin._drain_shadow()
        self.assertEqual(self.events("research")[0]["p"], 0.95)

    def test_short_replies_are_not_checked(self):
        self.mode(research="on")
        with mock.patch.object(plugin.research, "states_facts") as states:
            self.assertIsNone(plugin.transform_llm_output(response_text="Feito.", session_id="s", turn_id="t"))
        states.assert_not_called()

    def test_the_reminder_speaks_to_who_is_asking(self):
        self.assertEqual(plugin._role(), "main")
        root = Path(os.environ["HERMES_HOME"])
        with mock.patch.dict(os.environ, {"HERMES_MESH_AGENT_ID": "helper-bot"}):
            self.assertEqual(plugin._role(), "bot")
            self.assertIn("agent_request(bot=\"research-bot\"", research.guidance(plugin._role()))
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(root / "profiles" / "research-bot"),
                                          "HERMES_MESH_AGENT_ID": "research-bot"}):
            self.assertEqual(plugin._role(), "research")
            self.assertNotIn("agent_request", research.guidance(plugin._role()))


class SearchLoopBreaker(Env):
    def test_search_files_is_blocked_after_threshold_in_same_turn(self):
        for i in range(plugin.MAX_SEARCHES_PER_TURN):
            res = plugin.pre_tool_call("search_files", {"pattern": f"p{i}"}, session_id="s1", turn_id="t1")
            self.assertIsNone(res)
        # 9ª busca consecutiva no mesmo turno
        blocked = plugin.pre_tool_call("search_files", {"pattern": "overflow"}, session_id="s1", turn_id="t1")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIn("Aegis loop breaker", blocked["message"])
        self.assertEqual([(e["ev"], e["reason"]) for e in self.events("gates")], [("block", "search_loop")])

    def test_search_files_count_is_scoped_per_turn(self):
        for _ in range(plugin.MAX_SEARCHES_PER_TURN):
            self.assertIsNone(plugin.pre_tool_call("search_files", {"pattern": "p"}, session_id="s1", turn_id="t1"))
        # Novo turno: contador independente
        self.assertIsNone(plugin.pre_tool_call("search_files", {"pattern": "p"}, session_id="s1", turn_id="t2"))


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
            p = mock.patch.object(target, new, (lambda shadow=False: (True, "ok")) if new == "admit" else self.asked)
            p.start()
            self.addCleanup(p.stop)

    def term(self, command, repo=None):
        args = {"command": command, "workdir": str(repo or self.repo)}
        plugin.pre_tool_call("terminal", args, "s", "t")
        plugin.post_tool_call("terminal", args, "s", "t", "ok")

    def write(self, name, repo=None):
        plugin.post_tool_call("write_file", {"path": str((repo or self.repo) / name), "content": "y"}, "s", "t", "ok")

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
        self.mode(verify="off")     # state is stale; only the switch keeps the answer clean
        self.assertIsNone(self.answer())
        self.asked.assert_not_called()

    def test_is_check_takes_runners_of_several_languages_and_refuses_a_grep(self):
        for yes in ("pytest -q", "python -m pytest", "go test ./...", "cargo test", "cargo clippy",
                    "npm test", "CI=1 npm test", "make test", "make check-all", "ruff check ."):
            self.assertTrue(verify.is_check(yes), yes)
        for no in ("grep pytest README", "echo pytest", "git commit -m test", "ls", "cat go.mod"):
            self.assertFalse(verify.is_check(no), no)
