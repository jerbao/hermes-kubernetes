"""handoff (shadow only): an answer that hands the user work for lack of access; the model is always a fake."""

from __future__ import annotations

import unittest
from unittest import mock

import aegis as plugin  # noqa: E402
from aegis.core import switches
from aegis.gates import handoff
from .test_gates import fake_ask
from .test_plugin import Env

ANSWER = "I have no access to the cluster. Please run: kubectl get pods -n prod"


def call(name, **args):
    return {"name": name, "arguments": args}


class LooksForAccess(unittest.TestCase):
    def test_lookups_of_access_count(self):
        for name, args in (
            ("terminal", {"command": "kubectl auth can-i get pods"}),
            ("terminal", {"command": "kubectl -n prod get secret db-pass -o yaml"}),
            ("terminal", {"command": "kubectl get secrets"}),
            ("terminal", {"command": "kubectl describe secret x"}),
            ("terminal", {"command": "printenv | grep HARBOR"}),
            ("terminal", {"command": "ls .envrc"}),
            ("read_file", {"path": "/home/nyra/code-repos/app/.env"}),
            (
                "search_files",
                {"pattern": "*", "path": "/home/nyra/code-repos/infra-kubernetes/scripts"},
            ),
            ("browser_vault", {"action": "list"}),
            ("browser_vault", {}),
            (
                "execute_code",
                {"code": "import subprocess\nsubprocess.run('kubectl get secret x', shell=True)"},
            ),
            ("tool_call", {"calls": [call("terminal", command="kubectl auth can-i get pods")]}),
            ("tool_call", {"calls": [call("read_file", path="/r/.env")]}),
            ("tool_call", {"calls": [call("browser_vault", action="list")]}),
            (
                "tool_call",
                {"calls": [call("x"), call("execute_code", code="kubectl get secret x")]},
            ),
        ):
            self.assertTrue(handoff.looks_for_access(name, args), (name, args))

    def test_ordinary_calls_and_junk_do_not(self):
        for name, args in (
            ("terminal", {"command": "kubectl get pods"}),
            ("terminal", {"command": "kubectl get pods; echo get secret"}),
            ("terminal", {"command": "kubectl -n harbor get secretproviderclass"}),
            ("read_file", {"path": "/r/README.envoy"}),
            ("read_file", {"path": "/r/src/environment.py"}),
            ("search_files", {"pattern": "def main", "path": "/r/src"}),
            ("execute_code", {"code": "print(1)"}),
            ("terminal", {"command": None}),
            ("terminal", None),
            ("terminal", "kubectl auth can-i get pods"),
            ("browser_vault", None),
            ("browser_vault", "list"),
            ("tool_call", {"calls": "browser_vault"}),
            ("tool_call", {"calls": None}),
            ("tool_call", {"calls": [None, "browser_vault", call("terminal", command="ls")]}),
            ("write_file", {"path": "/r/.env", "content": "x"}),
        ):
            self.assertFalse(handoff.looks_for_access(name, args), (name, args))


class HandsOff(unittest.TestCase):
    def test_no_model_call_without_answer_or_when_sensitive(self):
        calls = []
        ask = fake_ask({"q": 0.9}, calls)
        for answer in ("", "   ", "password = hunter2hunter2, run kubectl for me"):
            self.assertEqual(handoff.hands_off(answer, ask=ask), (None, 0.0))
        self.assertEqual(calls, [])

    def test_returns_the_probability_and_the_cost(self):
        calls = []

        def ask(state, questions, **kw):
            calls.append((state, questions, kw))
            return {"answers": {"q": {"type": "noul", "noul": 0.83}}, "usage": {"cost": 0.002}}

        self.assertEqual(handoff.hands_off(ANSWER, ask=ask), (0.83, 0.002))
        state, questions, kw = calls[0]
        self.assertEqual(state["assistant_answer"], ANSWER)
        self.assertEqual(set(questions), {"q"})
        self.assertEqual(kw["backup_model"], handoff.client.BACKUP_MODEL)

    def test_a_decision_error_is_unknown(self):
        def ask(*a, **k):
            raise handoff.client.DecisionError("timeout")

        self.assertEqual(handoff.hands_off(ANSWER, ask=ask), (None, 0.0))

    def test_a_bad_cost_is_zero(self):
        for cost in (-1, "0.5", True, None):
            ask = lambda *a, c=cost, **k: {"answers": {"q": {"noul": 0.4}}, "usage": {"cost": c}}
            self.assertEqual(handoff.hands_off(ANSWER, ask=ask), (0.4, 0.0), cost)
        self.assertEqual(
            handoff.hands_off(ANSWER, ask=lambda *a, **k: {"answers": {"q": {"noul": 0.4}}}),
            (0.4, 0.0),
        )


