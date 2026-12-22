"""concilium: an error of one of its own tools leaves one line in the shared refusal log.

The status comes from Hermes' real ``_emit_post_tool_call_hook``; only the lifecycle gate is a double.
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

from tools import calls as hermes_calls  # noqa: E402


class Ctx:
    def __init__(self, config=None):
        self.config = dict(config or {})
        self.tools: dict = {}
        self.hooks: dict = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, name=None, handler=None, **kwargs):
        self.tools[name] = handler

    def register_hook(self, name, fn):
        self.hooks.setdefault(name, []).append(fn)

    def register_command(self, name, fn=None, **kwargs):
        pass

    def register_skill(self, name, path, description=None):
        pass

    def register_system_prompt_section(self, name, text, **kwargs):
        pass


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    spec = importlib.util.spec_from_file_location(
        "concilium_audit_under_test", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ctx(plugin):
    ctx = Ctx({"members": ["lima"]})
    plugin.register(ctx)
    return ctx


def refusals(plugin):
    return list(plugin.audit.read(datetime.date.min, datetime.date.max))


def emit(ctx, monkeypatch, tool, result, *, status=None, other=None, call="c1", session="s1"):
    """Hermes' real emitter, with the lifecycle gate pointed at the plugin's registered hooks."""
    import hermes_cli.lifecycle as lifecycle

    hooks = list(ctx.hooks["post_tool_call"])
    if other is not None:
        hooks.append(other)
    # the emitter itself returns nothing; what the lifecycle handed back is what the other hooks returned
    returned = []
    monkeypatch.setattr(lifecycle, "has_hook", lambda name: name == "post_tool_call")

    def invoke(name, **kw):
        returned.extend(r for r in (fn(**kw) for fn in hooks) if r is not None)

    monkeypatch.setattr(lifecycle, "invoke_hook", invoke)
    hermes_calls._emit_post_tool_call_hook(
        function_name=tool,
        function_args={},
        result=result,
        session_id=session,
        tool_call_id=call,
        status=status,
    )
    return returned


def test_an_unknown_agent_wait_through_the_real_handler_and_emitter_gives_one_line(
    ctx, plugin, monkeypatch
):
    result = ctx.tools["agent_wait"]({"ids": ["ghost"]}, session_id="plain")
    assert "error" in json.loads(result)
    emit(ctx, monkeypatch, "agent_wait", result)
    (line,) = refusals(plugin)
    assert (line["plugin"], line["ev"], line["tool"], line["reason"], line["mode"]) == (
        "concilium",
        "error",
        "agent_wait",
        "tool_error",
        "on",
    )
    assert (line["s"], line["call"], line["detail"]) == ("s1", "c1", "")


def test_the_error_text_never_reaches_the_line(ctx, plugin, monkeypatch):
    result = json.dumps({"error": "git apply failed: diff --git a/segredo.py b/segredo.py TOKEN"})
    emit(ctx, monkeypatch, "agent_integrate", result)
    (line,) = refusals(plugin)
    raw = json.dumps(line)
    assert "TOKEN" not in raw and "git apply" not in raw and "segredo" not in raw


def test_a_successful_agent_list_writes_nothing(ctx, plugin, monkeypatch):
    result = ctx.tools["agent_list"]({}, session_id="plain")
    assert "error" not in json.loads(result)
    emit(ctx, monkeypatch, "agent_list", result)
    assert refusals(plugin) == []


def test_an_error_of_another_tool_writes_nothing(ctx, plugin, monkeypatch):
    emit(ctx, monkeypatch, "terminal", json.dumps({"error": "exit code 1"}))
    assert refusals(plugin) == []


def test_a_tool_that_only_looks_like_ours_writes_nothing(ctx, plugin, monkeypatch):
    for tool in ("agent", "agent_foo", "Agent_wait", "mcp__concilium__agent_wait"):
        emit(ctx, monkeypatch, tool, json.dumps({"error": "x"}))
    assert refusals(plugin) == []


@pytest.mark.parametrize(
    "tool",
    [
        "agent_spawn",
        "agent_send",
        "agent_wait",
        "agent_list",
        "agent_close",
        "agent_integrate",
        "agent_inbox",
        "agent_request",
    ],
)
def test_every_registered_tool_is_covered(ctx, plugin, monkeypatch, tool):
    assert tool in ctx.tools
    emit(ctx, monkeypatch, tool, json.dumps({"error": "x"}))
    assert [r["tool"] for r in refusals(plugin)] == [tool]


def test_a_blocked_call_is_not_recorded_again(ctx, plugin, monkeypatch):
    emit(ctx, monkeypatch, "agent_send", json.dumps({"error": "x"}), status="blocked")
    assert refusals(plugin) == []


def test_an_ok_status_is_not_recorded(ctx, plugin, monkeypatch):
    emit(ctx, monkeypatch, "agent_send", json.dumps({"error": "x"}), status="ok")
    assert refusals(plugin) == []


def test_the_hook_returns_none_and_leaves_the_other_hooks_results_alone(ctx, plugin, monkeypatch):
    seen = []

    def other(**kw):
        seen.append(kw)
        return "other-result"

    results = emit(ctx, monkeypatch, "agent_wait", json.dumps({"error": "x"}), other=other)
    assert results == ["other-result"]
    assert seen[0]["tool_name"] == "agent_wait" and seen[0]["status"] == "error"
    assert ctx.hooks["post_tool_call"][0](tool_name="agent_wait", status="error") is None


def test_one_post_tool_call_hook_is_registered_and_the_manifest_lists_it(ctx):
    assert len(ctx.hooks["post_tool_call"]) == 1
    assert "- post_tool_call" in (ROOT / "plugin.yaml").read_text()
