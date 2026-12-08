"""gate.check on execute_code and process_manage: writes into a git repo are blocked, scratch and reads pass."""

import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from plugins.aegis.gates import gate


class CodeToolsGateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = os.path.realpath(tmp.name)
        self.scratch, self.repo = os.path.join(root, "scratch"), os.path.join(root, "repo")
        os.makedirs(self.scratch)
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        open(os.path.join(self.repo, "m.py"), "w").close()
        self.m = os.path.join(self.repo, "m.py")
        for p in (
            patch.object(gate, "SCRATCH_DIRS", (self.scratch,)),
            # the System One call is offline here: an unresolved write that reaches it fails closed
            patch.object(gate, "disambiguate_unresolved", return_value=(True, 1.0)),
            patch.object(gate.audit, "write"),
        ):
            p.start()
            self.addCleanup(p.stop)
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def check(self, tool, **args):
        return gate.check(tool, args)

    def blocked(self, tool, reason="uncovered", **args):
        verdict = self.check(tool, **args)
        self.assertFalse(verdict.allow, args)
        self.assertEqual(verdict.reason, reason, args)

    def allowed(self, tool, **args):
        self.assertTrue(self.check(tool, **args).allow, args)

    def test_execute_code_open_write_in_repo(self):
        self.blocked("execute_code", code=f"open({self.m!r}, 'w').write('1')")

    def test_execute_code_subprocess_sed_in_repo(self):
        self.blocked(
            "execute_code",
            code=f"import subprocess\nsubprocess.run(['sed', '-i', 's/a/b/', {self.m!r}])",
        )

    def test_execute_code_subprocess_shell_redirect_in_repo(self):
        self.blocked(
            "execute_code",
            code=f"import subprocess\nsubprocess.run('echo 1 > {self.m}', shell=True)",
        )

    def test_execute_code_dynamic_destination_unresolved(self):
        self.blocked("execute_code", "unresolved", code="p = 'm.py'\nopen(p, 'w').write('1')")

    def test_process_manage_submit_redirect_in_repo(self):
        self.blocked("process_manage", action="submit", session_id="s", data=f"echo 1 > {self.m}")

    def test_process_manage_write_sed_in_repo(self):
        self.blocked(
            "process_manage", action="write", session_id="s", data=f"sed -i s/a/b/ {self.m}\n"
        )

    def test_execute_code_print_allowed(self):
        self.allowed("execute_code", code="print(1)")

    def test_execute_code_scratch_write_allowed(self):
        self.allowed("execute_code", code=f"open({self.scratch + '/m.py'!r}, 'w').write('1')")

    def test_process_manage_poll_allowed(self):
        self.allowed("process_manage", action="poll", session_id="s", data=f"echo 1 > {self.m}")

    def test_process_manage_submit_scratch_allowed(self):
        self.allowed(
            "process_manage", action="submit", session_id="s", data=f"echo 1 > {self.scratch}/m.py"
        )

    def test_terminal_still_blocked(self):
        self.blocked("terminal", command=f"echo 1 > {self.m}")


if __name__ == "__main__":
    unittest.main()
