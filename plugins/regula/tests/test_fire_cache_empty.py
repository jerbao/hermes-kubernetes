"""regula: _fire with no project loaded (empty _CACHE) does not touch the terminal; with a project it goes on as before."""

import pytest

from test_gate import Fake, found, setup
from test_hooks import hooks  # noqa: F401  (fixture)


class Spy:
    def __init__(self, hooks, monkeypatch):
        self.cwd, self.run = [], []
        sys_fo = __import__("sys").modules["tools.file_tools"]

        def get_file_ops(task_id):
            self.cwd.append(task_id)
            raise AssertionError("_get_file_ops called with an empty _CACHE")

        sys_fo._get_file_ops = get_file_ops
        hooks.state.cwd = None  # no session record: nothing answers the folder without the terminal
        monkeypatch.setattr(hooks, "_cwd", self._cwd(hooks))
        monkeypatch.setattr(
            hooks.hooks, "run", lambda *a, **k: self.run.append(a) or {"action": "x"}
        )

    def _cwd(self, hooks):
        def cwd(task_id):
            self.cwd.append(task_id)
            raise AssertionError("_cwd called with an empty _CACHE")

        return cwd


CALLS = {
    "on_session_finalize": lambda h: h.on_session_finalize(session_id="s", task_id="t"),
    "post_llm_call": lambda h: h.post_llm_call(session_id="s", task_id="t"),
    "post_tool_call": lambda h: h.post_tool_call(
        tool_name="terminal", args={"command": "ls"}, task_id="t", status="ok", session_id="s"
    ),
}


@pytest.mark.parametrize("name", CALLS)
def test_empty_cache_resolves_no_cwd_and_runs_no_hook(hooks, monkeypatch, name):
    hooks._CACHE.clear()
    spy = Spy(hooks, monkeypatch)
    CALLS[name](hooks)
    assert spy.cwd == [] and spy.run == []


def test_fire_empty_cache_returns_none(hooks, monkeypatch):
    hooks._CACHE.clear()
    spy = Spy(hooks, monkeypatch)
    assert hooks._fire("SessionEnd", "t", "s") is None
    assert spy.cwd == [] and spy.run == []


@pytest.mark.parametrize(
    "name,event",
    [
        ("on_session_finalize", "SessionEnd"),
        ("post_llm_call", "Stop"),
        ("post_tool_call", "PostToolUse"),
    ],
)
def test_cache_with_project_resolves_cwd_and_calls_hooks_run(hooks, monkeypatch, name, event):
    setup(hooks, Fake((0, "")))
    seen = []
    monkeypatch.setattr(
        hooks.hooks,
        "run",
        lambda ev, payload, proj, runner, deadline: seen.append((ev, payload)) or None,
    )
    CALLS[name](hooks)
    assert [e for e, _ in seen] == [event]
    assert seen[0][1]["cwd"] == "/repo" and seen[0][1]["session_id"] == "s"


def test_pretooluse_gated_with_empty_cache_neither_blocks_nor_raises(hooks, monkeypatch):
    hooks._CACHE.clear()
    spy = Spy(hooks, monkeypatch)
    for tool in sorted(hooks._GATED):
        assert hooks._hooks(tool, {"path": "x"}, "t", "s") is None, tool
    assert spy.cwd == [] and spy.run == []


def _touch(hooks, tool):
    return hooks.post_tool_call(
        tool_name=tool, args={"path": "a.txt"}, task_id="t", status="ok", session_id="s"
    )


@pytest.mark.parametrize("tool", ["read_file", "write_file", "patch"])
def test_touched_empty_cache_resolves_no_cwd_and_no_file_ops(hooks, monkeypatch, tool):
    hooks._CACHE.clear()
    hooks._TOUCHED.clear()
    spy = Spy(hooks, monkeypatch)
    _touch(hooks, tool)
    assert spy.cwd == [] and hooks._TOUCHED == {}


@pytest.mark.parametrize("tool", ["read_file", "write_file", "patch"])
def test_touched_populated_cache_records_path(hooks, monkeypatch, tool):
    setup(hooks, Fake((0, "")))
    hooks._TOUCHED.clear()
    monkeypatch.setattr(hooks.hooks, "run", lambda *a, **k: None)
    _touch(hooks, tool)
    assert hooks._TOUCHED == {("s", "/repo"): {"a.txt"}}
