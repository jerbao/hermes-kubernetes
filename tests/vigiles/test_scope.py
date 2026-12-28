"""vigiles scope.py and the middleware's pass-through paths: pure units, no systemd or docker."""

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from plugins import vigiles
from plugins.vigiles import scope

HERMES = os.environ.get("HERMES_SOURCE_DIR", "")
CAP = 600
AMP = lambda c: c.rstrip()[:-1] if c.rstrip().endswith("&") else None  # noqa: E731


def plan(command="make", mode="on", **extra):
    return scope.plan({"command": command, **extra}, mode, 180, CAP, AMP)


class PlanTest(unittest.TestCase):
    def test_foreground_on_ends_after_timeout_plus_slack(self):
        self.assertEqual(plan(), ("fg", 180 + 60))
        self.assertEqual(plan(timeout=30), ("fg", 90))

    def test_foreground_shadow_has_no_deadline(self):
        self.assertEqual(plan(mode="shadow"), ("fg", 0))

    def test_background_flag(self):
        self.assertEqual(plan(background=True), ("bg", 86400))

    def test_max_sec_sets_background_deadline(self):
        self.assertEqual(plan("VIGILES_MAX_SEC=7 ./serve", background=True), ("bg", 7))
        self.assertEqual(plan("VIGILES_MAX_SEC=7 ./serve &"), ("bg", 7))

    def test_max_sec_needs_to_lead_the_command(self):
        self.assertEqual(plan("./serve VIGILES_MAX_SEC=7 x", background=True), ("bg", 86400))

    def test_trailing_amp_is_background(self):
        self.assertEqual(plan("sleep 300 &"), ("bg", 86400))
        self.assertEqual(plan("sleep 300 &", mode="shadow"), ("bg", 0))

    def test_amp_probe_gets_the_raw_command(self):
        seen = []
        scope.plan({"command": "x &"}, "on", 180, CAP, lambda c: seen.append(c))
        self.assertEqual(seen, ["x &"])

    def test_timeout_over_cap_is_background_with_its_bound(self):
        self.assertEqual(plan(timeout=900), ("bg", 960))
        self.assertEqual(plan(timeout=CAP), ("fg", CAP + 60))
        self.assertEqual(plan(timeout=900, mode="shadow"), ("bg", 0))

    def test_default_timeout_over_cap_counts_too(self):
        self.assertEqual(scope.plan({"command": "x"}, "on", 900, CAP, AMP), ("bg", 960))

    def test_bad_timeouts_fall_back_to_default(self):
        for bad in (0, -5, True, "30", None, 1.5):
            self.assertEqual(plan(timeout=bad), ("fg", 240), bad)

    def test_no_command_is_not_wrapped(self):
        for args in (
            {},
            {"command": ""},
            {"command": "  \n"},
            {"command": 7},
            {"command": None},
            None,
            "ls",
            [],
        ):
            self.assertIsNone(scope.plan(args, "on", 180, CAP, AMP), args)

    def test_comment_only_command_is_not_wrapped(self):
        for command in ("# x", "#a\n\n  # b", "  # x\n"):
            self.assertIsNone(plan(command), command)

    def test_comment_before_code_is_still_wrapped(self):
        self.assertEqual(plan("# c\necho ran"), ("fg", 240))

    def test_comment_runs_to_newline_only_as_bash_sees_it(self):
        for command in ("# a\x0cecho x", "# a\rrm x"):
            self.assertIsNone(plan(command), repr(command))

    def test_unicode_space_before_hash_is_code_not_a_comment(self):
        command = "\u3000#;echo RAN"
        self.assertEqual(plan(command), ("fg", 240))
        full = scope.prefix("/nx", "u", 5, "fg", "fg") + command
        self.assertEqual(subprocess.run(["bash", "-n", "-c", full]).returncode, 0)


