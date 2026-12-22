import unittest
from unittest import mock

import sequela

RES = "~/mesh-worktrees/bancada"
INDEX = {
    "cleaners": [],
    "violations": [
        {
            "repo": "r",
            "resource": RES,
            "where": "docs/architecture/couplings.md:5",
            "message": f"no cleaner for {RES} (any)",
        }
    ],
}
LINE = f"sequela: {RES}: no cleaner for {RES} (any) (docs/architecture/couplings.md:5)"


class HookTests(unittest.TestCase):
    def call(self, index, **kw):
        with mock.patch.object(sequela, "_index", index):
            return sequela.transform_tool_result(**kw)

    def test_mkdir_in_bancada_appends_line(self):
        got = self.call(
            INDEX,
            tool_name="terminal",
            result="ok",
            args={"command": "mkdir -p /home/nyra/mesh-worktrees/bancada/x"},
        )
        self.assertEqual(got, f"ok\n{LINE}")

    def test_no_index_returns_none(self):
        self.assertIsNone(
            self.call(
                None,
                tool_name="terminal",
                result="ok",
                args={"command": "mkdir -p /home/nyra/mesh-worktrees/bancada/x"},
            )
        )

    def test_exception_does_not_propagate(self):
        self.assertIsNone(self.call(INDEX, tool_name="terminal", result="ok", args=5))


if __name__ == "__main__":
    unittest.main()
