"""Variables assigned in the same command: shell.parse expands the literals, keeps the rest unresolved."""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fundamentum.shell import parse
from plugins.aegis.gates import gate

D = "/tmp/scr"


class ParseVarsTest(unittest.TestCase):
    def ok(self, cmd, *files):
        plan = parse(cmd, "/tmp")
        self.assertEqual((plan.files, plan.unresolved), (list(files), False), cmd)

    def unresolved(self, cmd):
        plan = parse(cmd, "/tmp")
        self.assertTrue(plan.unresolved, cmd)
        self.assertNotIn(f"{D}/f", plan.files, cmd)
        self.assertNotIn("/srv/repo/f", plan.files, cmd)

    def test_name_assigned_twice_stays_unresolved(self):
        self.unresolved(f"B={D}; B=/srv/repo; echo > $B/f")

    def test_value_from_unknown_variable(self):
        self.unresolved("A=$NOPE; echo > $A/f")

    def test_inline_python_path(self):
        self.ok(
            f"B={D}; python3 -c \"from pathlib import Path; Path('$B/f').write_text('1')\"",
            f"{D}/f",
        )

    def test_quoted_value_braced_use(self):
        self.ok(f"B='{D}' && echo > \"${{B}}/f\"", f"{D}/f")

    def test_export(self):
        self.ok(f"export B={D}; tee $B/f", f"{D}/f")

    def test_chained_variables(self):
        self.ok(f"A={D}; B=$A/sub; echo > $B/f", f"{D}/sub/f")

    def test_command_substitution(self):
        self.unresolved("B=$(mktemp -d); echo > $B/f")

    def test_reassigned_to_substitution(self):
        self.unresolved(f"B={D}; B=$(pwd); echo > $B/f")

    def test_use_before_assignment(self):
        self.unresolved(f"echo > $B/f; B={D}")

    def test_unknown_environment_variable(self):
        self.unresolved("echo > $HOME_UNKNOWN_X/f")

    def test_prefix_assignment_not_for_own_command(self):
        self.unresolved(f"B={D} tee $B/f")

    def test_same_variable_pointing_at_repo(self):
        self.ok("B=/srv/repo; echo > $B/f", "/srv/repo/f")


class GateVarsTest(unittest.TestCase):
    def test_scratch_allowed_repo_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            scratch, repo = os.path.join(tmp, "scratch"), os.path.join(tmp, "repo")
            os.makedirs(scratch)
            os.makedirs(repo)
            subprocess.run(["git", "init", "-q", repo], check=True)
            open(os.path.join(repo, "m.py"), "w").close()
            with patch.object(gate, "SCRATCH_DIRS", (scratch,)):

                def run(base, name):
                    cmd = f"B={base}; echo x > $B/{name}"
                    return gate._check_shell({"command": cmd, "workdir": tmp}, set())

                self.assertTrue(run(scratch, "m.py").allow)
                verdict = run(repo, "m.py")
                self.assertFalse(verdict.allow)
                self.assertEqual(verdict.reason, "uncovered")


if __name__ == "__main__":
    unittest.main()
