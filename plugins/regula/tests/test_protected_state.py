import importlib
import logging
import sys

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)


@pytest.fixture
def fs():
    """Core file_safety with its lazy imports loaded before `hooks` fakes `tools`; modules it adds are dropped after."""
    before = set(sys.modules)
    mod = importlib.import_module("agent.file_safety")  # no skip: without core support this test must be loud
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
    monkeypatch.setitem(sys.modules, "agent.file_safety", None)  # `from agent.file_safety import x` -> ImportError
    with caplog.at_level(logging.WARNING):
        hooks.register(Ctx())
    assert "regula: state folder not protected from write_file/patch" in caplog.text
