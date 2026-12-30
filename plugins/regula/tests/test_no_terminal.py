"""regula: pre_tool_call with no active terminal creates no terminal and runs no command; remote runner without file sync."""

import contextlib
import json
from pathlib import Path
import importlib.util
import sys
import threading
import types

import pytest

import project
from test_gate import Fake, pre, setup
from test_hooks import hooks  # noqa: F401  (fixture)
from test_live import ShOps, backend, spy_file_ops

CASES = [("terminal", {"command": "ls"}), ("read_file", {"path": "a.txt"})]


@pytest.mark.parametrize("tool,args", CASES)
def test_no_terminal_and_no_session_cwd_calls_neither_file_ops_nor_runner(
    hooks, monkeypatch, tool, args
):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    hooks.state.cwd = None
    hooks._runner = Fake((0, ""))
    assert pre(hooks, tool, **args) is None
    assert seen == [] and hooks._runner.calls == []


@pytest.mark.parametrize("tool,args", CASES)
def test_no_terminal_empty_cache_with_session_cwd_does_no_cold_load(hooks, monkeypatch, tool, args):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    hooks.state.cwd = "/repo"
    hooks._CACHE.clear()
    hooks._runner = Fake((0, ""))
    loads = []
    monkeypatch.setattr(hooks.project, "load", lambda *a, **k: loads.append(a))
    assert pre(hooks, tool, **args) is None
    assert seen == [] and loads == [] and hooks._runner.calls == []


def with_rules(hooks, *deny):
    cfg = {"permissions": {"deny": list(deny)}}
    hooks._CACHE["/repo"] = (
        "",
        project.Project("/repo", ".claude", {".claude/settings.json": json.dumps(cfg)}, False),
    )
    hooks.state.cwd = "/repo"
    hooks._runner = Fake((0, ""))


def test_no_terminal_home_rule_with_no_home_in_cache_blocks_without_file_ops_or_runner(
    hooks, monkeypatch
):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    out = pre(hooks, "read_file", path="~/x")
    assert out["action"] == "block" and "no terminal yet" in out["message"]
    assert seen == [] and hooks._runner.calls == []


