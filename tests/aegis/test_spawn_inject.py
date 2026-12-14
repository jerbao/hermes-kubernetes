"""spawn.inject: the prelude goes after the docstring and the ``from __future__`` imports."""

import subprocess
import sys
import unittest

from plugins.aegis.gates import spawn

CHANNEL = "/nonexistent-aegis-channel"
MARK = spawn.prelude(CHANNEL)


def sh(command, timeout):
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout


def one_shot(args):
    p = subprocess.run(
        [sys.executable, "-c", args["code"]], capture_output=True, text=True, timeout=60
    )
    return p.returncode, p.stdout.strip(), p.stderr


class InjectTest(unittest.TestCase):
    def run_cell(self, code):
        seen = []

        def check(command, cwd, refuse=False):
            seen.append(command)
            return {"allow": True}

        out = spawn.run({"code": code}, one_shot, sh, check)
        return out, seen

    def assert_hooked(self, code, expect_out):
        final = spawn.inject(code, CHANNEL)
        compile(final, "<cell>", "exec")
        (rc, out, err), seen = self.run_cell(code)
        self.assertEqual((rc, out), (0, expect_out), err)
        self.assertEqual(seen, ["true"])
        return final

    def test_future_alone_stays_first(self):
        code = "from __future__ import annotations\nimport os; os.system('true'); print('RAN')"
        final = self.assert_hooked(code, "RAN")
        self.assertTrue(final.startswith("from __future__ import annotations\n" + MARK))

    def test_future_with_import_on_the_same_line(self):
        code = "from __future__ import annotations; import os\nos.system('true'); print('RAN')"
        final = self.assert_hooked(code, "RAN")
        self.assertTrue(
            final.startswith("from __future__ import annotations\n" + MARK + "import os\n")
        )

    def test_two_futures_are_both_before_the_prelude(self):
        code = "from __future__ import annotations\nfrom __future__ import division\nimport os; os.system('true'); print(1/2)"
        final = self.assert_hooked(code, "0.5")
        self.assertLess(final.index("import division"), final.index(MARK))

    def test_docstring_then_future(self):
        code = '"""doc"""\nfrom __future__ import annotations; import os; os.system("true"); print("RAN")'
        final = self.assert_hooked(code, "RAN")
        self.assertTrue(final.startswith('"""doc"""\nfrom __future__ import annotations\n' + MARK))

    def test_multiline_docstring_then_multiline_future(self):
        code = (
            '"""one\ntwo é\n"""\nfrom __future__ import (\n    annotations,\n    division,\n)\n'
            "import os; os.system('true'); print('RAN')"
        )
        self.assert_hooked(code, "RAN")

    def test_docstring_only(self):
        final = self.assert_hooked('"""doc"""\nimport os; os.system("true"); print("RAN")', "RAN")
        self.assertTrue(final.startswith('"""doc"""\n' + MARK))

    def test_crlf(self):
        self.assert_hooked(
            "from __future__ import annotations\r\nimport os\r\nos.system('true')\r\nprint('RAN')\r\n",
            "RAN",
        )

    def test_docstring_with_line_breaks_only_str_splitlines_knows(self):
        for sep in ("\u2028", "\x0c", "\x85"):
            for nl in ("\n", "\r\n"):
                with self.subTest(sep=sep, nl=nl):
                    code = f'"""a{sep}b"""{nl}import os{nl}os.system("true"){nl}print("RAN"){nl}'
                    final = self.assert_hooked(code, "RAN")
                    self.assertTrue(final.startswith(f'"""a{sep}b"""\n' + MARK))

    def test_non_ascii_in_the_last_skipped_line(self):
        final = self.assert_hooked('"""é"""; import os; os.system("true"); print("RAN")', "RAN")
        self.assertTrue(final.startswith('"""é"""\n' + MARK + "import os"))

    def test_string_after_a_future_is_not_a_docstring(self):
        code = "from __future__ import annotations\n'''x'''\nimport os; os.system('true'); print('RAN')"
        final = self.assert_hooked(code, "RAN")
        self.assertTrue(
            final.startswith("from __future__ import annotations\n" + MARK + "\n'''x'''")
        )

    def test_neither_prefixes_the_cell(self):
        code = "x: int = 1\nimport os; os.system('true'); print('PLAIN')"
        self.assertEqual(spawn.inject(code, CHANNEL), MARK + code)
        self.assert_hooked(code, "PLAIN")

    def test_later_docstring_is_not_a_docstring(self):
        code = "import os\n'''not a doc'''\nos.system('true'); print('RAN')"
        self.assertEqual(spawn.inject(code, CHANNEL), MARK + code)

    def test_syntax_error_only_prefixes(self):
        code = "from __future__ import annotations\nprint(("
        self.assertEqual(spawn.inject(code, CHANNEL), MARK + code)

    def test_refusal_still_blocks_after_the_future(self):
        code = (
            "from __future__ import annotations\nimport os; os.system('rm -f /nonexistent-aegis-x')"
        )
        (rc, out, err), _ = (
            lambda s: (
                spawn.run(
                    {"code": code},
                    one_shot,
                    sh,
                    lambda c, d, r=False: s.append(c) or {"allow": False, "reason": "no"},
                ),
                s,
            )
        )([])
        self.assertNotEqual(rc, 0)
        self.assertIn("PermissionError", err)


if __name__ == "__main__":
    unittest.main()