@unittest.skipUnless(
    HERMES and Path(HERMES, "tools/terminal_tool_guards.py").is_file(), "HERMES_SOURCE_DIR missing"
)
class PrefixIdentityTest(unittest.TestCase):
    """The core classifies the command it receives: the prefix must not change what it sees."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, HERMES)
        cls.addClassCleanup(sys.path.remove, HERMES)
        from tools import terminal_tool_guards as guards

        cls.guards = guards
        cls.prefix = scope.prefix(
            "/run/user/1000/vigiles/0123abcd", "hx-0a1b2c3d-9f8e7d6c", 660, "on", "fg"
        )

    def test_approval_identity_unchanged(self):
        for c in (
            "ls -la",
            "rm -rf /tmp/x",
            "python server.py &",
            "git push --force",
            "hermes gateway run &",
        ):
            with self.subTest(c):
                self.assertEqual(
                    self.guards._approval_identity(c),
                    self.guards._approval_identity(self.prefix + c),
                )

    def test_core_still_strips_trailing_amp(self):
        self.assertIsNotNone(self.guards.trailing_amp_background_command(self.prefix + "sleep 1 &"))
        self.assertIsNone(self.guards.trailing_amp_background_command(self.prefix + "sleep 1"))


class PrefixTest(unittest.TestCase):
    def test_shape_and_quoting(self):
        p = scope.prefix("/run/u 1/vigiles/t", "hx-1", 90, "shadow", "bg")
        self.assertEqual(p, ". '/run/u 1/vigiles/t/v.sh' hx-1 90 shadow bg 2>/dev/null || true && ")

    def test_runs_the_command_even_when_v_sh_fails(self):
        done = subprocess.run(
            ["bash", "-c", scope.prefix("/nonexistent", "hx-1", 0, "on", "fg") + "echo ran"],
            capture_output=True,
            text=True,
        )
        self.assertEqual((done.stdout, done.returncode), ("ran\n", 0))

    def test_comment_then_code_runs_under_the_prefix(self):
        done = subprocess.run(
            ["bash", "-c", scope.prefix("/nonexistent", "hx-1", 0, "on", "fg") + "# c\necho ran"],
            capture_output=True,
            text=True,
        )
        self.assertEqual((done.stdout, done.returncode), ("ran\n", 0))

    def test_v_sh_says_so_when_the_scope_cannot_start(self):
        env = {
            **os.environ,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
            "XDG_RUNTIME_DIR": "/nonexistent",
        }
        done = subprocess.run(
            ["bash", "-c", scope.prefix(str(scope.HOST), "hx-t", 0, "on", "fg") + "echo RAN"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(
            (done.stdout, done.returncode),
            ("vigiles: could not start hx-t.scope; this command runs unwatched\nRAN\n", 0),
        )


class InjectTest(unittest.TestCase):
    LINE = "LINE = 1\n"

    def run_code(self, code):
        out = scope.inject(code, self.LINE)
        compile(out, "cell", "exec")
        return out

    def test_plain_code_gets_line_first(self):
        self.assertEqual(self.run_code("print(1)\n"), self.LINE + "print(1)\n")

    def test_docstring_stays_first(self):
        out = self.run_code('"""doc"""\nprint(1)\n')
        self.assertTrue(out.startswith('"""doc"""'))
        self.assertLess(out.index("LINE = 1"), out.index("print(1)"))

    def test_future_import_stays_before_the_line(self):
        out = self.run_code(
            '"""doc"""\nfrom __future__ import annotations\nfrom __future__ import division\nprint(1)\n'
        )
        self.assertLess(out.index("from __future__ import division"), out.index("LINE = 1"))
        self.assertLess(out.index("LINE = 1"), out.index("print(1)"))
        ns = {}
        exec(out, ns)  # a __future__ import after other code would be a SyntaxError at compile time

    def test_future_without_docstring(self):
        out = self.run_code("from __future__ import annotations\nx = 1\n")
        self.assertTrue(out.startswith("from __future__"))
        self.assertLess(out.index("LINE = 1"), out.index("x = 1"))

    def test_docstring_not_first_statement_is_code(self):
        self.assertEqual(
            self.run_code('x = 1\n"""not a doc"""\n'), self.LINE + 'x = 1\n"""not a doc"""\n'
        )

    def test_multiline_docstring_and_semicolon_tail(self):
        out = self.run_code('"""a\nb"""; x = 2\nprint(x)\n')
        self.assertTrue(out.startswith('"""a\nb"""'))
        self.assertLess(out.index("LINE = 1"), out.index("x = 2"))

    def test_non_ascii_before_future_on_the_same_line(self):
        out = self.run_code('"é"; from __future__ import annotations; y = 3\n')
        self.assertLess(out.index("from __future__"), out.index("LINE = 1"))
        self.assertLess(out.index("LINE = 1"), out.index("y = 3"))

    def test_syntax_error_is_left_to_the_kernel(self):
        self.assertEqual(scope.inject("def (:\n", self.LINE), self.LINE + "def (:\n")

    def test_exact_cut_after_docstring(self):
        self.assertEqual(
            scope.inject('"""doc"""\nprint(1)\n', self.LINE), '"""doc"""\nLINE = 1\n\nprint(1)\n'
        )

    def test_leading_number_is_not_a_docstring(self):
        self.assertEqual(self.run_code("5\nprint(1)\n"), self.LINE + "5\nprint(1)\n")

    def test_ast_line_breaks_only_inside_a_docstring(self):
        for sep in ("\u2028", "\x0c", "\x85"):
            for nl in ("\n", "\r\n"):
                with self.subTest(sep=sep, nl=nl):
                    out = self.run_code(f'"""a{sep}b"""{nl}x = 2{nl}')
                    self.assertEqual(out, f'"""a{sep}b"""\n{self.LINE}{nl}x = 2{nl}')
                    ns = {}
                    exec(out, ns)
                    self.assertEqual((ns["__doc__"], ns["LINE"], ns["x"]), (f"a{sep}b", 1, 2))

    def test_other_from_import_is_not_future(self):
        self.assertEqual(
            self.run_code("from os import path\nx = 1\n"),
            self.LINE + "from os import path\nx = 1\n",
        )


class BundleTest(unittest.TestCase):
    def members(self):
        raw = base64.b64decode(scope.bundle())
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            return {m.name: m for m in tar.getmembers()}

    def test_tar_holds_the_host_scripts(self):
        self.assertEqual(sorted(self.members()), ["bin/docker", "cell-end", "reap", "v.sh"])

    def test_exec_bit_on_all_but_the_sourced_v_sh(self):
        m = self.members()
        for name in ("reap", "cell-end", "bin/docker"):
            self.assertTrue(m[name].mode & 0o111 == 0o111, name)
        self.assertFalse(m["v.sh"].mode & 0o111)

    def test_content_is_the_files_on_disk(self):
        raw = base64.b64decode(scope.bundle())
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            self.assertEqual(tar.extractfile("v.sh").read(), (scope.HOST / "v.sh").read_bytes())

    def test_pycache_is_not_bundled(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "__pycache__").mkdir()
            (Path(d) / "__pycache__" / "x.pyc").write_bytes(b"x")
            (Path(d) / "v.sh").write_text("true\n")
            with patch.object(scope, "HOST", Path(d)):
                raw = base64.b64decode(scope.bundle())
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
                self.assertEqual(tar.getnames(), ["v.sh"])

    def test_version_changes_when_a_file_is_renamed(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a").write_text("same")
            with patch.object(scope, "HOST", Path(d)):
                before = scope.version()
                (Path(d) / "a").rename(Path(d) / "b")
                self.assertNotEqual(scope.version(), before)

    def test_version_follows_content(self):
        before = scope.version()
        self.assertRegex(before, r"\A[0-9a-f]{12}\Z")
        with patch.object(Path, "read_bytes", lambda self: b"other"):
            self.assertNotEqual(scope.version(), before)


class InstallCommandTest(unittest.TestCase):
    def install(self, env):
        return subprocess.run(
            ["sh", "-c", scope.install_command("t1")],
            input=scope.bundle(),
            capture_output=True,
            text=True,
            env=env,
        )

    def env(self, root):
        return {
            **os.environ,
            "HOME": f"{root}/home",
            "XDG_STATE_HOME": f"{root}/state",
            "XDG_RUNTIME_DIR": f"{root}/run",
        }

    def test_unpacks_bundle_from_stdin_and_prints_home(self):
        with self.subTest("real shell"):
            with tempfile.TemporaryDirectory() as root:
                env = self.env(root)
                done = self.install(env)
                home = Path(root, "state", "vigiles", "t1")
                for name in ("v.sh", "reap", "cell-end", "bin/docker"):
                    self.assertTrue((home / name).is_file(), name)
                self.assertTrue((home / "cells").is_dir())
                self.assertTrue(os.access(home / "cell-end", os.X_OK))
                self.assertFalse(Path(root, "run", "vigiles").exists())
                # same env as the command: without DBUS_SESSION_BUS_ADDRESS the bus is looked up under the tmp XDG_RUNTIME_DIR
                has_bus = (
                    subprocess.run(
                        ["sh", "-c", "busctl --user status"], capture_output=True, env=env
                    ).returncode
                    == 0
                )
                self.assertEqual(done.stdout.strip(), f"VIGILES-HOME {home}" if has_bus else "")
                # second run: already installed, stdin is drained and nothing is rewritten
                stamp = (home / "cell-end").stat().st_mtime_ns
                self.install(env)
                self.assertEqual((home / "cell-end").stat().st_mtime_ns, stamp)

    def test_without_xdg_state_home_it_goes_under_home_local_state(self):
        for unset in (True, False):
            with self.subTest(unset=unset), tempfile.TemporaryDirectory() as root:
                env = self.env(root)
                env["XDG_STATE_HOME"] = ""
                if unset:
                    del env["XDG_STATE_HOME"]
                self.install(env)
                self.assertTrue(Path(root, "home/.local/state/vigiles/t1/cell-end").is_file())

    def test_tag_is_part_of_the_path(self):
        self.assertIn("/vigiles/abc123", scope.install_command("abc123"))


FAKE_DOCKER = """
import json, os, sys
from pathlib import Path

