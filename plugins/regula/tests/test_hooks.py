"""regula: hooks in __init__.py (pre_llm_call / post_tool_call) with a local sh Runner, no real Hermes."""

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import project  # noqa: E402  (so that `from .project import refs` and this share nothing global)


def drop_fake_hermes():
    """Call inside ``mock.patch.dict(sys.modules)``, before using the real Hermes: an earlier test's
    fake can stay under a module's new name, which the finder aliases."""
    for name, module in list(sys.modules.items()):
        if name.split(".")[0] in ("tools", "terminal_backends"):
            if not getattr(module, "__file__", None):
                del sys.modules[name]


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    state = types.SimpleNamespace(cwd=None)

    def fake(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)
        return mod

    ops = types.SimpleNamespace(env=types.SimpleNamespace(cwd=None))
    fake("tools")
    fake("tools.environments")
    # the simulated folders need not be on this disk: the shell is taken to be able to enter them all
    fake(
        "tools.environments.local",
        _resolve_safe_cwd=lambda cwd: cwd,
        # no launch folder either: a relative one stays as the test wrote it
        _resolve_local_initial_cwd=lambda cwd: "",
    )
    fake("tools.file_tools", _get_file_ops=lambda task_id: ops)
    fake(
        "tools.terminal_tool",
        tool_session_cwd=lambda task_id: state.cwd,
        _get_env_config=lambda: {"env_type": "local"},
        session_cwd_key=lambda task_id: task_id,
        # a test that swaps _get_env_config changes the backend of the plan too, as in Hermes
        _plan_execution=lambda *a, **kw: types.SimpleNamespace(
            cwd="/",  # Hermes always has a default folder
            env_type=sys.modules["tools.terminal_tool"]._get_env_config()["env_type"],
            host_cwd=None,
        ),
        _resolve_command_cwd=lambda default_cwd, **kw: state.cwd or default_cwd,
    )
    spec = importlib.util.spec_from_file_location(
        "regula_pkg", PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)]
    )
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "regula_pkg", mod)
    spec.loader.exec_module(mod)
    # same reason: a folder that is not on this disk would read as deleted (test_session_folder covers that)
    mod.adrift, mod._adrift = mod._adrift, lambda *a: False
    mod.state = state
    return mod


def make_repo(tmp_path, files):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def call(hooks, session="s1"):
    return hooks.pre_llm_call(session_id=session, task_id="t")


def test_pre_llm_call_returns_context_the_first_time_and_none_when_nothing_changed(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "RULES-A"})
    hooks.state.cwd = str(root)
    first = call(hooks)
    assert set(first) == {"context"} and isinstance(first["context"], str)
    assert "RULES-A" in first["context"] and 'path="AGENTS.md"' in first["context"]
    assert call(hooks) is None


def test_different_sessions_each_receive_the_context(tmp_path, hooks):
    hooks.state.cwd = str(make_repo(tmp_path, {"AGENTS.md": "A"}))
    assert call(hooks, "one") is not None and call(hooks, "two") is not None
    assert call(hooks, "one") is None


def test_returns_again_after_editing_a_file(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "OLD-TEXT"})
    hooks.state.cwd = str(root)
    assert call(hooks) is not None
    (root / "AGENTS.md").write_text("NEW-TEXT-LONGER")
    again = call(hooks)
    assert again and "NEW-TEXT-LONGER" in again["context"] and "OLD-TEXT" not in again["context"]
    assert call(hooks) is None


def test_returns_again_after_deleting_a_file(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "AGENTS-BODY", "CLAUDE.local.md": "LOCAL-BODY"})
    hooks.state.cwd = str(root)
    assert "LOCAL-BODY" in call(hooks)["context"]
    (root / "CLAUDE.local.md").unlink()
    again = call(hooks)
    assert again and "LOCAL-BODY" not in again["context"] and "AGENTS-BODY" in again["context"]


def test_post_tool_call_with_cwd_relative_path_makes_paths_rule_appear(tmp_path, hooks):
    root = make_repo(
        tmp_path,
        {
            "AGENTS.md": "A",
            ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE",
            "src/a/x.py": "",
        },
    )
    hooks.state.cwd = str(root / "src")
    first = call(hooks)
    assert "TS-RULE" not in first["context"]
    hooks.post_tool_call(
        tool_name="read_file", args={"path": "a/x.py"}, task_id="t", session_id="s1", status="ok"
    )
    again = call(hooks)
    assert again and "TS-RULE" in again["context"]


def test_post_tool_call_ignores_tool_without_path_and_path_outside_the_root(tmp_path, hooks):
    root = make_repo(
        tmp_path, {"AGENTS.md": "A", ".claude/rules/all.md": "---\npaths: ['**']\n---\nALL-RULE"}
    )
    hooks.state.cwd = str(root)
    call(hooks)
    hooks.post_tool_call(
        tool_name="read_file",
        args={"path": "../outside.txt"},
        task_id="t",
        session_id="s1",
        status="ok",
    )
    hooks.post_tool_call(
        tool_name="read_file",
        args={"path": "/etc/passwd"},
        task_id="t",
        session_id="s1",
        status="ok",
    )
    hooks.post_tool_call(
        tool_name="terminal", args={"path": "a.txt"}, task_id="t", session_id="s1", status="ok"
    )
    hooks.post_tool_call(tool_name="read_file", args={}, task_id="t", session_id="s1")
    hooks.post_tool_call(tool_name="read_file", args=None, task_id="t", session_id="s1")
    assert call(hooks) is None
    hooks.post_tool_call(
        tool_name="write_file", args={"path": "new.txt"}, task_id="t", session_id="s1", status="ok"
    )
    assert "ALL-RULE" in call(hooks)["context"]


def test_cwd_outside_repo_returns_none_without_exception(tmp_path, hooks):
    plain = tmp_path / "plain"
    plain.mkdir()
    hooks.state.cwd = str(plain)
    assert call(hooks) is None
    hooks.post_tool_call(tool_name="read_file", args={"path": "x"}, task_id="t", session_id="s1")


def test_internal_error_does_not_raise(hooks, monkeypatch):
    monkeypatch.setitem(sys.modules, "tools.terminal_tool", None)
    assert call(hooks) is None
    hooks.post_tool_call(tool_name="read_file", args={"path": "x"}, task_id="t", session_id="s1")


def test_post_tool_call_with_error_status_does_not_mark_the_path(tmp_path, hooks):
    root = make_repo(
        tmp_path, {"AGENTS.md": "A", ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE"}
    )
    hooks.state.cwd = str(root)
    call(hooks)
    for status in ("error", None):
        kw = {} if status is None else {"status": status}
        hooks.post_tool_call(
            tool_name="read_file", args={"path": "src/a.py"}, task_id="t", session_id="s1", **kw
        )
    assert call(hooks) is None
    hooks.post_tool_call(
        tool_name="read_file", args={"path": "src/a.py"}, task_id="t", session_id="s1", status="ok"
    )
    assert "TS-RULE" in call(hooks)["context"]
