import importlib
import logging
import sys

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)


@pytest.fixture
def fs():
    """Core file_safety with its lazy imports loaded before `hooks` fakes `tools`; modules it adds are dropped after."""
    before = set(sys.modules)
    mod = importlib.import_module(
        "agent.file_safety"
    )  # no skip: without core support this test must be loud
    mod.is_write_denied("/")
    yield mod
    for name in set(sys.modules) - before:
        del sys.modules[name]
    importlib.invalidate_caches()


@pytest.fixture
def state(fs, hooks, tmp_path, monkeypatch):  # noqa: F811
    home = tmp_path / "hermes"
    (home / "regula").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_WRITE_SAFE_ROOT", raising=False)
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: home)
    monkeypatch.setattr(fs, "_PLUGIN_PROTECTED_SUBPATHS", [])
    return home / "regula"


class Ctx:
    def register_hook(self, name, fn):
        pass


def test_register_protects_the_state_folder_from_file_tools(fs, hooks, state):
    assert fs.is_write_denied(str(state / "OFF")) is False
    hooks.register(Ctx())
    for p in (state / "OFF", state / "SHADOW", state / "trust.json", state / "." / "trust.json"):
        assert fs.is_write_denied(str(p)) is True, p


def test_register_without_core_support_only_warns(fs, hooks, state, monkeypatch, caplog):
    monkeypatch.setitem(
        sys.modules, "agent.file_safety", None
    )  # `from agent.file_safety import x` -> ImportError
    with caplog.at_level(logging.WARNING):
        hooks.register(Ctx())
    assert "regula: state folder not protected from write_file/patch" in caplog.text


BLOCKS = [  # (command, cwd)
    ("cp -r x ~/.hermes/", "/tmp/w"),
    ("cp -a x ~/.hermes/", "/tmp/w"),
    ("cp -r /tmp/stage/. ~/.hermes/", "/tmp/w"),
    ("rsync -a x/ /opt/data/", "/tmp/w"),
    ("mv d ~/.hermes", "/tmp/w"),
    ("tar -xf a.tar -C /opt/data", "/tmp/w"),
    ("tar -C ~/.hermes -xf x.tar", "/tmp/w"),
    ("unzip a.zip -d ~/.hermes", "/tmp/w"),
    ("unzip -o a.zip", "/opt/data"),
    ("unzip -q a.zip", "/opt/data"),
    ("unzip a.zip -x f", "/opt/data"),
]
PASSES = [
    "cp f ~/.hermes/",
    "install f ~/.hermes/",
    "mkdir -p /opt/data",
    "ls -R ~/.hermes",
    "touch plugins/regula/hooks.py",
    "tar -cf a.tar -C /opt/data x",
    "cp -r x /tmp/y",
    "tar -xf a.tar -C /nonexistent/elsewhere",
]
UNZIP_READ = ["-l", "-t", "-v", "-Z", "-p", "-qq -l", "-lv"]


def _hit(hooks, cmd, cwd="/tmp/w"):
    import os

    return hooks._command_hit(cmd, cwd, {os.path.expanduser("~/.hermes"), "/opt/data"})


CLONE_BLOCKS = [
    ("git clone u /opt/data", "/tmp/w"),
    ("git clone -b x --depth 1 u /opt/data", "/tmp/w"),
    ("git clone git@h:x/data.git", "/opt"),
    ("git clone https://h/x/data", "/opt"),
    ("bsdtar -xf a -C /opt/data", "/tmp/w"),
    ("gtar -xf a -C /opt/data", "/tmp/w"),
]
CLONE_PASSES = [
    ("git clone u /tmp/y", "/tmp/w"),
    ("git status", "/opt/data"),
    ("bsdtar -tf a -C /opt/data", "/tmp/w"),
    ("git clone https://h/x/opt.git", "/opt"),
    ("unzip -dq a.zip", "/tmp/w"),
]


def test_git_clone_and_bsdtar_into_a_root_are_blocked(hooks):
    for cmd, cwd in CLONE_BLOCKS:
        assert _hit(hooks, cmd, cwd), (cmd, cwd)


def test_git_clone_elsewhere_and_bsdtar_listing_pass(hooks):
    for cmd, cwd in CLONE_PASSES:
        assert _hit(hooks, cmd, cwd) is None, (cmd, cwd)


def test_tree_writes_into_a_root_are_blocked(hooks):
    for cmd, cwd in BLOCKS:
        assert _hit(hooks, cmd, cwd), cmd


def test_plain_writes_and_trees_elsewhere_pass(hooks):
    for cmd in PASSES:
        assert _hit(hooks, cmd) is None, cmd


def test_unzip_read_modes_pass_even_in_a_root(hooks):
    import os

    for cwd in ("/opt/data", os.path.expanduser("~")):
        for flags in UNZIP_READ:
            assert _hit(hooks, f"unzip {flags} a.zip", cwd) is None, (cwd, flags)


EDGE_BLOCKS = [
    "rm -rf ~/.hermes",
    "rm -r /opt/data",
    "tar xf a.tar -C /opt/data",
    "tar xvf a.tar -C /opt/data",
    "unzip a.zip -d/opt/data",
    "unzip -d/opt/data a.zip",
    "unzip -qd/opt/data a.zip",
]
EDGE_PASSES = [
    "tar cf a.tar -C /opt/data x",
    "tar tf a.tar -C /opt/data",
    "rm -rf /tmp/y",
    "unzip a.zip -d/tmp/y",
]


def test_ancestor_rule_edge_cases_block(hooks):
    for cmd in EDGE_BLOCKS:
        assert _hit(hooks, cmd), cmd


def test_ancestor_rule_edge_cases_pass(hooks):
    for cmd in EDGE_PASSES:
        assert _hit(hooks, cmd) is None, cmd
