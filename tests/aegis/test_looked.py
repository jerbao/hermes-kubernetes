"""aegis._LOOKED: sessions that looked for access, bounded and cleared by a new user message."""

import unittest
from unittest.mock import patch

import plugins.aegis as aegis


class LookedTests(unittest.TestCase):
    def setUp(self):
        aegis._LOOKED.clear()
        self.addCleanup(aegis._LOOKED.clear)

    def look(self, session):
        with (
            patch.object(aegis.handoff, "looks_for_access", return_value=True),
            patch.object(aegis, "_record_evidence"),
        ):
            aegis.post_tool_call("terminal", {}, session, "t", "ok")

    def test_looked_sessions_are_capped_and_the_oldest_leave_first(self):
        for i in range(300):
            self.look(f"s{i}")
        self.assertLessEqual(len(aegis._LOOKED), 256)
        self.assertNotIn("s0", aegis._LOOKED)
        self.assertNotIn("s43", aegis._LOOKED)
        self.assertIn("s299", aegis._LOOKED)

    def test_a_session_that_looks_again_becomes_the_newest(self):
        for i in range(256):
            self.look(f"s{i}")
        self.look("s0")
        self.look("extra")
        self.assertIn("s0", aegis._LOOKED)
        self.assertNotIn("s1", aegis._LOOKED)

    def test_new_user_message_forgets_the_session(self):
        self.look("a")
        self.look("b")
        with patch.object(aegis, "_mode", return_value="off"):
            aegis.pre_llm_call("oi", "a", "t")
        self.assertNotIn("a", aegis._LOOKED)
        self.assertIn("b", aegis._LOOKED)


if __name__ == "__main__":
    unittest.main()
