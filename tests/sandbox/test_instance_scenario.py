"""Verify sandbox scenario parsing/checking and instance key, teardown and profile handling."""

import contextlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from hermes_kubernetes.sandbox import instance, scenario


class ScenarioParseTest(unittest.TestCase):
    def test_valid(self):
        text = """
steps:
  - terminal: {command: ls}
    expect: {contains: a, exit_code: 0}
  - read_file: {path: /x}
  - shell_host: echo hi
"""
        self.assertEqual(
            scenario.parse(text),
            [
                ("terminal", {"command": "ls"}, {"contains": "a", "exit_code": 0}),
                ("read_file", {"path": "/x"}, {}),
                ("shell_host", "echo hi", {}),
            ],
        )

    def test_invalid(self):
        cases = {
            "no steps": "outro: 1",
            "empty text": "",
            "empty list": "steps: []",
            "no kind": "steps: [{expect: {}}]",
            "two kinds": "steps: [{terminal: {a: 1}, shell_host: x}]",
            "not dict": "steps: [abc]",
            "unknown key": "steps: [{shell_host: x, foo: 1}]",
            "unknown expectation": "steps: [{shell_host: x, expect: {foo: 1}}]",
            "terminal not dict": "steps: [{terminal: ls}]",
            "read_file not dict": "steps: [{read_file: /x}]",
            "shell_host not str": "steps: [{shell_host: {a: 1}}]",
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                scenario.parse(text)

    def test_top_level_list_is_value_error(self):
        with self.assertRaises(ValueError):
            scenario.parse("- a\n- b")


class ScenarioCheckTest(unittest.TestCase):
    def test_empty_expectation(self):
        self.assertEqual(scenario.check("anything", {}), [])

    def test_contains(self):
        self.assertEqual(scenario.check("hello", {"contains": "ell"}), [])
        self.assertEqual(scenario.check("hello", {"contains": "xyz"}), ["missing 'xyz'"])

    def test_not_contains(self):
        self.assertEqual(scenario.check("hello", {"not_contains": "xyz"}), [])
        self.assertEqual(scenario.check("hello", {"not_contains": "ell"}), ["contains 'ell'"])

    def test_exit_code(self):
        ok = json.dumps({"exit_code": 0})
        self.assertEqual(scenario.check(ok, {"exit_code": 0}), [])
        self.assertEqual(
            scenario.check(json.dumps({"exit_code": 2}), {"exit_code": 0}),
            ["exit_code 2 != 0"],
        )
        self.assertEqual(scenario.check("not json", {"exit_code": 0}), ["exit_code None != 0"])
        self.assertEqual(scenario.check("[1]", {"exit_code": 0}), ["exit_code None != 0"])

    def test_multiple_failures(self):
        self.assertEqual(len(scenario.check("a", {"contains": "b", "not_contains": "a"})), 2)


class ScenarioSubstituteTest(unittest.TestCase):
    def test_string_and_dict(self):
        self.assertEqual(scenario.substitute("{work}/a", "/w"), "/w/a")
        self.assertEqual(
            scenario.substitute({"command": "ls {work}", "path": "{work}/{work}"}, "/w"),
            {"command": "ls /w", "path": "/w//w"},
        )


class ScenarioContractTest(unittest.TestCase):
    def test_substitute_walks_lists_and_keeps_scalars(self):
        self.assertEqual(
            scenario.substitute({"a": ["{work}/x", {"b": "{work}"}], "n": 3, "f": True}, "/w"),
            {"a": ["/w/x", {"b": "/w"}], "n": 3, "f": True},
        )

    def test_non_string_contains_is_refused(self):
        for key in ("contains", "not_contains"):
            with self.subTest(key), self.assertRaisesRegex(ValueError, f"{key} must be a string"):
                scenario.parse(f"steps: [{{shell_host: x, expect: {{{key}: 1}}}}]")

    def test_shell_host_output_keeps_accents(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = tmp / "s.yaml"
        path.write_text("steps: [{shell_host: echo ação, expect: {contains: ação}}]")
        out = io.StringIO()
        with patch.object(scenario, "subprocess") as fake, contextlib.redirect_stdout(out):
            fake.run = subprocess.run  # only the docker session is faked
            self.assertEqual(scenario.run(tmp, "abcdef12", path), 0)
        self.assertIn("ação", out.getvalue())


class KeyLineTest(unittest.TestCase):
    def test_format_and_strip(self):
        self.assertEqual(
            instance.key_line("\n  ssh-ed25519 AAAA c \n", "172.17.0.0/16", "ab12"),
            'from="172.17.0.0/16" ssh-ed25519 AAAA c hermes-sandbox:ab12\n',
        )


class DropKeyTest(unittest.TestCase):
    OTHER = 'from="x" ssh-rsa BBBB hermes-sandbox:zz\n'
    BARE = "ssh-ed25519 CCCC user@host\n"

    def test_removes_only_own_line_byte_exact(self):
        mine = instance.key_line("ssh-ed25519 AAAA", "10.0.0.0/8", "ab")
        text = self.BARE + mine + self.OTHER
        self.assertEqual(instance.drop_key(text, "ab"), self.BARE + self.OTHER)

    def test_prefix_id_not_confused(self):
        short = instance.key_line("k1", "s", "ab")
        long = instance.key_line("k2", "s", "abc")
        self.assertEqual(instance.drop_key(short + long, "ab"), long)
        self.assertEqual(instance.drop_key(short + long, "abc"), short)

    def test_absent_unchanged(self):
        text = self.BARE + self.OTHER
        self.assertEqual(instance.drop_key(text, "ab"), text)
        self.assertEqual(instance.drop_key("", "ab"), "")

    def test_no_trailing_newline_preserved(self):
        text = self.BARE + 'from="x" k hermes-sandbox:ab'
        self.assertEqual(instance.drop_key(text, "ab"), self.BARE)


class DownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        self.home = self.tmp / "home"
        (self.home / ".ssh").mkdir(parents=True)
        self.workspace = self.root / ".local/sandbox/sandbox-ab"
        (self.workspace / "home").mkdir(parents=True)
        (self.workspace / "image").write_text("img@sha256:x")
        self.keys = self.home / ".ssh/authorized_keys"
        self.other = 'from="x" ssh-rsa BBBB hermes-sandbox:zz\n'
        self.keys.write_text(self.other + instance.key_line("k", "s", "ab"))

    def run_down(self):
        with (
            patch.object(instance, "docker") as docker,
            patch.object(Path, "home", return_value=self.home),
        ):
            instance.down(self.root, "ab")
        return docker

    def test_idempotent(self):
        docker = self.run_down()
        self.assertFalse(self.workspace.exists())
        self.assertEqual(self.keys.read_text(), self.other)
        self.assertEqual(docker.call_args_list[0].args[:2], ("rm", "-f"))
        self.assertIn("hermes-sandbox-ab", docker.call_args_list[0].args)
        mtime = self.keys.stat().st_mtime_ns
        self.run_down()
        self.assertEqual(self.keys.read_text(), self.other)
        self.assertEqual(self.keys.stat().st_mtime_ns, mtime)

    def test_missing_authorized_keys(self):
        self.keys.unlink()
        self.run_down()
        self.assertFalse(self.keys.exists())
        self.assertFalse(self.workspace.exists())


class DownWithoutSshTest(unittest.TestCase):
    """~/.ssh absent: `down` must not touch keys_locked(), which os.open()s that directory."""

    SANDBOX = "abcdef12"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.workspace = self.root / ".local/sandbox" / f"sandbox-{self.SANDBOX}"
        (self.workspace / "home").mkdir(parents=True)
        (self.workspace / "image").write_text("img@sha256:x")

    def run_down(self):
        with (
            patch.object(instance, "docker") as docker,
            patch.object(Path, "home", return_value=self.home),
        ):
            code = instance.dispatch(self.root, "down", sandbox=self.SANDBOX)
        return code, docker

    def test_missing_ssh_directory_is_noop(self):
        code, docker = self.run_down()
        self.assertEqual(code, 0)
        self.assertFalse((self.home / ".ssh").exists())
        self.assertFalse(self.workspace.exists())
        self.assertEqual(docker.call_args_list[0].args[:2], ("rm", "-f"))

    def test_noop_does_not_depend_on_flock(self):
        with patch.object(instance.fcntl, "flock") as flock:
            code, _ = self.run_down()
        self.assertEqual(code, 0)
        self.assertFalse((self.home / ".ssh").exists())
        flock.assert_not_called()


class UpSubnetBeforeLockTest(unittest.TestCase):
    def up(self, existing=None):
        """Run up() with docker and the host faked; return (events, sandbox, authorized_keys)."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        if existing is not None:
            (home / ".ssh/authorized_keys").write_text(existing)
        events = []
        keys_locked = instance.keys_locked

        def subnet():
            events.append("subnet")
            return "172.17.0.0/16"

        def locked():
            events.append("keys lock")
            return keys_locked()

        with (
            patch.object(instance, "docker"),
            patch.object(instance, "sandboxes", return_value={}),
            patch.object(instance, "image_reference", return_value="img@sha256:x"),
            patch.object(instance, "materialize"),
            patch.object(instance, "write_config"),
            patch.object(instance, "make_key", return_value="ssh-ed25519 AAAA c\n"),
            patch.object(instance, "subprocess"),
            patch.object(instance, "bridge_subnet", side_effect=subnet),
            patch.object(instance, "keys_locked", side_effect=locked),
            patch.object(Path, "home", return_value=home),
        ):
            sandbox = instance.up(tmp / "root", "default", [], None)
        return events, sandbox, (home / ".ssh/authorized_keys").read_text()

    def test_bridge_subnet_before_keys_lock(self):
        events, sandbox, keys = self.up()
        self.assertEqual(events, ["subnet", "keys lock"])
        self.assertEqual(keys, instance.key_line("ssh-ed25519 AAAA c", "172.17.0.0/16", sandbox))

    def test_key_without_final_newline_stays_on_its_own_line(self):
        user = "ssh-rsa BBBB user"
        _, sandbox, keys = self.up(existing=user)
        entry = instance.key_line("ssh-ed25519 AAAA c", "172.17.0.0/16", sandbox)
        self.assertEqual(keys, f"{user}\n{entry}")
        self.assertEqual(instance.drop_key(keys, sandbox), f"{user}\n")


class ImageReferenceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.root, True)
        ref = "ghcr.io/owner/sub/hermes@sha256:" + "a" * 64
        (self.root / "platform.lock.json").write_text(json.dumps({"images": {"hermes": ref}}))
        self.ref = ref

    def test_unchanged(self):
        self.assertEqual(instance.image_reference(self.root), self.ref)

    def test_registry_replaces_prefix_only(self):
        self.assertEqual(
            instance.image_reference(self.root, "localhost:5000/"),
            "localhost:5000/hermes@sha256:" + "a" * 64,
        )
        self.assertEqual(
            instance.image_reference(self.root, "reg.io/team"),
            "reg.io/team/hermes@sha256:" + "a" * 64,
        )


class MaterializeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        src = self.root / "customizations/p"
        (src / "plugins/foo").mkdir(parents=True)
        (src / "plugins/foo/old.py").write_text("old")
        (src / "skills").mkdir()
        (src / ".env").write_text("SECRET=1")
        (src / ".env.local").write_text("SECRET=2")
        (src / "config.json").write_text("{}")
        (src / "persona").mkdir()
        (src / "persona/SOUL.md").write_text("soul")
        self.plugin = self.tmp / "newfoo"
        self.plugin.mkdir()
        (self.plugin / "new.py").write_text("new")
        (self.plugin / "__pycache__").mkdir()
        (self.plugin / "__pycache__/x.pyc").write_text("c")
        self.home = self.tmp / "home"

    def test_copies_without_env(self):
        instance.materialize(self.root, "p", self.home, [])
        names = {p.name for p in self.home.rglob("*")}
        self.assertNotIn(".env", names)
        self.assertNotIn(".env.local", names)
        self.assertEqual((self.home / "config.yaml").read_text(), "{}")
        self.assertEqual((self.home / "SOUL.md").read_text(), "soul")

    def test_plugin_replaces(self):
        instance.materialize(self.root, "p", self.home, [f"foo={self.plugin}"])
        self.assertFalse((self.home / "plugins/foo/old.py").exists())
        self.assertEqual((self.home / "plugins/foo/new.py").read_text(), "new")
        self.assertFalse((self.home / "plugins/foo/__pycache__").exists())

    def test_invalid(self):
        for name, profile, plugins in (
            ("no equals", "p", [str(self.plugin)]),
            ("missing dir", "p", [f"foo={self.tmp / 'nope'}"]),
            ("unknown profile", "nope", []),
            ("traversal profile", "../p", []),
        ):
            with self.subTest(name):
                home = self.tmp / ("h-" + name.replace(" ", "-"))
                with self.assertRaises(ValueError):
                    instance.materialize(self.root, profile, home, plugins)


class MaterializeRefusalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.tmp / "root"
        self.source = self.root / "customizations/p"
        self.source.mkdir(parents=True)
        (self.source / "config.json").write_text("{}")
        self.plugin = self.tmp / "plugin"
        self.plugin.mkdir()
        (self.plugin / "new.py").write_text("new")
        # an empty cwd: an empty directory in the spec would otherwise copy the cwd
        (self.tmp / "cwd").mkdir()
        self.enterContext(contextlib.chdir(self.tmp / "cwd"))

    def test_dot_names_and_empty_directory_are_refused(self):
        specs = (f".={self.plugin}", f"..={self.plugin}", "foo", "foo=")
        for number, spec in enumerate(specs):
            with self.subTest(spec):
                home = self.tmp / f"home{number}"
                with self.assertRaisesRegex(ValueError, "NAME=DIRECTORY"):
                    instance.materialize(self.root, "p", home, [spec])
                self.assertEqual((home / "config.yaml").read_text(), "{}")

    def test_plugin_env_files_are_not_copied(self):
        for name in (".env", ".env.local"):
            (self.plugin / name).write_text("SECRET=1")
        home = self.tmp / "home"
        instance.materialize(self.root, "p", home, [f"foo={self.plugin}"])
        self.assertEqual([p.name for p in (home / "plugins/foo").iterdir()], ["new.py"])

    def test_only_the_plugin_map_of_the_recipe_is_written(self):
        recipe = {"schema": 1, "plugins": {"foo": {"source": "git"}}}
        (self.source / "installations.json").write_text(json.dumps(recipe))
        home = self.tmp / "home"
        instance.materialize(self.root, "p", home, [])
        written = json.loads((home / "plugins/.install-metadata.json").read_text())
        self.assertEqual(written, recipe["plugins"])

    def test_recipe_without_plugins_writes_an_empty_plugin_map(self):
        (self.source / "installations.json").write_text(json.dumps({"schema": 1}))
        home = self.tmp / "home"
        instance.materialize(self.root, "p", home, [])
        written = json.loads((home / "plugins/.install-metadata.json").read_text())
        self.assertEqual(written, {})


class BridgeSubnetTest(unittest.TestCase):
    def test_two_subnets_are_joined_by_comma(self):
        with patch.object(instance, "docker") as docker:
            docker.return_value.stdout = "172.17.0.0/16 fd00::/64 \n"
            self.assertEqual(instance.bridge_subnet(), "172.17.0.0/16,fd00::/64")
        self.assertIn("{{range .IPAM.Config}}{{.Subnet}} {{end}}", docker.call_args.args)


class DownWithoutIdTest(unittest.TestCase):
    def test_cleans_a_workspace_whose_container_is_gone(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        workspace = tmp / "root/.local/sandbox/sandbox-abcdef12"
        workspace.mkdir(parents=True)
        (tmp / ".ssh").mkdir()
        keys = tmp / ".ssh/authorized_keys"
        keys.write_text(instance.key_line("k", "s", "abcdef12"))
        with (
            patch.object(instance, "docker"),
            patch.object(instance, "sandboxes", return_value={}),
            patch.object(Path, "home", return_value=tmp),
        ):
            self.assertEqual(instance.dispatch(tmp / "root", "down"), 0)
        self.assertFalse(workspace.exists())
        self.assertEqual(keys.read_text(), "")


class WriteConfigPluginsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def run_write(self, initial, plugins):
        if initial is not None:
            (self.tmp / "config.yaml").write_text(json.dumps(initial))
        instance.write_config(self.tmp, self.tmp / "work", plugins)
        return json.loads((self.tmp / "config.yaml").read_text())

    def test_disabled_moves_to_enabled(self):
        config = self.run_write(
            {"plugins": {"disabled": ["a", "b", "c"], "enabled": ["x"]}}, ["a=/d", "c=/e"]
        )
        self.assertEqual(config["plugins"]["disabled"], ["b"])
        self.assertEqual(config["plugins"]["enabled"], ["x", "a", "c"])

    def test_already_enabled_not_duplicated(self):
        config = self.run_write({"plugins": {"enabled": ["a", "x"]}}, ["a=/d"])
        self.assertEqual(config["plugins"]["enabled"], ["a", "x"])
        self.assertEqual(config["plugins"]["disabled"], [])

    def test_no_plugins_section(self):
        config = self.run_write({}, ["a=/d"])
        self.assertEqual(config["plugins"], {"disabled": [], "enabled": ["a"]})
        self.assertEqual(config["terminal"]["backend"], "ssh")
        self.assertEqual(config["terminal"]["cwd"], str(self.tmp / "work"))

    def test_no_config_file_and_no_plugins_keeps_others(self):
        config = self.run_write(None, [])
        self.assertEqual(config["plugins"], {"disabled": [], "enabled": []})
        self.assertEqual(config["terminal"]["ssh_key"], "/sandbox/key/id")
        config = self.run_write({"plugins": {"disabled": ["b"], "enabled": ["x"]}}, [])
        self.assertEqual(config["plugins"], {"disabled": ["b"], "enabled": ["x"]})

    def test_null_values_do_not_raise(self):
        cases = {
            "plugins null": {"plugins": None},
            "enabled null": {"plugins": {"enabled": None, "disabled": ["a", "b"]}},
            "disabled null": {"plugins": {"enabled": ["x"], "disabled": None}},
        }
        for name, initial in cases.items():
            with self.subTest(name):
                section = self.run_write(initial, ["a=/d"])["plugins"]
                self.assertIn("a", section["enabled"])
                self.assertNotIn("a", section["disabled"])

    def test_terminal_null_is_replaced(self):
        config = self.run_write({"terminal": None}, [])
        self.assertEqual(config["terminal"]["backend"], "ssh")

    def test_same_name_twice_written_once(self):
        config = self.run_write({}, ["a=X", "a=Y"])
        self.assertEqual(config["plugins"]["enabled"], ["a"])


def _append_then_drop(sandbox, barrier):
    barrier.wait()
    with instance.keys_locked() as path, path.open("a") as keys:
        keys.write(instance.key_line("k", "s", sandbox))
    with instance.keys_locked() as path:
        text = path.read_text()
        time.sleep(0.01)  # widens the read/write window the lock must close
        path.write_text(instance.drop_key(text, sandbox))


class KeysLockedConcurrencyTest(unittest.TestCase):
    N = 8

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        (tmp / ".ssh").mkdir()
        self.keys = tmp / ".ssh/authorized_keys"
        self.user = "ssh-rsa AAAA user1\nssh-rsa BBBB user2\n"
        self.keys.write_text(self.user)
        env = patch.dict(os.environ, {"HOME": str(tmp)})
        env.start()
        self.addCleanup(env.stop)

    def run_workers(self):
        ctx = multiprocessing.get_context("fork")
        barrier = ctx.Barrier(self.N)
        procs = [
            ctx.Process(target=_append_then_drop, args=(f"{i:08x}", barrier)) for i in range(self.N)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        self.assertEqual([p.exitcode for p in procs], [0] * self.N)

    def test_locked_up_and_down_keep_user_lines(self):
        self.run_workers()
        self.assertEqual(self.keys.read_text(), self.user)

    def test_without_flock_lines_are_lost_or_left(self):
        with patch.object(instance.fcntl, "flock"):
            self.run_workers()
        self.assertNotEqual(self.keys.read_text(), self.user)


class DownAtomicKeysTest(unittest.TestCase):
    USERS = 20000
    IDS = [f"{i:08x}" for i in range(20)]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        (self.tmp / ".ssh").mkdir()
        self.keys = self.tmp / ".ssh/authorized_keys"
        self.user = "".join(f"ssh-rsa KEY{i} user{i}\n" for i in range(self.USERS))
        self.keys.write_text(
            self.user + "".join(f"ssh-rsa S {instance.MARKER}{i}\n" for i in self.IDS)
        )
        self.keys.chmod(0o600)
        env = patch.dict(os.environ, {"HOME": str(self.tmp)})
        env.start()
        self.addCleanup(env.stop)

    def down_all(self):
        with patch.object(instance, "docker"):
            for i in self.IDS:
                instance.down(self.tmp, i)

    def test_reader_never_sees_partial_file(self):
        bad, stop = [], threading.Event()

        def reader():
            while not stop.is_set():
                text = self.keys.read_text()
                if not text.startswith(self.user):
                    bad.append(len(text))

        t = threading.Thread(target=reader)
        t.start()
        try:
            self.down_all()
        finally:
            stop.set()
            t.join()
        self.assertEqual(bad, [])
        self.assertEqual(self.keys.read_text(), self.user)

    def test_keeps_mode(self):
        self.down_all()
        self.assertEqual(self.keys.stat().st_mode & 0o777, 0o600)

    def test_leaves_no_tmp(self):
        self.down_all()
        self.assertEqual([p.name for p in self.keys.parent.iterdir()], ["authorized_keys"])


class DownSymlinkedKeysTest(unittest.TestCase):
    def test_keeps_the_link_and_edits_the_target_with_its_mode(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / ".ssh").mkdir()
        target = tmp / "dotfiles-keys"
        target.write_text(f"ssh-rsa KEY user\nssh-rsa S {instance.MARKER}ab\n")
        target.chmod(0o640)
        link = tmp / ".ssh/authorized_keys"
        link.symlink_to(target)
        self.enterContext(patch.dict(os.environ, {"HOME": str(tmp)}))
        with patch.object(instance, "docker"):
            instance.down(tmp, "ab")
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), target.resolve())
        self.assertEqual(target.read_text(), "ssh-rsa KEY user\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        self.assertEqual(sorted(p.name for p in tmp.iterdir()), [".ssh", "dotfiles-keys"])


class CheckedTest(unittest.TestCase):
    def test_accepts_eight_lower_hex(self):
        for value in ("0123abcd", "ffffffff", "00000000"):
            with self.subTest(value):
                self.assertEqual(instance.checked(value), value)

    def test_rejects(self):
        for value in ("../x", "ABCDEF12", "abcdef1", "abcdef123", "", "abcdefg1", "abcdef12\n"):
            with self.subTest(value), self.assertRaises(ValueError):
                instance.checked(value)

    def test_down_rejects_before_docker_or_files(self):
        with (
            patch.object(instance, "docker") as docker,
            patch.object(instance, "down") as down,
            patch.object(instance.shutil, "rmtree") as rmtree,
        ):
            with self.assertRaises(ValueError):
                instance.dispatch(Path("/nonexistent"), "down", sandbox="../x")
        docker.assert_not_called()
        down.assert_not_called()
        rmtree.assert_not_called()

    def test_resolve_rejects_traversal(self):
        with patch.object(instance, "docker") as docker:
            docker.return_value.stdout = ""
            with self.assertRaises(ValueError):
                instance.resolve(Path("/nonexistent"), "../x")


if __name__ == "__main__":
    unittest.main()