d = Path(os.environ["FAKE_DIR"])
a = sys.argv[1:]
with open(d / "docker.log", "a") as f:
    f.write(json.dumps(a) + "\\n")
s = json.loads((d / "state.json").read_text())
key = "label=com.docker.compose.project="
project = next((x[len(key):] for x in a if x.startswith(key)), None)
if "config" in a:
    print(json.dumps({"name": "proj"}))
elif a[:1] == ["ps"]:
    if s.get("ps_fail") in (True, "project" if project else "rows"):
        sys.exit(1)
    for c in s.get("containers", []):
        if "-aq" in a:
            if c.get("project") == project:
                print(c["id"])
        else:
            print(c["id"], c.get("until", ""))
elif a[:1] == ["inspect"]:
    made = {c["id"]: c.get("created") for c in s["containers"]}
    for i in a[3:]:
        print(made[i])
elif a[:2] == ["network", "ls"]:
    for n in s.get("networks", {}).get(project, []):
        print(n)
"""
FAKE_SYSTEMCTL = """
import os, sys
sys.exit(0 if os.environ.get("FAKE_TIMER") == "active" else 3)
"""
FAKE_SYSTEMD_RUN = """
import json, os, sys
with open(os.environ["FAKE_DIR"] + "/systemd-run.log", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
"""


class FakeHost(unittest.TestCase):
    """docker, systemctl and systemd-run are fakes first in PATH: nothing here reaches a real daemon."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.fake = self.tmp / "fake"
        self.dir = self.tmp / "vigiles" / "tag1"
        self.projects = self.tmp / "vigiles" / "projects"
        self.fake.mkdir()
        self.dir.mkdir(parents=True)
        for name, body in (
            ("docker", FAKE_DOCKER),
            ("systemctl", FAKE_SYSTEMCTL),
            ("systemd-run", FAKE_SYSTEMD_RUN),
        ):
            (self.fake / name).write_text(f"#!{sys.executable}\n{body}")
            (self.fake / name).chmod(0o755)
        self.state()

    def state(self, **kw):
        (self.fake / "state.json").write_text(json.dumps(kw))

    def env(self, path, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("VIGILES_", "DOCKER_"))}
        env.update(
            PATH=f"{path}:/usr/bin:/bin",
            FAKE_DIR=str(self.fake),
            DOCKER_HOST="unix:///nonexistent",
        )
        env.update(extra)
        return env

    def log(self, name="docker"):
        path = self.fake / f"{name}.log"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return [json.loads(line) for line in lines]


