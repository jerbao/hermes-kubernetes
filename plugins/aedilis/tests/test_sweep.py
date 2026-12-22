"""aedilis: sweep.run() against real git repos in a temp HOME, and the plugin end to end (local terminal)."""

import base64
import contextlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

PLUGINS = Path(__file__).resolve().parents[2]
if str(PLUGINS) not in sys.path:
    sys.path.insert(0, str(PLUGINS))
plug = importlib.import_module("aedilis")
sweep = importlib.import_module("aedilis.sweep")

OLD = 5 * 86400  # older than the 3 days default of max_age_days


def repo(home, ignore="", name="proj", base="repos"):
    path = home / base / name
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / ".gitignore").write_text(ignore)
    return path


def put(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def age(path, seconds=OLD):
    """Push mtimes of the tree (files and dirs, including itself) back; call it after the tree is complete."""
    t = time.time() - seconds
    # list everything first: walking a directory after setting its atime would move the atime back to now
    found = [os.path.join(top, name) for top, dirs, files in os.walk(path) for name in dirs + files]
    for p in found + [str(path)]:
        os.utime(p, (t, t))


def request(home, **kw):
    return {"root": str(home), "roots": [str(home / "repos")], "apply": True, "force": True, **kw}


def paths(items):
    return {os.path.realpath(i["path"]) for i in items}


def real(p):
    return os.path.realpath(p)


def bench(home):
    """A scratch dir with an old tree, an old file, a fresh tree, an old symlink and an old trash-named tree."""
    b = home / "bench"
    put(b / "old_tree" / "sub" / "a.o", "x" * 100)
    put(b / "old_file.txt")
    put(b / "fresh_tree" / "a.o")
    put(b / "old.aedilis-trash-1" / "a.o")
    (b / "link").symlink_to(home)
    for n in ("old_tree", "old_file.txt", "old.aedilis-trash-1"):
        age(b / n)
    os.utime(b / "link", (time.time() - OLD,) * 2, follow_symlinks=False)
    return b


class Home(unittest.TestCase):
    """HOME in a temp dir, no user/system git config (a global excludes file would change what is ignored)."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        )
        env.start()
        self.addCleanup(env.stop)

    def fake_uv(self, log=True):
        """A uv on PATH that logs its argv; `cache dir` answers a directory that exists. Returns the argv lines."""
        bin_dir, cache, logfile = self.home / "bin", self.home / "uvcache", self.home / "uv.log"
        put(cache / "blob")
        put(
            bin_dir / "uv",
            f'#!/bin/sh\necho "$@" >> {logfile}\n[ "$1 $2" = "cache dir" ] && echo {cache}\nexit 0\n',
        )
        (bin_dir / "uv").chmod(0o755)
        path = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)
        return lambda: logfile.read_text().splitlines() if logfile.exists() else []


class SweepTest(Home):
    def test_old_ignored_target_removed_and_dry_run_keeps_it(self):
        home = self.home
        r = repo(home, "target/\n")
        t = r / "target"
        put(t / "debug" / "a.o")
        age(t)
        dry = sweep.run(request(home, apply=False))
        self.assertEqual(paths(dry["removed"]), {real(t)})
        self.assertTrue(t.exists())
        out = sweep.run(request(home))
        self.assertEqual(paths(out["removed"]), {real(t)})
        self.assertFalse(t.exists())
        self.assertFalse((r / "target.aedilis-trash").exists())

    def test_fresh_target_stays(self):
        r = repo(self.home, "target/\n")
        put(r / "target" / "debug" / "a.o")
        out = sweep.run(request(self.home))
        self.assertEqual(out["removed"], [])
        self.assertTrue((r / "target" / "debug" / "a.o").exists())

    def test_old_venv_and_node_modules_removed(self):
        r = repo(self.home, ".venv/\nnode_modules/\n")
        put(r / ".venv" / "pyvenv.cfg")
        put(r / "node_modules" / "pkg" / "i.js")
        age(r / ".venv")
        age(r / "node_modules")
        out = sweep.run(request(self.home))
        self.assertEqual(paths(out["removed"]), {real(r / ".venv"), real(r / "node_modules")})
        self.assertNotIn("environments", out)
        self.assertFalse((r / ".venv").exists() or (r / "node_modules").exists())

    def test_venv_read_recently_in_a_deep_leaf_stays_and_an_unread_one_goes(self):
        r, deep = repo(self.home, ".venv/\n"), "lib/python3/site-packages/pkg"
        keep = repo(self.home, ".venv/\n", "keep")
        for p in (r, keep):
            put(p / ".venv" / "pyvenv.cfg")
            put(p / ".venv" / deep / "mod.py")
            age(p / ".venv")
        leaf = keep / ".venv" / deep / "mod.py"
        os.utime(leaf, (time.time(), time.time() - OLD))  # read now, written long ago
        out = sweep.run(request(self.home))
        self.assertEqual(paths(out["removed"]), {real(r / ".venv")})
        self.assertTrue(leaf.exists())

    def test_build_with_a_new_mtime_only_in_a_deep_leaf_stays(self):
        r, deep = repo(self.home, "target/\n"), "debug/deps/a/b/c/d"
        put(r / "target" / deep / "new.o")
        put(r / "target" / "a.o")
        age(r / "target")
        os.utime(r / "target" / deep / "new.o", None)
        out = sweep.run(request(self.home))
        self.assertEqual(out["removed"], [])
        self.assertTrue((r / "target" / deep / "new.o").exists())

    def test_build_inside_ignored_parent_stays(self):
        r = repo(self.home, "var/\n")
        put(r / "var" / "build" / "data.bin")
        age(r / "var")
        out = sweep.run(request(self.home))
        self.assertEqual(out["removed"], [])
        self.assertTrue((r / "var" / "build" / "data.bin").exists())

    def test_target_not_ignored_or_with_tracked_file_stays(self):
        plain = repo(self.home, "", "plain")
        put(plain / "target" / "a.o")
        age(plain / "target")
        tracked = repo(self.home, "target/\n", "tracked")
        put(tracked / "target" / "keep.txt")
        put(tracked / "target" / "x.o")
        subprocess.run(["git", "-C", str(tracked), "add", "-f", "target/keep.txt"], check=True)
        age(tracked / "target")
        out = sweep.run(request(self.home))
        self.assertEqual(out["removed"], [])
        self.assertTrue(
            (plain / "target" / "a.o").exists() and (tracked / "target" / "keep.txt").exists()
        )

    def test_sources_and_tests_never_touched(self):
        r = repo(self.home, "target/\n")
        put(r / "tests" / "test_x.py")
        put(r / "src" / "main.py")
        put(r / "target" / "a.o")
        for d in ("tests", "src", "target"):
            age(r / d)
        out = sweep.run(request(self.home))
        self.assertEqual(paths(out["removed"]), {real(r / "target")})
        self.assertTrue((r / "tests" / "test_x.py").exists() and (r / "src" / "main.py").exists())

    def test_cachedir_tag_signature_checked(self):
        good, bad = self.home / "repos" / "cc_good", self.home / "repos" / "cc_bad"
        put(good / "CACHEDIR.TAG", sweep.CACHEDIR_SIGNATURE + "\n# cache\n")
        put(good / "blob")
        put(bad / "CACHEDIR.TAG", "Signature: 00000000000000000000000000000000\n")
        put(bad / "blob")
        age(good)
        age(bad)
        out = sweep.run(request(self.home))
        self.assertEqual(paths(out["removed"]), {real(good)})
        self.assertTrue((bad / "blob").exists() and not good.exists())

    def test_below_threshold_without_force_removes_nothing(self):
        r = repo(self.home, "target/\n")
        put(r / "target" / "a.o")
        age(r / "target")
        out = sweep.run(request(self.home, force=False, threshold=101))
        self.assertEqual(out["removed"], [])
        self.assertTrue((r / "target" / "a.o").exists())
        self.assertEqual(out["usage_after"], out["usage_before"])

    def test_uv_not_called_below_threshold_and_clean_has_no_force(self):
        uv_log = self.fake_uv()
        out = sweep.run(request(self.home, uv=True, threshold=101))
        self.assertEqual(uv_log(), [])
        self.assertEqual(out["removed"], [])
        sweep.run(request(self.home, uv=True, threshold=0.01))
        self.assertEqual(uv_log(), ["cache dir", "cache clean"])

    def test_dist_and_build_are_not_candidates(self):
        r = repo(self.home, "dist/\nbuild/\n")
        put(r / "dist" / "app.exe")
        put(r / "build" / "out.o")
        age(r / "dist")
        age(r / "build")
        out = sweep.run(request(self.home))
        self.assertEqual(out["removed"], [])
        self.assertTrue((r / "dist" / "app.exe").exists() and (r / "build" / "out.o").exists())

    def test_leftover_trash_cleaned_only_with_apply_and_rebuilt_target_removed(self):
        # a cut-off removal leaves NAME.aedilis-trash-<pid>; the pid suffix keeps a rebuilt target/ from colliding
        r = repo(self.home, "target/\n")
        leftover = r / "target.aedilis-trash-999"
        put(leftover / "half.o")
        put(r / "target" / "a.o")
        age(r / "target")
        sweep.run(request(self.home, apply=False))
        self.assertTrue((leftover / "half.o").exists() and (r / "target" / "a.o").exists())
        out = sweep.run(request(self.home))
        self.assertFalse(leftover.exists())
        self.assertEqual(paths(out["removed"]), {real(r / "target")})
        self.assertFalse((r / "target").exists())

    def test_main_stamps_started(self):
        before = time.time()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sweep.main(base64.b64encode(json.dumps(request(self.home)).encode()).decode())
        result = json.loads(buf.getvalue().split(sweep.MARKER, 1)[1])
        self.assertTrue(before <= result["started"] <= time.time())
        self.assertEqual(sweep.MARKER, "AEDILIS ")


class ScratchSweepTest(Home):
    def test_old_entries_removed_below_threshold_fresh_symlink_and_trash_stay(self):
        home, b = self.home, bench(self.home)
        out = sweep.run(request(home, force=False, threshold=101, scratch=[str(b)]))
        self.assertEqual(paths(out["removed"]), {real(b / "old_tree"), real(b / "old_file.txt")})
        self.assertGreater(
            {os.path.basename(r["path"]): r["bytes"] for r in out["removed"]}["old_tree"], 0
        )
        self.assertEqual(out["freed"], sum(r["bytes"] for r in out["removed"]))
        self.assertFalse((b / "old_tree").exists() or (b / "old_file.txt").exists())
        self.assertTrue(
            (b / "fresh_tree" / "a.o").exists()
            and (b / "link").is_symlink()
            and (b / "old.aedilis-trash-1").exists()
        )
        self.assertTrue(home.exists())

    def test_entry_is_as_new_as_its_newest_file(self):
        b = self.home / "bench"
        put(b / "busy" / "a.o")
        put(b / "busy" / "sub" / "new.o")
        old = time.time() - OLD
        for p in (b / "busy" / "a.o", b / "busy" / "sub", b / "busy"):
            os.utime(p, (old, old))
        out = sweep.run(request(self.home, force=False, threshold=101, scratch=[str(b)]))
        self.assertEqual(out["removed"], [])
        self.assertTrue((b / "busy" / "sub" / "new.o").exists())

    def test_dry_run_lists_but_keeps_and_missing_bench_is_ignored(self):
        b = bench(self.home)
        out = sweep.run(request(self.home, apply=False, scratch=[str(self.home / "nope"), str(b)]))
        self.assertEqual(paths(out["removed"]), {real(b / "old_tree"), real(b / "old_file.txt")})
        self.assertTrue((b / "old_tree").exists() and (b / "old_file.txt").exists())

    def test_no_scratch_in_request_touches_nothing(self):
        b = bench(self.home)
        out = sweep.run(request(self.home, force=False, threshold=101))
        self.assertEqual(out["removed"], [])
        self.assertTrue((b / "old_tree").exists())

    def test_scratch_that_is_home_or_above_is_ignored(self):
        home = self.home
        put(home / "old_dir" / "a.o")
        put(home / "old_file.txt")
        age(home / "old_dir")
        age(home / "old_file.txt")
        for bad in ("~", "/", str(home), str(home.parent), str(home.parent.parent)):
            with self.subTest(bad=bad):
                out = sweep.run(request(home, force=False, threshold=101, scratch=[bad]))
                self.assertEqual(out["removed"], [])
                self.assertTrue(
                    (home / "old_dir" / "a.o").exists() and (home / "old_file.txt").exists()
                )

    def test_entry_with_a_new_leaf_five_levels_down_stays_and_without_it_goes(self):
        b, deep = self.home / "bench", "l1/l2/l3/l4/l5"
        for name in ("busy", "idle"):
            put(b / name / deep / "new.o")
            put(b / name / "a.o")
            age(b / name)
        os.utime(b / "busy" / deep / "new.o", None)  # fresh mtime on the leaf only
        out = sweep.run(request(self.home, force=False, threshold=101, scratch=[str(b)]))
        self.assertEqual(paths(out["removed"]), {real(b / "idle")})
        self.assertTrue((b / "busy" / deep / "new.o").exists() and not (b / "idle").exists())

    def test_scratch_that_is_the_parent_of_home_leaves_an_aged_home_alone(self):
        # the home dir itself is old too, so only the ancestor check keeps it from being taken as an old entry
        put(self.home / "old_file.txt")
        age(self.home)
        out = sweep.run(
            request(self.home, force=False, threshold=101, scratch=[str(self.home.parent)])
        )
        self.assertEqual(out["removed"], [])
        self.assertTrue((self.home / "old_file.txt").exists())

    def test_exhausted_bench_budget_skips_the_bench_but_builds_still_get_theirs(self):
        # the bench walk gets half of budget_seconds; the clock jumps 60% of it while the bench is walked
        budget, clock, real_newest = 100, [0.0], sweep._newest

        def newest(path, deadline, atime=False):
            if path.startswith(str(self.home / "bench")):
                clock[0] += 0.6 * budget
            return real_newest(path, deadline, atime)

        home = self.home
        with (
            mock.patch.object(sweep.time, "monotonic", lambda: clock[0]),
            mock.patch.object(sweep, "_newest", newest),
        ):
            b = home / "bench"
            put(b / "old_tree" / "a.o")
            age(b / "old_tree")
            r = repo(home, "target/\n")
            put(r / "target" / "a.o")
            age(r / "target")
            out = sweep.run(request(home, scratch=[str(b)], budget_seconds=budget))
        self.assertEqual(out["skipped"], [{"path": real(b / "old_tree"), "why": "time"}])
        self.assertTrue((b / "old_tree").exists())
        self.assertEqual(paths(out["removed"]), {real(r / "target")})
        self.assertFalse((r / "target").exists())


class PluginBase(Home):
    """The plugin as a package, a local terminal, and Hermes' secret scope answered from a dict (self.secrets)."""

    def setUp(self):
        super().setUp()
        put(
            self.home / "bin" / "uv", "#!/bin/sh\nexit 0\n"
        )  # the sweep runs with uv=True: never reach a real uv
        (self.home / "bin" / "uv").chmod(0o755)
        path = mock.patch.dict(
            os.environ, {"PATH": f"{self.home / 'bin'}{os.pathsep}{os.environ['PATH']}"}
        )
        path.start()
        self.addCleanup(path.stop)

        self.secrets = {}
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name: self.secrets.get(name)
        agent = types.ModuleType("agent")
        agent.secret_scope = scope
        self.env_type, self.file_ops = "local", []
        ft, tt = types.ModuleType("tools.file_tools"), types.ModuleType("tools.terminal_tool")
        ft._get_file_ops = lambda task_id: self.fail("local terminal must not use the file ops")
        tt._get_env_config = lambda: {"env_type": self.env_type}
        mods = mock.patch.dict(
            sys.modules,
            {
                "agent": agent,
                "agent.secret_scope": scope,
                "tools": types.ModuleType("tools"),
                "tools.file_tools": ft,
                "tools.terminal_tool": tt,
            },
        )
        mods.start()
        self.addCleanup(mods.stop)

        for name, value in (
            ("_pending", None),
            ("_launched", 0.0),
            ("_last_look", 0.0),
            ("_last_check", 0.0),
        ):
            if value is None:
                self.addCleanup(plug._pending.clear)
                plug._pending.clear()
            else:
                self.addCleanup(setattr, plug, name, value)
                setattr(plug, name, value)

    def patch(self, name, value):
        p = mock.patch.object(plug, name, value)
        p.start()
        self.addCleanup(p.stop)


class PluginEndToEndTest(PluginBase):
    def test_run_then_describe_and_announce_once(self):
        home = self.home
        self.secrets["AEDILIS_ROOTS"] = str(home / "code-repos")
        moved = repo(home, "target/\n", base="code-repos")
        put(moved / "target" / "a.o")
        age(moved / "target")

        self.assertEqual(plug._command(""), "aedilis: no sweep recorded yet.")
        self.assertEqual(plug._command("run"), "aedilis: sweep started on the terminal.")
        last = home / ".cache" / "aedilis" / "last.json"
        deadline = time.monotonic() + 60
        while not last.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertTrue(last.exists(), "sweep never wrote last.json")
        removed = json.loads(last.read_text().split("AEDILIS ", 1)[1])["removed"]
        self.assertTrue(removed[0]["path"].endswith("proj/target"))
        self.assertFalse((moved / "target").exists())
        text = plug._command("")
        self.assertTrue(text.startswith("aedilis: disco") and "proj/target" in text)
        first = plug.pre_llm_call()
        self.assertTrue(first and "aedilis: disco" in first["context"])
        self.assertIsNone(plug.pre_llm_call())

    def test_run_with_lock_held_reports_busy_and_stays_not_pending(self):
        lock = self.home / ".cache" / "aedilis" / "lock"
        lock.parent.mkdir(parents=True)
        holder = subprocess.Popen(["flock", "-n", str(lock), "sleep", "60"])
        try:
            deadline = time.monotonic() + 10
            while subprocess.run(["flock", "-n", str(lock), "true"]).returncode == 0:
                self.assertLess(time.monotonic(), deadline, "holder never took the lock")
                time.sleep(0.05)
            self.assertEqual(
                plug._command("run"), "aedilis: a sweep is already running on the terminal."
            )
            self.assertFalse(plug._pending.is_set())
        finally:
            holder.kill()
            holder.wait()

    def test_pre_llm_call_ignores_older_result_and_throttles_reads(self):
        plug._pending.set()
        plug._launched = 10_000.0
        reads = []
        answers = [
            {
                "started": 10_000.0 - plug.CLOCK_SLACK_S - 1,
                "removed": [{"path": "old", "bytes": 1}],
            },
            {"started": 10_000.0, "removed": [{"path": "new", "bytes": 1}], "usage_before": 90},
        ]

        def last(task_id):
            reads.append(task_id)
            return answers[len(reads) - 1]

        self.patch("_last", last)
        plug._last_look = -1e9
        self.assertIsNone(plug.pre_llm_call())
        self.assertTrue(plug._pending.is_set())
        self.assertIsNone(plug.pre_llm_call())
        self.assertEqual(len(reads), 1)  # within LOOK_EVERY_S: no second read
        plug._last_look = time.monotonic() - plug.LOOK_EVERY_S - 1
        ctx = plug.pre_llm_call()
        self.assertTrue(ctx and "aedilis: disco" in ctx["context"])
        self.assertEqual(len(reads), 2)
        self.assertFalse(plug._pending.is_set())

    def test_on_session_end_does_not_block(self):
        # the df/launch runs in a thread; dies if on_session_end calls _run inline (2 s here)
        self.patch("_run", lambda command, task_id, timeout=30: (time.sleep(2), (0, ""))[1])
        plug._last_check = -1e9
        t0 = time.monotonic()
        plug.on_session_end(task_id="t")
        self.assertLess(time.monotonic() - t0, 0.5)


class PluginSshTest(PluginBase):
    """ssh backend; self.active is what get_active_env answers; self.file_ops records _get_file_ops calls."""

    def setUp(self):
        super().setUp()
        self.active = None
        self.env_type = "ssh"
        life = types.ModuleType("tools.terminal_tool_lifecycle")
        life.get_active_env = lambda task_id: self.active
        mods = mock.patch.dict(sys.modules, {"tools.terminal_tool_lifecycle": life})
        mods.start()
        self.addCleanup(mods.stop)
        waiting = "AEDILIS " + json.dumps(
            {"started": 10_000.0, "removed": [{"path": "p", "bytes": 1}]}
        )

        def file_ops(task_id):
            self.file_ops.append(task_id)
            return types.SimpleNamespace(
                _exec=lambda command, timeout: types.SimpleNamespace(exit_code=0, stdout=waiting)
            )

        sys.modules["tools.file_tools"]._get_file_ops = file_ops
        plug._pending.set()
        plug._launched = 10_000.0
        plug._last_look = -1e9

    def test_pre_llm_call_without_live_terminal_keeps_pending_and_look_window(self):
        self.assertIsNone(plug.pre_llm_call(task_id="t"))
        self.assertEqual(self.file_ops, [])
        self.assertTrue(plug._pending.is_set())
        self.assertEqual(plug._last_look, -1e9)
        self.active = object()
        ctx = plug.pre_llm_call(task_id="t")
        self.assertTrue(ctx and "aedilis: disco" in ctx["context"])
        self.assertEqual(self.file_ops, ["t"])
        self.assertFalse(plug._pending.is_set())

    def test_check_needs_live_terminal_on_ssh(self):
        plug._check("t")
        self.assertEqual(self.file_ops, [])
        self.active = object()
        plug._check("t")
        self.assertEqual(self.file_ops, ["t"])

    def test_local_backend_ignores_active_env(self):
        self.env_type = "local"
        self.patch(
            "_run",
            lambda command, task_id, timeout=30: (
                0,
                "AEDILIS "
                + json.dumps({"started": 10_000.0, "removed": [{"path": "p", "bytes": 1}]}),
            ),
        )
        ctx = plug.pre_llm_call(task_id="t")
        self.assertTrue(ctx and "aedilis: disco" in ctx["context"])
        self.assertFalse(plug._pending.is_set())
        started = []
        self.patch(
            "_run",
            lambda command, task_id, timeout=30: (started.append(task_id), (0, "AEDILIS-STARTED"))[
                1
            ],
        )
        plug._check("t")
        self.assertEqual(started, ["t"])
        self.assertTrue(plug._pending.is_set())

    def test_missing_lifecycle_module_keeps_old_behaviour(self):
        with mock.patch.dict(
            sys.modules, {"tools.terminal_tool_lifecycle": None}
        ):  # None: import raises ImportError
            ctx = plug.pre_llm_call(task_id="t")
            self.assertTrue(ctx)
            self.assertEqual(self.file_ops, ["t"])
            plug._check("t")
            self.assertEqual(self.file_ops, ["t", "t"])


class SettingsTest(PluginBase):
    def test_defaults_without_settings(self):
        req = plug._request()
        self.assertEqual(
            (req["threshold"], req["max_age_days"], req["roots"], req["scratch"]),
            (80, 3, ["~"], []),
        )

    def test_threshold_roots_and_max_age_reach_the_request(self):
        self.secrets.update(
            AEDILIS_THRESHOLD="90",
            AEDILIS_MAX_AGE_DAYS="7",
            AEDILIS_ROOTS=os.pathsep.join(["/srv/a", "/srv/b"]),
        )
        req = plug._request(force=True)
        self.assertEqual(
            (req["threshold"], req["max_age_days"], req["roots"], req["force"]),
            (90, 7, ["/srv/a", "/srv/b"], True),
        )

    def test_non_numeric_values_fall_back_to_the_defaults(self):
        self.secrets.update(AEDILIS_THRESHOLD="alto", AEDILIS_MAX_AGE_DAYS="3d")
        with self.assertLogs(plug.logger, "WARNING"):
            req = plug._request()
        self.assertEqual((req["threshold"], req["max_age_days"]), (80, 3))

    def test_blank_roots_fall_back_to_home(self):
        self.secrets["AEDILIS_ROOTS"] = "  "
        self.assertEqual(plug._request()["roots"], ["~"])

    def test_settings_reach_the_launch_command(self):
        self.secrets.update(
            AEDILIS_THRESHOLD="90", AEDILIS_MAX_AGE_DAYS="7", AEGIS_SCRATCH_DIRS="/srv/a"
        )
        cmd = plug._launch_command(False)
        self.assertIn("-ge 90 ]", cmd)
        self.assertIn("find /srv/a -mindepth 1 -maxdepth 1", cmd)
        self.assertIn("-mmin -10080", cmd)
        self.secrets["AEDILIS_THRESHOLD"] = "alto"
        self.assertIn("-ge 80 ]", plug._launch_command(False))

    def test_request_scratch_comes_from_aegis_scratch_dirs(self):
        self.assertEqual(plug._request()["scratch"], [])
        self.secrets["AEGIS_SCRATCH_DIRS"] = os.pathsep.join(["/srv/a", "", "/srv/b"])
        self.assertEqual(plug._request()["scratch"], ["/srv/a", "/srv/b"])

    def test_launch_command_has_find_only_with_scratch(self):
        plain = plug._launch_command(False)
        self.assertTrue("find " not in plain and "-mmin" not in plain and "AEDILIS-OK" in plain)
        self.secrets["AEGIS_SCRATCH_DIRS"] = "/srv/a"
        cmd = plug._launch_command(False)
        find = "find /srv/a -mindepth 1 -maxdepth 1"
        self.assertIn(find, cmd)
        self.assertIn("-mmin -4320", cmd)
        self.assertLess(
            cmd.index(find), cmd.index("AEDILIS-OK")
        )  # a stale entry short-circuits the usage check

    def test_roots_setting_decides_what_the_sweep_searches(self):
        r = repo(self.home, "target/\n", base="elsewhere")
        put(r / "target" / "a.o")
        age(r / "target")
        self.secrets["AEDILIS_ROOTS"] = str(self.home / "other")
        (self.home / "other").mkdir()
        out = sweep.run({**plug._request(force=True), "root": str(self.home), "uv": False})
        self.assertEqual(out["removed"], [])
        self.assertTrue(
            (r / "target" / "a.o").exists()
        )  # a root that does not hold the repo: not swept
        self.secrets["AEDILIS_ROOTS"] = str(self.home / "elsewhere")
        out = sweep.run({**plug._request(force=True), "root": str(self.home), "uv": False})
        self.assertEqual(paths(out["removed"]), {real(r / "target")})


class ScratchThroughPluginTest(PluginBase):
    """AEGIS_SCRATCH_DIRS -> _request/_launch_command -> the sweep started by the launch command."""

    def test_request_feeds_sweep_run(self):
        b = bench(self.home)
        self.secrets.update(AEGIS_SCRATCH_DIRS=str(b), AEDILIS_THRESHOLD="101")
        out = sweep.run({**plug._request(), "force": False, "uv": False})
        self.assertEqual(paths(out["removed"]), {real(b / "old_tree"), real(b / "old_file.txt")})
        self.assertTrue((b / "fresh_tree" / "a.o").exists())

    def test_launch_command_sweeps_a_stale_bench_below_the_threshold_and_not_a_fresh_one(self):
        home = self.home
        b = bench(home)
        self.secrets.update(AEGIS_SCRATCH_DIRS=str(b), AEDILIS_THRESHOLD="101")
        code, out = plug._run(plug._launch_command(False), "")
        self.assertIn("AEDILIS-STARTED", out)
        deadline = time.monotonic() + 20
        while (b / "old_tree").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse((b / "old_tree").exists())
        self.assertFalse((b / "old_file.txt").exists())
        self.assertTrue((b / "fresh_tree").exists())
        fresh = home / "bench2"
        put(fresh / "new.txt")
        self.secrets["AEGIS_SCRATCH_DIRS"] = str(fresh)
        self.assertIn("AEDILIS-OK", plug._run(plug._launch_command(False), "")[1])
        self.assertTrue((fresh / "new.txt").exists())

    def test_launch_command_ignores_a_bench_entry_with_an_old_top_and_a_new_deep_leaf(self):
        home, deep = self.home, "l1/l2/l3/l4"
        busy = home / "bench" / "busy"
        put(busy / deep / "new.o")
        put(busy / "a.o")
        age(busy)
        os.utime(busy / deep / "new.o", None)
        self.secrets.update(AEGIS_SCRATCH_DIRS=str(home / "bench"), AEDILIS_THRESHOLD="101")
        self.assertIn("AEDILIS-OK", plug._run(plug._launch_command(False), "")[1])
        time.sleep(0.5)
        self.assertTrue((busy / deep / "new.o").exists())
        age(busy / deep)  # now the leaf is old too: the same command starts the sweep
        age(busy)
        self.assertIn("AEDILIS-STARTED", plug._run(plug._launch_command(False), "")[1])

    def test_max_age_setting_decides_which_scratch_entries_are_old(self):
        b = self.home / "bench"
        put(b / "two_days" / "a.o")
        age(b / "two_days", 2 * 86400)
        self.secrets.update(AEGIS_SCRATCH_DIRS=str(b), AEDILIS_THRESHOLD="101")
        sweep.run({**plug._request(), "force": False, "uv": False})
        self.assertTrue((b / "two_days").exists())  # default 3 days: 2 days old stays
        self.secrets["AEDILIS_MAX_AGE_DAYS"] = "1"
        out = sweep.run({**plug._request(), "force": False, "uv": False})
        self.assertEqual(paths(out["removed"]), {real(b / "two_days")})


if __name__ == "__main__":
    unittest.main()
