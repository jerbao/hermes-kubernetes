"""execute_code subprocess gate: the check sees the final argv of each process the script starts."""

import glob
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import plugins.aegis as aegis
from plugins.aegis.gates import spawn

SERVER = r"""
import json, sys, io, contextlib
g = {"__name__": "__main__"}
for line in sys.stdin:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            exec(json.loads(line), g)
        except BaseException as e:
            print("EXC", type(e).__name__, e)
    print(json.dumps(buf.getvalue()), flush=True)
"""


def refusing(command, cwd, refuse=False):
    """Allows every argv; refuses a ctypes request as the real check does."""
    if refuse:
        return {
            "allow": False,
            "reason": f"Aegis: {command} through ctypes is blocked; use subprocess.",
        }
    return {"allow": True}


def sh(command, timeout):
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout


def one_shot(args):
    p = subprocess.run(
        [sys.executable, "-c", args["code"]], capture_output=True, text=True, timeout=60
    )
    return p.stdout + p.stderr


class Kernel:
    """One interpreter that outlives its cells, like the execute_code kernel."""

    def __init__(self):
        self.p = subprocess.Popen(
            [sys.executable, "-c", SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )

    def __call__(self, args):
        self.p.stdin.write(json.dumps(args["code"]) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def close(self):
        self.p.stdin.close()
        self.p.wait(10)


class SpawnGateTest(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.channels = []

    def run_cell(self, code, check, child=one_shot, run=None, on=True):
        base = run or sh

        def tracked(command, timeout):
            rc, out = base(command, timeout)
            if "mktemp" in command and rc == 0:
                self.channels.append(out.strip())
            return rc, out

        return spawn.run({"code": code}, child, tracked, check, on=on)

    def deny_repo(self, command, cwd, refuse=False):
        self.seen.append((command, cwd))
        return {"allow": "repo" not in command, "reason": "blocked: " + command}

    def test_final_argv_is_checked_for_every_way_to_start_a_process(self):
        out = self.run_cell(
            "import subprocess, os\n"
            'target = "re" + "po"\n'
            'print("A", subprocess.run(["echo", "ok"], capture_output=True, text=True).stdout.strip())\n'
            'for n, f in (("shell", lambda: subprocess.run("touch /tmp/" + target, shell=True)),\n'
            '             ("system", lambda: os.system("echo " + target)),\n'
            '             ("execvp", lambda: os.execvp("echo", ["echo", target])),\n'
            '             ("posix", lambda: os.posix_spawn("/bin/echo", ["echo", target], os.environ))):\n'
            '    try:\n        f(); print("PASSOU", n)\n'
            '    except PermissionError as e: print("BLOCKED", n, e)\n',
            self.deny_repo,
        )
        self.assertIn("A ok", out)
        self.assertNotIn("PASSOU", out)
        for n, cmd in (
            ("shell", "/bin/sh -c 'touch /tmp/repo'"),
            ("system", "echo repo"),
            ("execvp", "echo repo"),
            ("posix", "echo repo"),
        ):
            self.assertIn(f"BLOCKED {n} blocked: {cmd}", out)
        self.assertIn("echo ok", [c for c, _ in self.seen])
        self.assertTrue(all(cwd == os.getcwd() for _, cwd in self.seen))

    def test_session_cwd_is_not_left_in_the_channel(self):
        start = self.enterContext(TemporaryDirectory())
        session = {"cwd": start}

        def remote(command, timeout):
            # like the Hermes terminal: the session adopts the cwd the command ends in
            done = subprocess.run(
                ["sh", "-c", command + "\nprintf '\\n__CWD__%s' \"$(pwd)\""],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=session["cwd"],
            )
            out, _, session["cwd"] = done.stdout.rpartition("\n__CWD__")
            return done.returncode, out

        out = self.run_cell(
            'import subprocess\nprint("A", subprocess.run(["echo", "ok"], capture_output=True, text=True).stdout.strip())\n',
            lambda c, w, r=False: {"allow": True},
            run=remote,
        )
        self.assertIn("A ok", out)
        self.assertTrue(self.channels[0].startswith(spawn.PREFIX))
        self.assertFalse(os.path.exists(self.channels[0]))
        self.assertEqual(session["cwd"], start)

    def mp_cell(self, check):
        marker = os.path.join(self.tmp, "filho")
        out = self.run_cell(
            "import multiprocessing, os\n"
            "try:\n"
            '    p = multiprocessing.get_context("spawn").Process(target=os.mkdir, args=(%r,))\n'
            "    p.start(); p.join(30)\n"
            '    print("RODOU", p.exitcode)\n'
            "except PermissionError as e:\n"
            '    print("BLOCKED", e)\n' % marker,
            check,
        )
        return out, marker

    def test_multiprocessing_spawn_is_refused_when_the_gate_denies(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        out, marker = self.mp_cell(lambda c, w, r=False: {"allow": False, "reason": "blocked"})
        self.assertIn("BLOCKED blocked", out)
        self.assertNotIn("RODOU", out)
        self.assertFalse(os.path.exists(marker))

    def test_multiprocessing_spawn_runs_when_the_gate_allows(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        out, marker = self.mp_cell(lambda c, w, r=False: self.seen.append(c) or {"allow": True})
        self.assertIn("RODOU 0", out)
        self.assertTrue(os.path.isdir(marker))
        self.assertTrue(self.seen)

    def test_ctypes_libc_system_is_blocked_but_other_symbols_work(self):
        out = self.run_cell(
            "import ctypes, os\n"
            "libc = ctypes.CDLL(None)\n"
            "try:\n"
            '    libc.system\n    print("PASSOU")\n'
            "except AttributeError as e:\n"
            '    print("BLOCKED", e)\n'
            'print("PID", libc.getpid() == os.getpid())\n',
            refusing,
        )
        self.assertIn(
            "BLOCKED Aegis: ctypes system() through ctypes is blocked; use subprocess.", out
        )
        self.assertNotIn("PASSOU", out)
        self.assertIn("PID True", out)

    def libc_cell(self, body):
        return self.run_cell("import ctypes\nlibc = ctypes.CDLL(None)\n" + body, refusing)

    def test_ctypes_refuses_every_libc_spawn_variant(self):
        for name in ("syscall", "__libc_system", "execveat", "__libc_fork", "_Fork"):
            with self.subTest(name=name):
                out = self.libc_cell(
                    "try:\n"
                    f'    libc.{name}\n    print("PASSOU")\n'
                    "except AttributeError as e:\n"
                    '    print("BLOCKED", e)\n'
                )
                self.assertNotIn("PASSOU", out)
                self.assertIn(f"BLOCKED Aegis: ctypes {name}() through ctypes is blocked", out)

    def test_ctypes_blocked_symbol_reads_as_missing_to_hasattr(self):
        out = self.libc_cell(
            'print("FORK", hasattr(libc, "fork"))\nprint("PID", hasattr(libc, "getpid"))\n'
        )
        self.assertIn("FORK False", out)
        self.assertIn("PID True", out)

    def test_ctypes_dlsym_and_dlvsym_are_blocked_but_puts_is_not(self):
        out = self.libc_cell(
            "for name in ('dlsym', 'dlvsym'):\n"
            "    try:\n"
            "        getattr(libc, name)\n"
            '        print("PASSOU", name)\n'
            "    except AttributeError as e:\n"
            '        print("BLOCKED", name, e)\n'
            'print("PUTS", libc.puts is not None)\n'
        )
        self.assertNotIn("PASSOU", out)
        for name in ("dlsym", "dlvsym"):
            self.assertIn(f"BLOCKED {name} Aegis: ctypes {name}() through ctypes is blocked", out)
        self.assertIn("PUTS True", out)

    def install_in_child(self, channel):
        code = f"from plugins.aegis.gates import spawn_hook\nspawn_hook.install({channel!r})"
        env = {**os.environ, "PYTHONPATH": os.getcwd()}
        subprocess.run([sys.executable, "-c", code], check=True, env=env, capture_output=True)

    def test_install_writes_sitecustomize_once_per_content_and_leaves_no_tmp(self):
        channel = self.enterContext(TemporaryDirectory())
        target = os.path.join(channel, "sitecustomize.py")
        self.install_in_child(channel)
        first = os.stat(target)
        self.assertIn(f"install({channel!r})", Path(target).read_text())
        self.install_in_child(channel)
        second = os.stat(target)
        self.assertEqual((second.st_ino, second.st_mtime_ns), (first.st_ino, first.st_mtime_ns))
        self.assertEqual(os.listdir(channel), ["sitecustomize.py"])

    def test_install_swaps_a_stale_sitecustomize_in_whole(self):
        channel = self.enterContext(TemporaryDirectory())
        target = os.path.join(channel, "sitecustomize.py")
        with open(target, "w") as f:
            f.write("stale\n")
        before = os.stat(target).st_ino
        self.install_in_child(channel)
        self.assertNotEqual(os.stat(target).st_ino, before)
        self.assertIn("aegis_spawn", Path(target).read_text())
        self.assertEqual(os.listdir(channel), ["sitecustomize.py"])

    def test_ctypes_common_libc_symbols_pass(self):
        for name in ("getpid", "malloc", "strlen", "uname", "sysconf", "dlopen"):
            with self.subTest(name=name):
                out = self.libc_cell(f'print("OK", getattr(libc, "{name}") is not None)\n')
                self.assertIn("OK True", out)

    def test_ctypes_libc_system_works_with_gates_off_in_a_fresh_kernel(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        out = self.run_cell(
            'import ctypes\nprint("rc", ctypes.CDLL(None).system(b"true"))',
            self.deny_repo,
            child=kernel,
            on=False,
        )
        self.assertIn("rc 0", out)

    def test_popen_and_its_fork_exec_ask_the_check_once(self):
        self.run_cell('import subprocess\nsubprocess.run(["true"])', self.deny_repo)
        self.assertEqual(self.seen, [("true", os.getcwd())])

    def test_unreachable_channel_blocks(self):
        out = one_shot(
            {
                "code": spawn.inject(
                    'import os\ntry:\n    os.system("echo escapou")\n'
                    'except PermissionError as e:\n    print("BLOCKED", e)',
                    spawn.PREFIX + "inexistente",
                )
            }
        )
        self.assertNotIn("BLOCKED", out)
        self.assertNotIn("escapou", out)  # the cell dies in the prelude, before any of its code
        self.assertIn("FileNotFoundError", out)

    def test_popen_cwd_reaches_the_check(self):
        self.run_cell('import subprocess\nsubprocess.run(["true"], cwd="/usr")', self.deny_repo)
        self.assertIn(("true", "/usr"), self.seen)

    def test_allowed_command_runs_and_output_comes_back(self):
        out = self.run_cell(
            'import os\nprint("rc", os.system("echo liberado"))',
            lambda c, w, r=False: {"allow": True},
        )
        self.assertIn("liberado", out)
        self.assertIn("rc 0", out)

    def test_check_that_raises_fails_closed(self):
        out = self.run_cell(
            'import os\ntry:\n    os.system("echo escapou")\nexcept PermissionError as e:\n'
            '    print("BLOCKED", e)',
            lambda c, w, r=False: 1 / 0,
        )
        self.assertIn("BLOCKED Aegis: the subprocess gate failed", out)
        self.assertNotIn("escapou\n", out.replace("BLOCKED", ""))

    def test_unanswered_channel_blocks(self):
        def deaf(command, timeout):
            if "mktemp" in command or command.startswith("rm -rf"):
                return sh(command, timeout)
            return 0, ""

        src = spawn._SOURCE
        import base64

        short = base64.b64encode(
            base64.b64decode(src).replace(b"WAIT = 60.0", b"WAIT = 1.0")
        ).decode()
        with patch.object(spawn, "_SOURCE", short):
            out = self.run_cell(
                'import os\ntry:\n    os.system("echo escapou")\nexcept PermissionError as e:\n'
                '    print("BLOCKED", e)',
                lambda c, w, r=False: {"allow": True},
                run=deaf,
            )
        self.assertIn("BLOCKED Aegis: the gate did not answer", out)

    def test_mode_off_does_not_consult(self):
        calls = []
        sent = []

        def run(command, timeout):
            calls.append(command)
            return 1, ""

        res = spawn.run(
            {"code": "print(1)"},
            lambda a: sent.append(a) or "ok",
            run,
            lambda c, w, r=False: calls.append("check"),
            on=False,
        )
        self.assertEqual((res, calls), ("ok", []))
        self.assertEqual(sent[0]["code"], spawn.prelude(None) + "print(1)")
        self.assertIn("install(None)", spawn.prelude(None))

    def test_mode_off_in_a_real_cell_runs_without_check(self):
        out = self.run_cell('import os\nos.system("echo repo")', self.deny_repo, on=False)
        self.assertIn("repo", out)
        self.assertEqual(self.seen, [])

    def test_kernel_second_install_repoints_and_old_verdict_is_not_reused(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        verdicts = iter([True, False])
        asked = []

        def check(command, cwd, refuse=False):
            asked.append(command)
            return {"allow": next(verdicts), "reason": "blocked"}

        cell = 'import os\ntry:\n    print("rc", os.system("echo mesmo >/dev/null"))\nexcept PermissionError as e:\n    print("BLOCKED", e)'
        first = self.run_cell(cell, check, child=kernel)
        second = self.run_cell(cell, check, child=kernel)
        self.assertIn("rc 0", first)
        self.assertIn("BLOCKED blocked", second)
        self.assertEqual(asked, ["echo mesmo >/dev/null"] * 2)
        # one hook only: the second install re-pointed the first
        count = self.run_cell(
            'import sys\nprint("N", len(sys._aegis_spawn), sys._aegis_spawn["cell"])',
            lambda c, w, r=False: {"allow": True},
            child=kernel,
        )
        self.assertIn("N 2 2", count)

    def test_kernel_cell_after_mode_off_is_not_gated(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        self.run_cell("print(1)", lambda c, w, r=False: {"allow": True}, child=kernel)
        out = self.run_cell(
            'import os\nprint("rc", os.system("echo repo >/dev/null"))',
            self.deny_repo,
            child=kernel,
            on=False,
        )
        self.assertEqual(self.seen, [])
        self.assertIn("rc 0", out)

    def test_mode_off_in_a_fresh_kernel_installs_no_hook(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        out = self.run_cell(
            'import os, sys\nprint("H", getattr(sys, "_aegis_spawn", "NO-HOOK"))\n'
            'print("rc", os.system("echo repo >/dev/null"))',
            self.deny_repo,
            child=kernel,
            on=False,
        )
        self.assertIn("H NO-HOOK", out)
        self.assertIn("rc 0", out)
        self.assertEqual(self.seen, [])

    def test_mode_off_after_on_keeps_the_hook_pointed_at_none(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        self.run_cell("print(1)", lambda c, w, r=False: {"allow": True}, child=kernel)
        out = self.run_cell(
            'import os, sys\nprint("S", sys._aegis_spawn["dir"], sys._aegis_spawn["cell"])\n'
            'print("rc", os.system("echo repo >/dev/null"))',
            self.deny_repo,
            child=kernel,
            on=False,
        )
        self.assertIn("S None 1", out)
        self.assertIn("rc 0", out)
        self.assertEqual(self.seen, [])

    def test_channel_dir_is_removed_at_the_end(self):
        before = set(glob.glob(spawn.PREFIX + "*"))
        self.run_cell('import os\nos.system("true")', lambda c, w, r=False: {"allow": True})
        self.assertEqual(len(self.channels), 1)
        self.assertTrue(self.channels[0].startswith(spawn.PREFIX))
        self.assertFalse(os.path.exists(self.channels[0]))
        self.assertEqual(set(glob.glob(spawn.PREFIX + "*")), before)

    def test_channel_dir_is_removed_when_the_cell_raises(self):
        def boom(args):
            raise RuntimeError("kernel caiu")

        with self.assertRaises(RuntimeError):
            self.run_cell("print(1)", lambda c, w, r=False: {"allow": True}, child=boom)
        self.assertFalse(os.path.exists(self.channels[0]))

    def prune_cell(self, tmp, run=None):
        with patch.object(spawn, "PREFIX", os.path.join(tmp, "aegis-spawn.")):
            return self.run_cell("print(1)", lambda c, w, r=False: {"allow": True}, run=run)

    def test_stale_sibling_channel_is_pruned_and_fresh_or_foreign_kept(self):
        import time

        with TemporaryDirectory() as tmp:
            old, fresh, other = (
                os.path.join(tmp, n) for n in ("aegis-spawn.old", "aegis-spawn.fresh", "other-old")
            )
            for d in (old, fresh, other):
                os.mkdir(d)
            for d in (old, other):
                os.utime(d, (time.time() - 7200,) * 2)
            self.prune_cell(tmp)
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.isdir(fresh))
            self.assertTrue(os.path.isdir(other))

    def test_channel_30_minutes_old_is_kept(self):
        import time

        with TemporaryDirectory() as tmp:
            edge = os.path.join(tmp, "aegis-spawn.edge")
            os.mkdir(edge)
            t = time.time() - 30 * 60
            os.utime(edge, (t, t))
            self.prune_cell(tmp)
            self.assertTrue(os.path.isdir(edge))

    def test_failing_find_does_not_stop_the_cell(self):
        with TemporaryDirectory() as tmp:
            out = self.prune_cell(
                tmp, run=lambda c, t: sh(c.replace("find ", "find-does-not-exist ", 1), t)
            )
            self.assertIn("1", out)
            self.assertEqual(len(self.channels), 1)
            self.assertTrue(self.channels[0].startswith(os.path.join(tmp, "aegis-spawn.")))

    def test_mktemp_failing_blocks_without_running(self):
        ran = []
        for run in (
            lambda c, t: (1, ""),
            lambda c, t: (0, "/etc/outro"),
            lambda c, t: 1 / 0,
            lambda c, t: (1, spawn.PREFIX + "XXXXXXXXXX"),
        ):
            res = spawn.run(
                {"code": "print(1)"},
                lambda a: ran.append(a),
                run,
                lambda c, w, r=False: {"allow": True},
            )
            self.assertIn("execute_code blocked", json.loads(res)["error"])
        self.assertEqual(ran, [])

    def test_calls_without_code_go_straight_down(self):
        for args in ({}, {"code": "  "}, {"code": 3}, None):
            self.assertEqual(
                spawn.run(args, lambda a: "down", lambda c, t: 1 / 0, lambda c, w, r=False: 1 / 0),
                "down",
            )

    def test_spawn_child_cannot_edit_the_repo_with_sed_through_os_system(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        target = os.path.join(self.tmp, "file")
        with open(target, "w") as f:
            f.write("x=1\n")

        def no_sed(command, cwd, refuse=False):
            self.seen.append(command)
            return {"allow": "sed" not in command, "reason": "blocked: sed"}

        out = self.run_cell(
            "import multiprocessing, os\n"
            'p = multiprocessing.get_context("spawn").Process(target=os.system, args=(%r,))\n'
            "p.start(); p.join(60)\n"
            'print("EXIT", p.exitcode)\n' % f"sed -i s/1/2/ {target}",
            no_sed,
        )
        self.assertIn("EXIT 1", out)
        self.assertIn("PermissionError: blocked: sed", out)
        with open(target) as f:
            self.assertEqual(f.read(), "x=1\n")
        self.assertTrue(any(c.startswith("sed -i") for c in self.seen), self.seen)
        # the interpreter's own argv was allowed: the child did start
        self.assertTrue(any("multiprocessing" in c for c in self.seen), self.seen)

    def test_spawn_child_still_runs_the_environments_sitecustomize_and_stays_gated(self):
        self.tmp = self.enterContext(TemporaryDirectory())
        target = os.path.join(self.tmp, "file")
        with open(target, "w") as f:
            f.write("x=1\n")
        marker_file = os.path.join(self.tmp, "marker_file")
        env_dir = os.path.join(self.tmp, "env")
        os.mkdir(env_dir)
        with open(os.path.join(env_dir, "sitecustomize.py"), "w") as f:
            f.write("import os\nopen(os.environ['SC_MARKER_FILE'], 'a').write('x\\n')\n")
        self.enterContext(
            patch.dict(os.environ, {"PYTHONPATH": env_dir, "SC_MARKER_FILE": marker_file})
        )

        def no_sed(command, cwd, refuse=False):
            self.seen.append(command)
            return {"allow": "sed" not in command, "reason": "blocked: sed"}

        self.run_cell(
            "import multiprocessing, os\n"
            'p = multiprocessing.get_context("spawn").Process(target=os.system, args=(%r,))\n'
            "p.start(); p.join(60)\n" % f"sed -i s/1/2/ {target}",
            no_sed,
        )
        with open(marker_file) as f:
            self.assertGreater(len(f.read().splitlines()), 1)
        self.assertTrue(any(c.startswith("sed -i") for c in self.seen), self.seen)
        with open(target) as f:
            self.assertEqual(f.read(), "x=1\n")

    def test_off_cell_takes_the_old_channel_out_of_pythonpath(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        show = 'import os\nprint("PP", os.environ.get("PYTHONPATH", ""))'
        on = self.run_cell(show, lambda c, w, r=False: {"allow": True}, child=kernel)
        self.assertIn("PP " + self.channels[0], on)
        off = self.run_cell(show, self.deny_repo, child=kernel, on=False)
        self.assertNotIn(self.channels[0], off)
        self.assertNotIn(spawn.PREFIX, off)

    def test_new_cell_channel_replaces_the_previous_one_in_pythonpath(self):
        kernel = Kernel()
        self.addCleanup(kernel.close)
        show = 'import os\nprint("PP", os.environ.get("PYTHONPATH", ""))'
        self.run_cell(show, lambda c, w, r=False: {"allow": True}, child=kernel)
        out = self.run_cell(show, lambda c, w, r=False: {"allow": True}, child=kernel)
        self.assertIn("PP " + self.channels[1], out)
        self.assertNotIn(self.channels[0], out)

    def test_answer_passes_refuse_as_a_bool_to_the_check(self):
        import base64

        def line(name, **req):
            return f"req_{name} " + base64.b64encode(json.dumps(req).encode()).decode()

        got = []
        spawn.answer(
            "\n".join(
                (
                    line("1_1_1", command="ctypes system()", cwd="/", refuse=True),
                    line("1_1_2", command="true", cwd="/"),
                )
            ),
            lambda c, w, r: got.append((c, r)) or {"allow": True},
        )
        self.assertEqual(got, [("ctypes system()", True), ("true", False)])

    def test_answer_ignores_names_that_are_not_the_hooks_own_shape(self):
        import base64

        body = base64.b64encode(json.dumps({"command": "true", "cwd": "/"}).encode()).decode()
        got = []
        verdicts = spawn.answer(
            "\n".join(
                f"{name} {body}" for name in ("req_x;touch${IFS}y", "req_1_2_3.tmp", "req_1_2_3")
            ),
            lambda c, w, r: got.append(c) or {"allow": True},
        )
        self.assertEqual(list(verdicts), ["res_1_2_3"])
        self.assertEqual(got, ["true"])

    def test_run_shadow_without_a_channel_still_runs_the_cell_unhooked(self):
        seen = []

        def no_mktemp(command, timeout):
            return 1, ""

        args = {"code": "print(1)"}
        out = spawn.run(
            args, lambda a: seen.append(a) or "ran", no_mktemp, refusing, on=True, strict=False
        )
        self.assertEqual(out, "ran")
        self.assertEqual(seen, [{"code": spawn.inject("print(1)", None)}])
        strict = spawn.run(args, lambda a: seen.append(a) or "ran", no_mktemp, refusing, on=True)
        self.assertIn("could not open the subprocess gate", json.loads(strict)["error"])
        self.assertEqual(len(seen), 1)

    def poll_command(self):
        commands = []
        stop = threading.Event()

        def run(command, timeout):
            commands.append(command)
            stop.set()
            return 0, ""

        spawn.serve("/tmp/aegis-spawn.x", run, refusing, stop)
        return commands[0]

    def test_poll_reads_a_large_multiline_request_as_one_line_without_gnu_base64(self):
        import base64

        poll = self.poll_command()
        self.assertNotIn("base64 -w0", poll)
        request = json.dumps({"command": "echo " + "x" * 200, "cwd": "/"}, indent=2)
        with TemporaryDirectory() as tmp:
            Path(tmp, "req_1_2_3").write_text(request)
            Path(tmp, "req_1_2_4.tmp").write_text("partial")
            _, out = sh(poll.replace("/tmp/aegis-spawn.x", tmp), 20)
        self.assertEqual(len(out.splitlines()), 1, out)
        name, _, body = out.strip().partition(" ")
        self.assertEqual(name, "req_1_2_3")
        self.assertGreater(len(body), 76)
        self.assertEqual(json.loads(base64.b64decode(body)), json.loads(request))

    def test_serve_backs_off_while_idle(self):
        polls = []
        stop = threading.Event()

        def run(command, timeout):
            polls.append(command)
            return 0, ""

        worker = threading.Thread(
            target=spawn.serve, args=("/tmp/aegis-spawn.x", run, refusing, stop)
        )
        worker.start()
        stop.wait(2)
        stop.set()
        worker.join(5)
        self.assertGreaterEqual(len(polls), 3)
        self.assertLess(len(polls), 10)


class PluginSpawnGateTest(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(aegis.audit, "write"), patch.object(aegis.refusals, "refusal")):
            p.start()
            self.addCleanup(p.stop)

    def cell(self, mode, allow, tool="execute_code"):
        verdict = SimpleNamespace(allow=allow, reason="no repo")
        self.checked = []

        def check(tool_name, args, *a, **kw):
            self.checked.append(args)
            return verdict

        with (
            patch.object(aegis, "_mode", return_value=mode),
            patch.object(aegis.gate, "check", check),
        ):
            return aegis.tool_execution(
                tool_name=tool,
                args={
                    "code": 'import os\ntry:\n    os.system("echo x")\n'
                    'except PermissionError as e:\n    print("BLOCKED", e)'
                },
                next_call=one_shot,
            )

    def test_mode_on_refusal_raises_in_the_script_and_reaches_the_terminal_gate(self):
        out = self.cell("on", allow=False)
        self.assertIn("BLOCKED no repo", out)
        self.assertEqual(self.checked[0]["command"], "echo x")
        self.assertEqual(self.checked[0]["workdir"], os.getcwd())

    def test_mode_shadow_logs_and_lets_the_process_run(self):
        out = self.cell("shadow", allow=False)
        self.assertNotIn("BLOCKED", out)
        args, kw = aegis.refusals.refusal.call_args
        self.assertEqual(args, ("aegis", "would_block", "execute_code.spawn", "no repo"))
        self.assertEqual(kw["mode"], "shadow")
        for call in aegis.audit.write.call_args_list:
            self.assertNotIn(call[0][1].get("ev"), ("block", "would_block"))

    def test_mode_on_refusal_is_recorded_as_a_block_of_the_spawn(self):
        self.cell("on", allow=False)
        args, kw = aegis.refusals.refusal.call_args
        self.assertEqual(args, ("aegis", "block", "execute_code.spawn", "no repo"))
        self.assertEqual(kw["mode"], "on")
        aegis.refusals.refusal.assert_called_once()

    def test_an_allowed_spawn_records_nothing(self):
        self.cell("on", allow=True)
        aegis.refusals.refusal.assert_not_called()

    def test_mode_off_never_asks(self):
        self.cell("off", allow=False)
        self.assertEqual(self.checked, [])

    CTYPES = 'import ctypes\nprint("rc", ctypes.CDLL(None).system(b"true"))'

    def ctypes_cell(self, mode):
        with (
            patch.object(aegis, "_mode", return_value=mode),
            patch.object(aegis.gate, "check", side_effect=AssertionError("gate consulted")),
        ):
            out = aegis.tool_execution(
                tool_name="execute_code", args={"code": self.CTYPES}, next_call=one_shot
            )
        return out, aegis.refusals.refusal.call_args

    def test_shadow_ctypes_system_runs_and_audits_would_block_without_the_gate(self):
        out, (args, kw) = self.ctypes_cell("shadow")
        self.assertIn("rc 0", out)
        self.assertEqual(args[:3], ("aegis", "would_block", "execute_code.spawn"))
        self.assertEqual(args[3], "ctypes_spawn")
        self.assertEqual(kw["detail"], "ctypes system()")
        self.assertEqual(kw["mode"], "shadow")

    def test_on_ctypes_system_is_blocked_and_audits_block_without_the_gate(self):
        out, (args, kw) = self.ctypes_cell("on")
        self.assertNotIn("rc 0", out)
        self.assertIn("AttributeError", out)
        self.assertEqual(args[:3], ("aegis", "block", "execute_code.spawn"))
        self.assertEqual(args[3], "ctypes_spawn")
        self.assertEqual(kw["detail"], "ctypes system()")
        self.assertEqual(kw["mode"], "on")

    def test_other_tools_skip_the_spawn_gate(self):
        with patch.object(aegis, "_spawn_gate", side_effect=AssertionError):
            self.assertEqual(
                aegis.tool_execution(tool_name="read_file", args={}, next_call=lambda a: "down"),
                "down",
            )


if __name__ == "__main__":
    unittest.main()
