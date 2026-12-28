"""pre_verify: a test gap left in changed code goes back to the agent; the model is always a fake."""

from __future__ import annotations

import unittest
from unittest import mock

import aegis as plugin  # noqa: E402
from aegis.gates import gaps
from .test_gates import fake_ask, git_baseline
from .test_plugin import Env

TESTER = "tester-bot"
ANSWER = "Done. I did not add tests for m.py."


class Dispatch(unittest.TestCase):
    def test_spawn_wake_card_and_the_bridge_for_the_tester_count(self):
        for name, args in (
            ("agent_spawn", {"bot": TESTER}),
            ("agent_spawn", {"bot": "tester-bg-bot"}),
            ("agent_send", {"to": "tester-bot-2", "wake": True}),
            ("kanban_create", {"assignee": TESTER}),
            (
                "tool_call",
                {"calls": [{"name": "kanban_create", "arguments": {"assignee": TESTER}}]},
            ),
            (
                "tool_call",
                {
                    "calls": [
                        {"name": "x", "arguments": {}},
                        {"name": "agent_spawn", "arguments": {"bot": TESTER}},
                    ]
                },
            ),
        ):
            self.assertTrue(gaps.dispatches_tester(name, args), (name, args))

    def test_other_bots_a_send_without_wake_and_junk_do_not(self):
        for name, args in (
            ("agent_spawn", {"bot": "reviewer-bot"}),
            ("agent_send", {"to": "tester-bot-2"}),
            ("agent_send", {"to": "tester-bot-2", "wake": False}),
            ("agent_send", {"to": "reviewer-bot-1", "wake": True}),
            ("kanban_create", {"assignee": "reviewer-bot"}),
            ("terminal", {"bot": TESTER}),
            (
                "tool_call",
                {"calls": [{"name": "agent_spawn", "arguments": {"bot": "reviewer-bot"}}]},
            ),
            ("tool_call", {"calls": "agent_spawn"}),
            ("agent_spawn", None),
            ("agent_spawn", "tester-bot"),
        ):
            self.assertFalse(gaps.dispatches_tester(name, args), (name, args))


class LeavesGap(unittest.TestCase):
    def test_no_model_call_without_answer_or_files_or_when_sensitive(self):
        calls = []
        ask = fake_ask({"q": 0.9}, calls)
        for answer, changed in (
            ("", ["a.py"]),
            ("   ", ["a.py"]),
            (ANSWER, []),
            ("password = hunter2hunter2 and no tests", ["a.py"]),
        ):
            self.assertEqual(gaps.leaves_gap(answer, changed, ask=ask), (None, 0.0))
        self.assertEqual(calls, [])

    def test_returns_the_probability_and_the_cost(self):
        calls = []

        def ask(state, questions, **kw):
            calls.append((state, questions, kw))
            return {"answers": {"q": {"type": "noul", "noul": 0.83}}, "usage": {"cost": 0.002}}

        self.assertEqual(gaps.leaves_gap(ANSWER, ["a.py"], ask=ask), (0.83, 0.002))
        state, questions, kw = calls[0]
        self.assertEqual(state["changed_files"], ["a.py"])
        self.assertEqual(set(questions), {"q"})
        self.assertIn("backup_model", kw)

    def test_changed_files_are_capped_and_a_bad_cost_is_zero(self):
        calls = []
        ask = fake_ask({"q": 0.4}, calls)
        p, cost = gaps.leaves_gap(ANSWER, [f"f{i}.py" for i in range(gaps.MAX_FILES + 40)], ask=ask)
        self.assertEqual((p, cost), (0.4, 0.0))
        self.assertEqual(len(calls[0][0]["changed_files"]), gaps.MAX_FILES)

    def test_a_decision_error_is_unknown(self):
        def ask(*a, **k):
            raise gaps.client.DecisionError("timeout")

        self.assertEqual(gaps.leaves_gap(ANSWER, ["a.py"], ask=ask), (None, 0.0))

    def test_the_message_names_the_tester_and_the_two_exceptions(self):
        text = gaps.message()
        self.assertIn(TESTER, text)
        self.assertIn("decision or authorization", text)
        self.assertIn("cannot be tested", text)

    def test_the_message_ends_asking_for_the_whole_reply_again(self):
        self.assertTrue(gaps.message().endswith(gaps.REWRITE_WHOLE_REPLY))