class ShimTest(FakeHost):
    def setUp(self):
        super().setUp()
        # the shim only acts when its own cgroup ends in the unit: use the one this test runs in
        self.unit = Path("/proc/self/cgroup").read_text().strip().rsplit("/", 1)[-1]
        if not self.unit:
            self.skipTest("the test process is in the root cgroup")

    def shim(self, *args, mode="on", keep=None, **extra):
        env = self.env(
            f"{scope.HOST / 'bin'}:{self.fake}",
            VIGILES_UNIT=self.unit,
            VIGILES_MODE=mode,
            VIGILES_DIR=str(self.dir),
            **extra,
        )
        if keep is not None:
            env["VIGILES_KEEP_SEC"] = keep
        done = subprocess.run(
            [str(scope.HOST / "bin" / "docker"), *args], capture_output=True, text=True, env=env
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stderr

    def check_run(self, keep, seconds):
        before = int(time.time())
        err = self.shim("run", "-d", "img", keep=keep)
        after = int(time.time())
        [argv] = self.log()
        self.assertEqual(argv[:4], ["run", "--label", f"vigiles.unit={self.unit}", "--label"])
        self.assertEqual(argv[5:], ["-d", "img"])
        key, until = argv[4].split("=")
        self.assertEqual(key, "vigiles.until")
        self.assertTrue(before + seconds <= int(until) <= after + seconds, (keep, until))
        self.assertIn(f"will be removed after {seconds} s", err)

    def test_default_deadline_is_three_days(self):
        self.check_run(None, 259200)

    def test_keep_sec_sets_the_deadline_and_reads_leading_zeros_as_decimal(self):
        for keep, seconds in (("60", 60), ("0900", 900), ("08", 8), ("999999999", 999999999)):
            with self.subTest(keep):
                self.check_run(keep, seconds)

    def test_invalid_keep_sec_falls_back_to_the_default(self):
        for keep in ("", "abc", "-1", "1.5", " 5", "5s", "1000000000", "1+1"):
            with self.subTest(keep):
                self.check_run(keep, 259200)

    def test_keep_sec_zero_adds_no_label_and_no_timer(self):
        for keep in ("0", "000"):
            with self.subTest(keep):
                self.assertEqual(self.shim("run", "img", keep=keep), "")
                self.assertEqual(self.log(), [["run", "img"]])
                self.assertEqual(self.log("systemd-run"), [])

    def test_user_arguments_are_preserved(self):
        tail = ["--name", "a b", "-e", "X=", "", "img", "sh", "-c", "echo 'q' *", "run"]
        for head in (
            ["run"],
            ["create"],
            ["container", "run"],
            ["container", "create"],
            ["-H", "unix:///x", "--debug", "run"],
            ["--context", "run", "container", "create"],
        ):
            with self.subTest(head):
                self.shim(*head, *tail)
                [argv] = self.log()
                n = len(head)
                self.assertEqual(argv[:n], head)
                self.assertEqual(argv[n : n + 4 : 2], ["--label", "--label"])
                self.assertEqual(argv[n + 4 :], tail)

    def test_other_subcommands_pass_through(self):
        for args in (["ps", "-a"], ["exec", "c", "run"], ["container", "ls"], ["image", "create"]):
            with self.subTest(args):
                self.assertEqual(self.shim(*args), "")
                self.assertEqual(self.log(), [args])

    def test_shadow_has_no_deadline_no_timer_and_no_mark(self):
        err = self.shim("run", "img", mode="shadow")
        self.assertEqual(self.log(), [["run", "--label", f"vigiles.unit={self.unit}", "img"]])
        self.assertIn("would remove the container after 259200 s", err)
        err = self.shim("compose", "up", "-d", mode="shadow")
        self.assertIn("would remove compose project proj", err)
        self.assertEqual(self.log("systemd-run"), [])
        self.assertFalse(self.projects.exists())

    def test_first_container_starts_the_hourly_timer_and_an_active_one_is_reused(self):
        self.shim("run", "img")
        [argv] = self.log("systemd-run")
        for want in ("--unit=vigiles-reap-tag1", "--on-active=1h", "--on-unit-active=1h"):
            self.assertIn(want, argv)
        self.assertEqual(argv[-1], str(self.dir / "reap"))
        self.shim("run", "img", FAKE_TIMER="active")
        self.assertEqual(self.log("systemd-run"), [])

    def test_new_compose_project_is_marked_with_its_deadline(self):
        for args, keep, want in (
            (["compose", "up", "-d"], None, "259200\n"),
            (["compose", "-f", "x.yaml", "create"], "0070", "70\n"),
        ):
            with self.subTest(args):
                (self.projects / "proj").unlink(missing_ok=True)
                self.shim(*args, keep=keep)
                self.assertEqual((self.projects / "proj").read_text(), want)
                self.assertEqual(self.log()[-1], args)

    def test_marked_project_brought_up_again_takes_the_new_period(self):
        self.shim("compose", "up", keep="70")
        self.state(containers=[{"id": "c1", "project": "proj"}])
        self.shim("compose", "up", keep="90")
        self.assertEqual((self.projects / "proj").read_text(), "90\n")
        # the reaper reads the mtime as the last `up`: the same period must renew it too
        os.utime(self.projects / "proj", (0, 0))
        self.shim("compose", "up", keep="90")
        self.assertGreater((self.projects / "proj").stat().st_mtime, 0)

    def test_existing_project_is_never_marked(self):
        self.state(containers=[{"id": "c1", "project": "proj"}])
        self.assertEqual(self.shim("compose", "up", "-d"), "")
        self.assertFalse((self.projects / "proj").exists())
        self.assertEqual(self.log()[-1], ["compose", "up", "-d"])

    def test_project_docker_could_not_list_is_not_marked(self):
        self.state(ps_fail=True)
        self.shim("compose", "up", "-d")
        self.assertFalse((self.projects / "proj").exists())

    def test_keep_sec_zero_unmarks_a_marked_project_and_marks_no_new_one(self):
        self.shim("compose", "up", keep="0")
        self.assertFalse((self.projects / "proj").exists())
        self.shim("compose", "up")
        self.assertTrue((self.projects / "proj").exists())
        self.state(containers=[{"id": "c1", "project": "proj"}])
        self.shim("compose", "up", keep="0")
        self.assertFalse((self.projects / "proj").exists())


class ReapTest(FakeHost):
    def setUp(self):
        super().setUp()
        shutil.copy(scope.HOST / "reap", self.dir / "reap")
        self.now = int(time.time())

    def reap(self, code=0):
        done = subprocess.run(
            [str(self.dir / "reap")], capture_output=True, text=True, env=self.env(self.fake)
        )
        self.assertEqual(done.returncode, code, done.stderr)
        self.calls = self.log()
        self.assertFalse([c for c in self.calls if {"volume", "--volumes", "-v"} & set(c)])
        return [c for c in self.calls if c[:1] == ["rm"] or c[:2] == ["network", "rm"]]

    def mark(self, name, keep, age=0):
        self.projects.mkdir(exist_ok=True)
        path = self.projects / name
        path.write_text(f"{keep}\n")
        os.utime(path, (self.now - age, self.now - age))
        return path

    def member(self, cid, age, project="proj"):
        made = time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(self.now - age))
        return {"id": cid, "project": project, "created": made}

    def test_removes_only_the_expired_container(self):
        self.state(
            containers=[
                {"id": "old", "until": str(self.now - 1)},
                {"id": "new", "until": str(self.now + 3600)},
            ]
        )
        self.assertEqual(self.reap(), [["rm", "-f", "old"]])
        self.assertEqual(self.calls[0][:4], ["ps", "-a", "--filter", "label=vigiles.until"])

    def test_missing_or_malformed_deadline_keeps_the_container(self):
        bad = ["", "abc", "12abc", "-5", "1.5", "1 2", "a[$(id)]"]
        self.state(containers=[{"id": f"c{i}", "until": u} for i, u in enumerate(bad)])
        self.assertEqual(self.reap(), [])

    def test_docker_ps_error_removes_nothing(self):
        for fail in ("rows", "project"):
            with self.subTest(fail):
                mark = self.mark("proj", 1, age=100)
                self.state(
                    ps_fail=fail,
                    containers=[self.member("c1", 100)],
                    networks={"proj": ["n1"]},
                )
                self.assertEqual(self.reap(code=1), [])
                self.assertTrue(mark.exists())

    def test_compose_period_counts_from_the_newest_container(self):
        # the `up` that made c2 also renewed the mark
        mark = self.mark("proj", 1000, age=100)
        members = [self.member("c1", 5000), self.member("c2", 100)]
        self.state(containers=members, networks={"proj": ["n1"]})
        self.assertEqual(self.reap(), [])
        self.assertTrue(mark.exists())
        self.mark("proj", 1000, age=2000)
        self.state(containers=[members[0], self.member("c2", 2000)], networks={"proj": ["n1"]})
        self.assertEqual(self.reap(), [["rm", "-f", "c1", "c2"], ["network", "rm", "n1"]])
        self.assertFalse(mark.exists())

    def test_project_recreated_outside_the_shim_is_unmarked_and_left_alone(self):
        mark = self.mark("proj", 1000, age=5000)
        self.state(containers=[self.member("c1", 1399)], networks={"proj": ["n1"]})  # 3601 s later
        self.assertEqual(self.reap(), [])
        self.assertFalse(mark.exists())
        self.assertEqual(self.reap(), [])

    def test_container_made_within_the_slack_keeps_the_mark_and_expires_on_time(self):
        self.state(containers=[self.member("c1", 1400)], networks={"proj": ["n1"]})  # 3600 s later
        mark = self.mark("proj", 2000, age=5000)
        self.assertEqual(self.reap(), [])
        self.assertTrue(mark.exists())
        self.mark("proj", 1000, age=5000)
        self.assertEqual(self.reap(), [["rm", "-f", "c1"], ["network", "rm", "n1"]])
        self.assertFalse(mark.exists())

    def test_marked_project_without_containers_waits_for_its_deadline(self):
        mark = self.mark("proj", 1000, age=10)
        self.state(networks={"proj": ["n1"]})
        self.assertEqual(self.reap(), [])
        self.assertTrue(mark.exists())
        self.mark("proj", 1000, age=1001)
        self.assertEqual(self.reap(), [["network", "rm", "n1"]])
        self.assertFalse(mark.exists())

    def test_unmarked_project_and_malformed_mark_are_left_alone(self):
        mark = self.mark("bad", "soon", age=10**6)
        self.state(containers=[self.member("c1", 10**6, "bad"), self.member("c2", 10**6, "other")])
        self.assertEqual(self.reap(), [])
        self.assertTrue(mark.exists())


