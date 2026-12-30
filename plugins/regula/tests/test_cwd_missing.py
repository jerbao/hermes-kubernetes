"""regula: a deleted session folder must not block the tools (nor the mkdir that recreates it)."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

import project
from test_gate import CFG, pre
from test_hooks import drop_fake_hermes, hooks, make_repo  # noqa: F401  (fixture)
from test_live import ShOps, backend, spy_file_ops


class Ops126(ShOps):
    """Mimics remote Hermes: without cwd= it runs `cd <env.cwd> || exit 126`."""

    def __init__(self, gone):
        self.gone, self.kw = gone, []
        self.env = types.SimpleNamespace(cwd=str(gone))

    def _exec(self, command, timeout=None, cwd=None):
        self.kw.append(cwd)
        if cwd is None and not self.gone.is_dir():
            return types.SimpleNamespace(exit_code=126, stdout="working directory does not exist")
        return super()._exec(command, timeout, cwd)


class Marker(ShOps):
    """Hermes' pwd marker moves env.cwd to where the read ended."""

    def __init__(self, boom=False):
        self.env, self.boom = types.SimpleNamespace(cwd="/session"), boom

    def _exec(self, command, timeout=None, cwd=None):
        self.env.cwd = "/"
        if self.boom:
            raise RuntimeError("boom")
        return super()._exec(command, timeout, cwd)


@mock.patch.dict(sys.modules)  # later tests fake Hermes: the real modules must not stay loaded
def test_a_delegated_child_reads_its_own_folder(tmp_path):
    """Real Hermes: the child shares its parent's session key, not its folder."""
    pytest.importorskip("hermes_agent.compat").install()
    drop_fake_hermes()
    from agent.delegation_context import delegated_child_context
    from approval.context import reset_current_session_key, set_current_session_key
    from tools import terminal_tool

    plugin = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "regula_child", plugin / "__init__.py", submodule_search_locations=[str(plugin)]
    )
    regula = importlib.util.module_from_spec(spec)
    sys.modules["regula_child"] = regula
    spec.loader.exec_module(regula)
    key, task = f"parent-{tmp_path}", f"sa-{tmp_path}"
    parent, child = str(tmp_path / "parent"), str(tmp_path / "child")
    os.mkdir(parent)
    os.mkdir(child)
    token = set_current_session_key(key)
    try:
        terminal_tool.record_session_cwd(key, parent)
        terminal_tool.record_session_cwd(task, child)
        with delegated_child_context("child-session"):
            assert regula._cwd(task) == child
        assert regula._cwd(task) == parent
    finally:
        reset_current_session_key(token)
        terminal_tool.clear_session_cwd(key)
        terminal_tool.clear_session_cwd(task)


def deleted(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, {".claude/settings.json": json.dumps(CFG)})
    shutil.rmtree(root)
    backend(monkeypatch, "ssh", object())
    ops = Ops126(root)
    spy_file_ops(hooks, monkeypatch, ops)
    hooks.state.cwd = str(root)
    return root, ops


@pytest.mark.parametrize(
    "tool, args", [("terminal", {"command": "ls"}), ("read_file", {"path": "x"})]
)
def test_deleted_session_folder_does_not_block_the_tool(tmp_path, hooks, monkeypatch, tool, args):
    _, ops = deleted(tmp_path, hooks, monkeypatch)
    assert pre(hooks, tool, **args) is None
    assert ops.kw and None not in ops.kw  # every plugin read carried cwd


def test_mkdir_of_deleted_folder_passes_then_gate_applies_again(tmp_path, hooks, monkeypatch):
    root, _ = deleted(tmp_path, hooks, monkeypatch)
    assert pre(hooks, "terminal", command=f"mkdir -p {root}") is None
    subprocess.run(["mkdir", "-p", str(root)], check=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text(json.dumps(CFG))
    hooks._CACHE.clear()
    hooks._FAILED.clear()
    out = pre(hooks, "read_file", path=".env")
    assert out["action"] == "block" and "Read(.env)" in out["message"]


def test_runner_with_cwd_passes_root_cwd_to_exec(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    seen = []

    class Rec(ShOps):
        def _exec(self, command, timeout=None, cwd=None):
            seen.append(cwd)
            return super()._exec(command, timeout, cwd)

    spy_file_ops(hooks, monkeypatch, Rec())
    assert hooks._runner("t", "/repo")("echo ok", 5) == (0, "ok\n")
    assert seen == ["/"]


def test_runner_without_cwd_does_not_pass_cwd_to_exec(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    seen = []

    class Strict(ShOps):
        def _exec(
            self, command, timeout=None
        ):  # no cwd= in the signature: passing cwd raises TypeError
            seen.append(command)
            return super()._exec(command, timeout)

    spy_file_ops(hooks, monkeypatch, Strict())
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")
    assert seen == ["echo ok"]


def test_runner_with_cwd_restores_session_env_cwd(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    ops = Marker()
    spy_file_ops(hooks, monkeypatch, ops)
    assert hooks._runner("t", "/repo")("echo ok", 5) == (0, "ok\n")
    assert ops.env.cwd == "/session"


def test_runner_with_cwd_restores_env_cwd_when_exec_raises(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    ops = Marker(boom=True)
    spy_file_ops(hooks, monkeypatch, ops)
    with pytest.raises(RuntimeError):
        hooks._runner("t", "/repo")("echo ok", 5)
    assert ops.env.cwd == "/session"


def test_runner_without_cwd_lets_env_cwd_change(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    ops = Marker()
    spy_file_ops(hooks, monkeypatch, ops)
    hooks._runner("t", None)("echo ok", 5)
    assert ops.env.cwd == "/"


def test_load_in_missing_folder_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    def run(command, timeout):
        done = subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True, timeout=timeout
        )
        return done.returncode, done.stdout

    assert project.load(run, str(tmp_path / "deleted")) is None
