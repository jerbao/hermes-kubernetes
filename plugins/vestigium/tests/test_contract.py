"""The Hermes interface vestigium calls, checked against the real patched Hermes (patch 0029)."""

import importlib.util
import inspect
import unittest

HERMES = (
    importlib.util.find_spec("tools") is not None and importlib.util.find_spec("agent") is not None
)


def params(fn):
    return list(inspect.signature(fn).parameters.values())


@unittest.skipUnless(HERMES, "Hermes is not importable")
class HermesContractTest(unittest.TestCase):
    def test_checkpoint_remote(self):
        from tools import checkpoint_remote as m

        self.assertEqual(params(m.is_remote_backend), [])
        self.assertEqual([p.name for p in params(m.remote_env)][:1], ["task_id"])

    def test_checkpoint_remote_list_failed(self):
        from tools import checkpoint_remote as m

        self.assertTrue(issubclass(m.ListFailed, Exception))

    def test_terminal_env(self):
        from tools.terminal_scope import terminal_env

        self.assertEqual([p.name for p in params(terminal_env)][:2], ["name", "default"])

    def test_resolve_checkpoint_ref(self):
        from agent.checkpoints.refs import resolve_checkpoint_ref as r

        self.assertEqual(r([{"hash": "abcdef12"}], "1"), "abcdef12")
        self.assertEqual(r([], "deadbeef"), "deadbeef")
        with self.assertRaises(ValueError):
            r([{"hash": "abcdef12"}], "9")

    def test_checkpoint_manager(self):
        from tools.checkpoint_manager import CheckpointManager as M

        self.assertEqual(
            [p.name for p in params(M.unsupported_backend_reason)][:2], ["self", "task_id"]
        )
        self.assertEqual([p.name for p in params(M.list_all_checkpoints)], ["self"])
        self.assertEqual(
            [p.name for p in params(M.diff)][:3], ["self", "working_dir", "commit_hash"]
        )
        restore = {p.name: p for p in params(M.restore)}
        self.assertEqual(list(restore)[:3], ["self", "working_dir", "commit_hash"])
        for kw in ("safe", "strict"):
            self.assertIn(kw, restore)
            self.assertIs(restore[kw].default, False)


if __name__ == "__main__":
    unittest.main()