class NamesTest(unittest.TestCase):
    def test_unit_names(self):
        fg, bg = scope.unit("s", False), scope.unit("s", True)
        self.assertRegex(fg, r"\Ahx-[0-9a-f]{8}-[0-9a-f]{8}\Z")
        self.assertRegex(bg, r"\Ahx-bg-[0-9a-f]{8}-[0-9a-f]{8}\Z")
        self.assertEqual(fg.split("-")[1], bg.split("-")[2])
        self.assertNotEqual(scope.unit("s", False), fg)

    def test_cell_line_runs_the_cell_function(self):
        line = scope.cell_line("hx-c-1", "on", "/h")
        self.assertEqual(line.count("\n"), 1)
        encoded = line.split("b64decode(")[1].split(")")[0]
        src = base64.b64decode(eval(encoded)).decode()
        self.assertTrue(src.rstrip().endswith("cell('hx-c-1', 'on', '/h')"))


class MiddlewarePassThroughTest(unittest.TestCase):
    def call(self, tool, args, mode):
        seen = []
        with (
            patch.object(vigiles, "_mode", return_value=mode),
            patch.object(vigiles, "_home", side_effect=AssertionError("must not touch the host")),
        ):
            out = vigiles.tool_execution(
                tool_name=tool, args=args, next_call=lambda a: seen.append(a) or "result"
            )
        return out, seen

    def test_off_passes_args_unchanged(self):
        for tool, args in (("terminal", {"command": "ls"}), ("execute_code", {"code": "print(1)"})):
            with self.subTest(tool):
                args_before = dict(args)
                out, seen = self.call(tool, args, "off")
                self.assertEqual((out, seen), ("result", [args_before]))
                self.assertIs(seen[0], args)

    def test_unknown_tool_passes_through(self):
        for mode in ("shadow", "on"):
            out, seen = self.call("read_file", {"command": "ls", "code": "x"}, mode)
            self.assertEqual((out, seen), ("result", [{"command": "ls", "code": "x"}]))

    def test_non_dict_args_pass_through(self):
        out, seen = self.call("terminal", None, "on")
        self.assertEqual((out, seen), ("result", [None]))

    def test_mode_defaults_to_shadow_and_rejects_junk(self):
        for value, want in ((None, "shadow"), ("ON", "on"), ("off", "off"), ("bogus", "shadow")):
            with patch.object(vigiles, "setting", lambda n, d=None, v=value: v or d):
                self.assertEqual(vigiles._mode(), want, value)

    def test_blank_command_runs_unwrapped_without_touching_the_host(self):
        tt = types.SimpleNamespace(
            FOREGROUND_MAX_TIMEOUT=CAP, _get_env_config=lambda: {"timeout": 180}
        )
        guards = types.SimpleNamespace(trailing_amp_background_command=AMP)
        with patch.dict(
            sys.modules,
            {
                "tools": types.ModuleType("tools"),
                "tools.terminal_tool": tt,
                "tools.terminal_tool_guards": guards,
            },
        ):
            out, seen = self.call("terminal", {"command": "  "}, "on")
        self.assertEqual(seen, [{"command": "  "}])


