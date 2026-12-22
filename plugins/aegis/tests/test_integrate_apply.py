"""agent_integrate(action="apply") writes into the team's repo, so it counts as a code change there."""

from __future__ import annotations

import json
import os
import unittest
from unittest import mock

import aegis as plugin
from aegis.gates import verify
from .test_gates import git_baseline
from .test_plugin import Env


class IntegrateApply(Env):
    ANSWER = "Rodei os testes e todos passam agora, tudo verde."

    def setUp(self):
        super().setUp()
        plugin._CHECKS.clear()
        self.addCleanup(plugin._CHECKS.clear)
        git_baseline(self.repo)
        (self.repo / "README.md").write_text("hi\n")
        git_baseline(self.repo)
        self.key = str(self.repo)
        self.mode(verify="on")
        self.asked = mock.Mock(return_value=(0.95, 0.0))
        for target, new, repl in (
            (plugin.limits, "admit", lambda shadow=False: (True, "ok")),
            (plugin.verify, "claims_checks_pass", self.asked),
        ):
            p = mock.patch.object(target, new, repl)
            p.start()
            self.addCleanup(p.stop)
        self.mesh = self.dir / "mesh"
        p = mock.patch.dict(os.environ, {"HERMES_MESH_ROOT": str(self.mesh)})
        p.start()
        self.addCleanup(p.stop)
        self.team()

    def team(self, parent="s", agent="testador", **extra):
        d = self.mesh / "abc" / "e1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "team.json").write_text(
            json.dumps(
                {
                    "parent_session_id": parent,
                    "agents": {agent: {"worktree": {"repo": self.key}}},
                    **extra,
                }
            )
        )

    def fresh_check(self):
        args = {"command": "pytest", "workdir": self.key}
        plugin.pre_tool_call("terminal", args, "s", "t")
        plugin.post_tool_call("terminal", args, "s", "t", "ok")
        self.assertEqual(plugin._CHECKS["s"], {self.key: False})

    def integrate(self, name, text, action="apply", agent="testador"):
        args = {"id": agent, "action": action}
        plugin.pre_tool_call("agent_integrate", args, "s", "t", tool_call_id="c")
        (self.repo / name).write_text(text)
        plugin.post_tool_call("agent_integrate", args, "s", "t", "ok", tool_call_id="c")

    def answer(self):
        return plugin.transform_llm_output(response_text=self.ANSWER, session_id="s", turn_id="t9")

    def test_apply_that_changes_source_after_a_check_flags_a_passing_claim(self):
        self.fresh_check()
        self.integrate("m.py", "x = 2\n")
        self.assertEqual(plugin._CHECKS["s"], {self.key: True})
        self.assertEqual(self.answer(), self.ANSWER + verify.FLAG)
        self.assertIn("code changed after they last ran", verify.FLAG)

    def test_apply_that_changes_only_a_doc_is_not_stale(self):
        self.fresh_check()
        self.integrate("README.md", "bye\n")
        self.assertEqual(plugin._CHECKS["s"], {self.key: False})
        self.assertIsNone(self.answer())
        self.asked.assert_not_called()

    def test_diff_does_not_mark(self):
        self.fresh_check()
        self.integrate("m.py", "x = 2\n", action="diff")
        self.assertEqual(plugin._CHECKS["s"], {self.key: False})
        self.assertIsNone(self.answer())

    def test_a_team_that_is_not_this_ones_marks_nothing(self):
        cases = {
            "other session": dict(parent="other"),
            "closed team": dict(closed_at="2026-12-12T00:00:00Z"),
            "unknown agent id": dict(agent="someone-else"),
        }
        for label, kw in cases.items():
            with self.subTest(label):
                self.team(**kw)
                plugin._CHECKS.clear()
                self.fresh_check()
                self.integrate("m.py", f"x = {len(label)}\n")
                self.assertEqual(plugin._CHECKS["s"], {self.key: False})
                self.assertIsNone(self.answer())

    def test_no_team_file_at_all_does_not_raise(self):
        (self.mesh / "abc" / "e1" / "team.json").unlink()
        self.fresh_check()
        self.integrate("m.py", "x = 9\n")
        self.assertEqual(plugin._CHECKS["s"], {self.key: False})

    def test_mesh_root_that_does_not_exist_marks_nothing_but_terminal_edits_still_mark(self):
        with mock.patch.dict(os.environ, {"HERMES_MESH_ROOT": str(self.dir / "no-such-mesh")}):
            self.fresh_check()
            self.integrate("m.py", "x = 3\n")
            self.assertEqual(plugin._CHECKS["s"], {self.key: False})
            args = {"command": "echo 'x = 4' > m.py", "workdir": self.key}
            plugin.pre_tool_call("terminal", args, "s", "t", tool_call_id="e")
            (self.repo / "m.py").write_text("x = 4\n")
            plugin.post_tool_call("terminal", args, "s", "t", "ok", tool_call_id="e")
            self.assertEqual(plugin._CHECKS["s"], {self.key: True})


if __name__ == "__main__":
    unittest.main()