class PreVerify(Env):
    def setUp(self):
        super().setUp()
        plugin._TESTED.clear()
        self.addCleanup(plugin._TESTED.clear)
        self.calls = []
        self.probs = {"q": 0.9}
        real = gaps.leaves_gap
        p = mock.patch.object(
            plugin.gaps,
            "leaves_gap",
            lambda *a, **k: real(*a, ask=fake_ask(self.probs, self.calls), **k),
        )
        p.start()
        self.addCleanup(p.stop)
        self.path = str(self.repo / "m.py")

    def verify(self, **kw):
        kw.setdefault("changed_paths", [self.path])
        out = plugin.pre_verify(
            session_id="s", final_response=kw.pop("final_response", ANSWER), **kw
        )
        plugin._drain_shadow()
        return out

    def test_off_never_asks(self):
        self.mode(gaps="off")
        self.assertIsNone(self.verify())
        self.assertEqual(self.calls, [])

    def test_on_hands_the_turn_back_with_the_message(self):
        self.mode(gaps="on")
        self.assertEqual(
            self.verify(),
            {"action": "continue", "message": gaps.message(), "replaces_reply": True},
        )
        self.assertEqual(len(self.calls), 1)
        self.assertIn(self.path, self.calls[0][0]["changed_files"])
        self.assertEqual(self.events("gaps")[0]["p"], 0.9)

    def test_below_the_cut_the_turn_ends(self):
        self.mode(gaps="on")
        self.probs = {"q": gaps.CUT - 0.01}
        self.assertIsNone(self.verify())
        self.assertEqual(len(self.calls), 1)

    def test_at_the_cut_the_turn_goes_back(self):
        self.mode(gaps="on")
        self.probs = {"q": gaps.CUT}
        self.assertIsNotNone(self.verify())

    def test_shadow_asks_and_records_but_never_returns_the_turn(self):
        self.mode(gaps="shadow")
        self.assertIsNone(self.verify())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.events("gaps")[0]["p"], 0.9)

    def test_a_retry_attempt_is_not_reopened(self):
        self.mode(gaps="on")
        self.assertIsNone(self.verify(attempt=1))
        self.assertIsNone(self.verify(attempt=2))
        self.assertEqual(self.calls, [])

    def test_no_changed_paths_no_model(self):
        self.mode(gaps="on")
        with mock.patch.object(plugin.limits, "admit") as admit:  # not even a brake slot is spent
            for paths in (None, [], ()):
                self.assertIsNone(self.verify(changed_paths=paths))
        admit.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_a_non_text_answer_is_ignored(self):
        self.mode(gaps="on")
        self.assertIsNone(self.verify(final_response=None))
        self.assertEqual(self.calls, [])

    def test_unknown_probability_ends_the_turn(self):
        self.mode(gaps="on")
        self.probs = {}
        self.assertIsNone(self.verify())  # fake_ask answers 0.0 for a missing name
        with mock.patch.object(plugin.gaps, "leaves_gap", return_value=(None, 0.0)):
            self.assertIsNone(self.verify())

    def test_a_tester_dispatched_since_the_request_means_no_model(self):
        self.mode(gaps="on")
        for name, args in (
            ("agent_spawn", {"bot": TESTER}),
            ("agent_send", {"to": "tester-bot-1", "wake": True}),
            ("kanban_create", {"assignee": TESTER}),
            ("tool_call", {"calls": [{"name": "agent_spawn", "arguments": {"bot": TESTER}}]}),
        ):
            plugin._TESTED.clear()
            plugin.post_tool_call(name, args, "s", "t", "ok")
            self.assertIn("s", plugin._TESTED, (name, args))
            self.assertIsNone(self.verify())
        self.assertEqual(self.calls, [])

    def test_dispatching_another_bot_or_failing_to_dispatch_does_not_cover_the_gap(self):
        self.mode(gaps="on")
        plugin.post_tool_call("agent_spawn", {"bot": "reviewer-bot"}, "s", "t", "ok")
        plugin.post_tool_call("agent_spawn", {"bot": TESTER}, "s", "t", "error")
        self.assertNotIn("s", plugin._TESTED)
        self.assertIsNotNone(self.verify())

    def test_a_dispatch_in_another_session_does_not_cover_this_one(self):
        self.mode(gaps="on")
        plugin.post_tool_call("agent_spawn", {"bot": TESTER}, "other", "t", "ok")
        self.assertIsNotNone(self.verify())

    def test_a_new_user_request_rearms_but_a_runtime_notice_does_not(self):
        self.mode(gaps="on")
        plugin._TESTED.add("s")
        plugin.pre_llm_call(
            user_message="[IMPORTANT: background job finished]", session_id="s", turn_id="t"
        )
        self.assertIn("s", plugin._TESTED)
        plugin.pre_llm_call(user_message="now fix the other bug", session_id="s", turn_id="t2")
        self.assertNotIn("s", plugin._TESTED)
        self.assertIsNotNone(self.verify())

    def test_the_brake_stops_the_model_call(self):
        self.mode(gaps="on")
        with mock.patch.object(plugin.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertIsNone(self.verify())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events("gaps-skip")[0]["why"], "skipped_rate")

    def test_a_probe_error_falls_back_to_the_edited_paths(self):
        self.mode(gaps="on")
        with mock.patch.object(
            plugin, "_changed_files", side_effect=plugin.workspace.ProbeError("x")
        ):
            self.assertIsNotNone(self.verify())
        self.assertEqual(self.calls[0][0]["changed_files"], [self.path])


class ChangedFiles(Env):
    def test_includes_a_modified_file_the_turn_did_not_touch(self):
        (self.repo / "other.py").write_text("z = 1\n")
        git_baseline(self.repo)
        (self.repo / "other.py").write_text("z = 2\n")
        (self.repo / "new.py").write_text("n = 1\n")
        out = plugin._changed_files([str(self.repo / "m.py")])
        names = {p.rsplit("/", 1)[-1] for p in out}
        self.assertTrue({"m.py", "other.py", "new.py"} <= names, out)

    def test_a_clean_repo_adds_nothing(self):
        git_baseline(self.repo)
        self.assertEqual(
            plugin._changed_files([str(self.repo / "m.py")]), [str(self.repo / "m.py")]
        )


if __name__ == "__main__":
    unittest.main()