class UnwatchedNoteTest(unittest.TestCase):
    def call(self, tool, args):
        tt = types.SimpleNamespace(
            FOREGROUND_MAX_TIMEOUT=CAP, _get_env_config=lambda: {"timeout": 180}
        )
        guards = types.SimpleNamespace(trailing_amp_background_command=AMP)
        seen = []

        def next_call(a):
            seen.append(a)
            return json.dumps({"output": "x", "exit_code": 0})

        with (
            patch.dict(
                sys.modules,
                {
                    "tools": types.ModuleType("tools"),
                    "tools.terminal_tool": tt,
                    "tools.terminal_tool_guards": guards,
                },
            ),
            patch.object(vigiles, "_mode", return_value="on"),
            patch.object(vigiles, "_home", return_value=None),
        ):
            out = vigiles.tool_execution(tool_name=tool, args=args, next_call=next_call)
        self.assertEqual(seen, [args])
        return json.loads(out)

    def test_wrappable_terminal_command_gets_the_note(self):
        out = self.call("terminal", {"command": "echo hi"})
        self.assertEqual(out["vigiles"], vigiles.UNWATCHED)
        self.assertEqual(out["output"], "x")

    def test_comment_only_terminal_command_gets_no_note(self):
        self.assertNotIn("vigiles", self.call("terminal", {"command": "# nada"}))

    def test_cell_with_code_gets_the_note(self):
        out = self.call("execute_code", {"code": "print(1)"})
        self.assertEqual(out["vigiles"], vigiles.UNWATCHED)

    def test_empty_cell_gets_no_note(self):
        for code in ("", "  \n "):
            with self.subTest(code):
                self.assertNotIn("vigiles", self.call("execute_code", {"code": code}))