class Shadow(Env):
    def setUp(self):
        super().setUp()
        plugin._LOOKED.clear()
        self.addCleanup(plugin._LOOKED.clear)
        self.calls = []
        real = handoff.hands_off
        p = mock.patch.object(
            plugin.handoff,
            "hands_off",
            lambda *a, **k: real(*a, ask=fake_ask({"q": 0.9}, self.calls), **k),
        )
        p.start()
        self.addCleanup(p.stop)

    def finish(self, text=ANSWER):
        out = plugin.transform_llm_output(response_text=text, session_id="s")
        plugin._drain_shadow()
        return out

    def test_shadow_logs_and_never_changes_the_answer(self):
        self.mode(handoff="shadow")
        self.assertIsNone(self.finish())
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            [(e["p"], e["looked"], e["s"]) for e in self.events("handoff")], [(0.9, False, "s")]
        )

    def test_a_denied_brake_logs_a_skip_and_asks_nothing_but_the_answer_is_untouched(self):
        self.mode(handoff="shadow")
        with mock.patch.object(plugin.limits, "admit", return_value=(False, "x")):
            self.assertIsNone(self.finish())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events("handoff-skip"), [{"why": "x", "s": "s"}])

    def test_a_lookup_in_the_session_sets_looked(self):
        self.mode(handoff="shadow")
        plugin.post_tool_call(
            "terminal", {"command": "kubectl auth can-i get pods"}, "s", "t", "ok"
        )
        self.assertIsNone(self.finish())
        self.assertTrue(self.events("handoff")[0]["looked"])

    def test_a_failed_lookup_or_another_session_does_not(self):
        self.mode(handoff="shadow")
        plugin.post_tool_call(
            "terminal", {"command": "kubectl auth can-i get pods"}, "s", "t", "error"
        )
        plugin.post_tool_call(
            "terminal", {"command": "kubectl auth can-i get pods"}, "other", "t", "ok"
        )
        self.finish()
        self.assertFalse(self.events("handoff")[0]["looked"])

    def test_a_new_user_message_resets_looked_but_a_runtime_notice_does_not(self):
        self.mode(handoff="shadow")
        plugin.post_tool_call("browser_vault", {"action": "list"}, "s", "t", "ok")
        self.assertIn("s", plugin._LOOKED)
        plugin.pre_llm_call(
            user_message="[IMPORTANT: background job finished]", session_id="s", turn_id="t"
        )
        self.assertIn("s", plugin._LOOKED)
        plugin.pre_llm_call(user_message="and now?", session_id="s", turn_id="t2")
        self.assertNotIn("s", plugin._LOOKED)
        self.finish()
        self.assertFalse(self.events("handoff")[0]["looked"])

    def test_off_and_unconfigured_never_ask(self):
        self.assertIsNone(self.finish())  # no config
        self.mode(handoff="off")
        self.assertIsNone(self.finish())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events("handoff"), [])

    def test_there_is_no_on_mode(self):
        with self.assertRaises(ValueError):
            switches.set_mode("handoff", "on")

    def test_the_feature_is_listed_in_status(self):
        self.assertIn("handoff", plugin.FEATURES)
        self.assertIn("  handoff : off", plugin.cmd_status())
        self.mode(handoff="shadow")
        self.assertIn("  handoff : shadow", plugin.cmd_status())


if __name__ == "__main__":
    unittest.main()