def test_no_terminal_deny_with_home_rule_still_blocks_a_regular_file(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    with_rules(hooks, "Read(.env)", "Read(~/.ssh/**)")
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert seen == [] and hooks._runner.calls == []


def test_no_terminal_cd_home_blocks_with_hint_and_pwd_right_after_passes(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    with_rules(hooks, "Read(.env)")
    out = pre(hooks, "terminal", command="cd ~/x")
    assert out["action"] == "block" and "no terminal yet" in out["message"]
    assert pre(hooks, "terminal", command="pwd") is None
    assert seen == [] and hooks._runner.calls == []


def test_with_terminal_unresolvable_tilde_block_has_no_hint(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    with_rules(hooks, "Read(.env)")
    hooks._runner = Fake((0, "/repo\n/home/u\n"))
    out = pre(hooks, "read_file", path="~user/x")
    assert out["action"] == "block" and "cannot resolve" in out["message"]
    assert "no terminal yet" not in out["message"]


def test_no_terminal_glob_under_deny_blocks_without_runner(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    with_rules(hooks, "Read(.env)")
    assert pre(hooks, "terminal", command="cat .e*")["action"] == "block"
    assert seen == [] and hooks._runner.calls == []


def test_no_terminal_home_already_resolved_in_cache_applies_home_rule_without_runner(
    hooks, monkeypatch
):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    with_rules(hooks, "Read(~/.ssh/**)")
    hooks._RESOLVED[("t", "~")] = "/home/u"
    assert pre(hooks, "read_file", path="~/.ssh/id")["action"] == "block"
    assert pre(hooks, "read_file", path="~/ok") is None
    assert seen == [] and hooks._runner.calls == []


def test_remote_runner_runs_exec_inside_without_file_sync(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    flag = {"on": False, "during": None}

    @contextlib.contextmanager
    def without_file_sync():
        flag["on"] = True
        try:
            yield
        finally:
            flag["on"] = False

    class Ops(ShOps):
        def _exec(self, command, timeout=None, cwd=None):
            flag["during"] = flag["on"]
            return super()._exec(command, timeout, cwd)

    spy_file_ops(hooks, monkeypatch, Ops())
    for name in ("tools.environments", "tools.environments.file_sync"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["tools.environments.file_sync"].without_file_sync = without_file_sync
    # an earlier test may have loaded the real Hermes, whose new path would win over this fake
    monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", None)
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")
    assert flag["during"] is True and flag["on"] is False


def test_remote_runner_without_without_file_sync_still_runs(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    spy_file_ops(hooks, monkeypatch, ShOps())
    monkeypatch.setitem(sys.modules, "tools.environments.file_sync", None)  # None => ImportError
    monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", None)
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")


# --- local fallback of _without_file_sync (no core ships without_file_sync) ---


class Manager:
    def __init__(self):
        self.calls = []

    def sync(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def no_core(monkeypatch, terminal_backends="missing"):
    """terminal_backends: 'missing' | 'no_function'; tools.environments.file_sync always without the function."""
    monkeypatch.setitem(sys.modules, "tools.environments.file_sync", None)
    if terminal_backends == "missing":
        monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", None)
    else:
        monkeypatch.setitem(sys.modules, "terminal_backends", types.ModuleType("terminal_backends"))
        monkeypatch.setitem(
            sys.modules,
            "terminal_backends.file_sync",
            types.ModuleType("terminal_backends.file_sync"),
        )


def ops_with(manager):
    return types.SimpleNamespace(env=types.SimpleNamespace(cwd=None, _sync_manager=manager))


@pytest.fixture
def target(hooks):
    return hooks._without_file_sync


@pytest.mark.parametrize("core", ["missing", "no_function"])
def test_local_fallback_sync_becomes_noop_on_the_owner_thread_and_is_restored(
    target, monkeypatch, core
):
    no_core(monkeypatch, core)
    manager = Manager()
    before = manager.sync
    with target(ops_with(manager)):
        manager.sync("a")
        assert manager.calls == []
    manager.sync("b")
    assert manager.calls == [(("b",), {})]
    assert manager.sync == before


def test_local_fallback_other_thread_triggers_the_real_sync(target, monkeypatch):
    no_core(monkeypatch)
    manager = Manager()
    with target(ops_with(manager)):
        t = threading.Thread(target=manager.sync, args=("x",), kwargs={"k": 1})
        t.start()
        t.join(5)
        assert manager.calls == [(("x",), {"k": 1})]


def test_local_fallback_restores_the_sync_even_with_an_exception(target, monkeypatch):
    no_core(monkeypatch)
    manager = Manager()
    with pytest.raises(RuntimeError):
        with target(ops_with(manager)):
            raise RuntimeError("boom")
    manager.sync()
    assert len(manager.calls) == 1


@pytest.mark.parametrize(
    "ops", [None, types.SimpleNamespace(), types.SimpleNamespace(env=types.SimpleNamespace())]
)
def test_local_fallback_without_ops_or_sync_manager_does_not_raise(target, monkeypatch, ops):
    no_core(monkeypatch)
    with target(ops):
        pass


def test_local_fallback_runner_without_sync_manager_still_runs(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    no_core(monkeypatch)
    spy_file_ops(hooks, monkeypatch, ShOps())
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")


def test_local_fallback_runner_suppresses_sync_during_exec(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    no_core(monkeypatch)
    manager = Manager()

    class Ops(ShOps):
        env = types.SimpleNamespace(cwd=None, _sync_manager=manager)

        def _exec(self, command, timeout=None, cwd=None):
            self.env._sync_manager.sync()
            return super()._exec(command, timeout, cwd)

    spy_file_ops(hooks, monkeypatch, Ops())
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")
    assert manager.calls == []


# --- core order ---


def stub_tools(monkeypatch, used):
    @contextlib.contextmanager
    def without_file_sync():
        used.append("tools")
        yield

    for name in ("tools.environments", "tools.environments.file_sync"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["tools.environments.file_sync"].without_file_sync = without_file_sync


def test_terminal_backends_missing_uses_the_tools_environments_stub(hooks, monkeypatch):
    used = []
    monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", None)
    stub_tools(monkeypatch, used)
    manager = Manager()
    with hooks._without_file_sync(ops_with(manager)):
        manager.sync()
    assert used == ["tools"] and len(manager.calls) == 1  # the local fallback did not kick in


def test_terminal_backends_without_without_file_sync_falls_back_to_tools_environments(
    hooks, monkeypatch
):
    used = []
    no_core(monkeypatch, "no_function")
    stub_tools(monkeypatch, used)
    manager = Manager()
    with hooks._without_file_sync(ops_with(manager)):
        manager.sync()
    assert used == ["tools"] and len(manager.calls) == 1


def test_terminal_backends_with_without_file_sync_has_priority(hooks, monkeypatch):
    used = []
    stub_tools(monkeypatch, [])

    @contextlib.contextmanager
    def new():
        used.append("novo")
        yield

    monkeypatch.setitem(sys.modules, "terminal_backends", types.ModuleType("terminal_backends"))
    mod = types.ModuleType("terminal_backends.file_sync")
    mod.without_file_sync = new
    monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", mod)
    with hooks._without_file_sync(ops_with(Manager())):
        pass
    assert used == ["novo"]