class HomeProbeTest(unittest.TestCase):
    def setUp(self):
        self.clock = [1000.0]
        for p in (
            patch.object(vigiles.time, "monotonic", lambda: self.clock[0]),
            patch.dict(vigiles._homes, clear=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_failed_probe_is_repeated_after_retry_seconds(self):
        with patch.object(vigiles, "_run", return_value=(0, "no marker here\n")) as run:
            self.assertIsNone(vigiles._home("t"))
            self.clock[0] += vigiles.RETRY_SECONDS - 1
            self.assertIsNone(vigiles._home("t"))
            self.assertEqual(run.call_count, 1)
            self.clock[0] += 1
            self.assertIsNone(vigiles._home("t"))
            self.assertEqual(run.call_count, 2)

    def test_found_home_is_not_probed_again(self):
        with patch.object(
            vigiles, "_run", return_value=(0, "noise\n" + vigiles.MARKER + "/run/u/v\n")
        ) as run:
            self.assertEqual(vigiles._home("t"), "/run/u/v")
            self.clock[0] += 10 * vigiles.RETRY_SECONDS
            self.assertEqual(vigiles._home("t"), "/run/u/v")
            self.assertEqual(run.call_count, 1)

    def test_host_that_gains_a_bus_is_picked_up_on_retry(self):
        with patch.object(vigiles, "_run", side_effect=[(0, ""), (0, vigiles.MARKER + "/h\n")]):
            self.assertIsNone(vigiles._home("t"))
            self.clock[0] += vigiles.RETRY_SECONDS
            self.assertEqual(vigiles._home("t"), "/h")

    def expire(self, run, wait):
        """The probe stays silent one second before `wait` and runs exactly when it elapses."""
        before = run.call_count
        self.clock[0] += wait - 1
        self.assertIsNone(vigiles._home("t"))
        self.assertEqual(run.call_count, before)
        self.clock[0] += 1
        self.assertIsNone(vigiles._home("t"))
        self.assertEqual(run.call_count, before + 1)

    def test_each_failure_doubles_the_wait(self):
        with patch.object(vigiles, "_run", return_value=(0, "")) as run:
            self.assertIsNone(vigiles._home("t"))
            for wait in (60, 120, 240, 480):
                self.expire(run, wait)

    def test_wait_stops_growing_at_retry_max_seconds(self):
        top = vigiles.RETRY_MAX_SECONDS
        with patch.object(vigiles, "_run", return_value=(0, "")) as run:
            self.assertIsNone(vigiles._home("t"))
            waits = []
            while not waits or waits[-1] < top:
                waits.append(min(60 * 2 ** len(waits), top))
                self.expire(run, waits[-1])
            for _ in range(3):
                self.expire(run, top)

    def test_no_bus_warning_is_logged_once_per_key(self):
        with (
            patch.object(vigiles, "_run", return_value=(0, "")) as run,
            patch.object(vigiles, "logger") as log,
        ):
            self.assertIsNone(vigiles._home("t"))
            for wait in (60, 120, 240):
                self.expire(run, wait)
            self.assertEqual(log.warning.call_count, 1)
            self.assertIn("commands run unwrapped", log.warning.call_args.args[0])
            self.assertIsNone(vigiles._home("other"))
            self.assertEqual(log.warning.call_count, 2)

    def test_host_that_gains_a_bus_after_backoff_is_found(self):
        answers = [(0, "")] * 3 + [(0, vigiles.MARKER + "/h\n")]
        with patch.object(vigiles, "_run", side_effect=answers) as run:
            self.assertIsNone(vigiles._home("t"))
            self.expire(run, 60)
            self.expire(run, 120)
            self.clock[0] += 240
            self.assertEqual(vigiles._home("t"), "/h")
            self.clock[0] += 10 * vigiles.RETRY_MAX_SECONDS
            self.assertEqual(vigiles._home("t"), "/h")
            self.assertEqual(run.call_count, 4)

    def test_exception_in_run_backs_off_like_a_missing_bus(self):
        with patch.object(vigiles, "_run", side_effect=TimeoutError("30 s")) as run:
            self.assertIsNone(vigiles._home("t"))
            self.assertEqual(run.call_count, 1)
            for wait in (60, 120, 240):
                self.expire(run, wait)

    def test_exception_in_run_warns_once_and_never_as_missing_bus(self):
        with (
            patch.object(vigiles, "_run", side_effect=TimeoutError("30 s")) as run,
            patch.object(vigiles, "logger") as log,
        ):
            self.assertIsNone(vigiles._home("t"))
            for wait in (60, 120, 240):
                self.expire(run, wait)
            self.assertEqual(log.warning.call_count, 1)
            self.assertIn("could not install on the terminal host", log.warning.call_args.args[0])
            self.assertEqual(log.warning.call_args.args[1:], (run.side_effect,))
            self.assertIsNone(vigiles._home("other"))
            self.assertEqual(log.warning.call_count, 2)

    def test_home_found_after_an_exception_is_returned_and_cached(self):
        answers = [TimeoutError("30 s"), (0, vigiles.MARKER + "/h\n")]
        with patch.object(vigiles, "_run", side_effect=answers) as run:
            self.assertIsNone(vigiles._home("t"))
            self.clock[0] += vigiles.RETRY_SECONDS
            self.assertEqual(vigiles._home("t"), "/h")
            self.clock[0] += 10 * vigiles.RETRY_MAX_SECONDS
            self.assertEqual(vigiles._home("t"), "/h")
            self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
