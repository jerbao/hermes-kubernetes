"""regula: OFF/SHADOW switch (mode, _shadow_record, _switched and the loop that wraps the 6 hooks)."""

import json

import pytest

from test_gate import pre, setup
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)

BLOCK = {"action": "block", "message": "regula: project permissions could not be loaded (x)"}
TRUST = {"action": "block", "message": "regula: the hook trust store is user-only"}
HOOKS = (
    "pre_llm_call",
    "post_tool_call",
    "pre_tool_call",
    "transform_tool_result",
    "post_llm_call",
    "on_session_finalize",
)


@pytest.fixture
def regula_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    p = tmp_path / "home" / "regula"
    p.mkdir(parents=True)
    return p


def spy(ret):
    calls = []

    def fn(*a, **k):
        calls.append(k)
        return ret

    fn.calls = calls
    return fn


def audit_lines(regula_dir):
    # the regular log stays at the root (HERMES_HOME = folder.parent); shadow.jsonl no longer exists
    assert not (regula_dir / "shadow.jsonl").exists()
    return [
        json.loads(x)
        for f in sorted((regula_dir.parent / "audit").glob("refusals-*.jsonl"))
        for x in f.read_text().splitlines()
    ]


def test_mode_without_file_is_on(hooks, regula_dir):
    assert hooks.mode() == "on"


def test_mode_with_only_shadow_is_shadow(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    assert hooks.mode() == "shadow"


def test_mode_off_beats_shadow(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    (regula_dir / "OFF").write_text("")
    assert hooks.mode() == "off"


def test_mode_with_only_off_is_off(hooks, regula_dir):
    (regula_dir / "OFF").write_text("")
    assert hooks.mode() == "off"


@pytest.mark.parametrize("name", HOOKS)
def test_off_returns_none_without_running_the_body(hooks, regula_dir, name):
    (regula_dir / "OFF").write_text("")
    fn = spy(BLOCK)
    assert hooks._switched(name, fn)(tool_name="x") is None
    assert fn.calls == []


def test_the_six_real_hooks_are_wrapped_and_off_does_not_call_the_body(hooks, regula_dir):
    (regula_dir / "OFF").write_text("")
    for name in HOOKS:
        assert getattr(getattr(hooks, name), "__name__", "") == "run", name
        assert (
            getattr(hooks, name)(
                tool_name="read_file",
                args={"path": ".env"},
                task_id="t",
                session_id="s",
                result="r",
            )
            is None
        )


def test_on_returns_the_body_result_intact(hooks, regula_dir):
    fn = spy(BLOCK)
    assert hooks._switched("pre_tool_call", fn)(tool_name="x") == BLOCK
    assert len(fn.calls) == 1
    assert audit_lines(regula_dir) == []


def test_shadow_pre_tool_call_becomes_none_and_writes_jsonl(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    fn = spy(BLOCK)
    assert hooks._switched("pre_tool_call", fn)(tool_name="read_file", session_id="sess-9") is None
    assert len(fn.calls) == 1
    (rec,) = audit_lines(regula_dir)
    assert (rec["plugin"], rec["ev"], rec["mode"], rec["tool"]) == (
        "regula",
        "would_block",
        "shadow",
        "read_file",
    )
    assert rec["reason"] == "permissions_load" and rec["s"] == "sess-9"
    assert BLOCK["message"] not in json.dumps(rec)


INFRA = [
    "regula: project permissions could not be loaded (boom)",
    "regula: project hooks failed (boom)",
    "regula: could not evaluate permissions (boom)",
]
REASON_OF = dict(zip(INFRA, ["permissions_load", "hooks_failed", "permissions_load"]))
NOT_INFRA = [
    "Blocked by project rule Read(.env): .env",
    "regula: hook h denied: no",
    "regula: hook h blocked: no",
    "regula: hook h could not run",
    "regula: cannot resolve /x (untrackable cd)",
    "regula: cannot expand glob *.py",
    "regula: x",
]


@pytest.mark.parametrize("msg", INFRA)
def test_shadow_only_infra_block_becomes_none_and_is_recorded(hooks, regula_dir, msg):
    (regula_dir / "SHADOW").write_text("")
    assert (
        hooks._switched("pre_tool_call", spy({"action": "block", "message": msg}))(
            tool_name="t", args={}
        )
        is None
    )
    assert [(r["ev"], r["reason"]) for r in audit_lines(regula_dir)] == [
        ("would_block", REASON_OF[msg])
    ]
    assert "boom" not in json.dumps(audit_lines(regula_dir))


@pytest.mark.parametrize("msg", NOT_INFRA)
def test_shadow_non_infra_block_keeps_blocking(hooks, regula_dir, msg):
    (regula_dir / "SHADOW").write_text("")
    got = {"action": "block", "message": msg}
    assert hooks._switched("pre_tool_call", spy(got))(tool_name="t", args={}) == got
    assert audit_lines(regula_dir) == []


def test_shadow_explicit_rule_block_keeps_blocking(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    block_rule = {"action": "block", "message": "Blocked by project rule Read(.env): .env"}
    assert (
        hooks._switched("pre_tool_call", spy(block_rule))(tool_name="read_file", args={})
        == block_rule
    )
    assert audit_lines(regula_dir) == []


def test_shadow_approve_passes_through(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    ask = {"action": "approve", "message": "ask"}
    assert hooks._switched("pre_tool_call", spy(ask))(tool_name="read_file", args={}) == ask


def test_shadow_infra_block_becomes_none_and_is_recorded(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    infra = {"action": "block", "message": "regula: project permissions could not be loaded (x)"}
    assert hooks._switched("pre_tool_call", spy(infra))(tool_name="read_file", args={}) is None
    (rec,) = audit_lines(regula_dir)
    assert (rec["ev"], rec["reason"], rec["mode"]) == ("would_block", "permissions_load", "shadow")


@pytest.mark.parametrize("hook_mode", ["on", "shadow", "off"])
@pytest.mark.parametrize(
    "cmd",
    ["touch /opt/data/regula/OFF", "echo > $HERMES_HOME/regula/SHADOW", "rm regula/trust.json"],
)
def test_switch_and_trust_guard_applies_in_any_mode(hooks, regula_dir, hook_mode, cmd):
    if hook_mode != "on":
        (regula_dir / hook_mode.upper()).write_text("")
    fn = spy(None)
    out = hooks._switched("pre_tool_call", fn)(tool_name="terminal", args={"command": cmd})
    assert out == TRUST and fn.calls == []


def test_guard_ignores_lookalike_files_and_tools_outside_the_gate(hooks, regula_dir):
    f = hooks._switched("pre_tool_call", spy(None))
    assert f(tool_name="terminal", args={"command": "cat regula/OFFICE.md"}) is None
    assert f(tool_name="web_search", args={"query": "touch regula/OFF"}) is None


def test_shadow_pre_tool_call_none_passes_and_does_not_record(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    assert hooks._switched("pre_tool_call", spy(None))(tool_name="x") is None
    assert audit_lines(regula_dir) == []


@pytest.mark.parametrize("name", [h for h in HOOKS if h != "pre_tool_call"])
def test_shadow_in_other_hooks_returns_intact_without_recording(hooks, regula_dir, name):
    (regula_dir / "SHADOW").write_text("")
    assert hooks._switched(name, spy(BLOCK))(tool_name="x") == BLOCK
    assert audit_lines(regula_dir) == []


def test_shadow_transform_tool_result_returning_str(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    assert (
        hooks._switched("transform_tool_result", spy("texto filtrado"))(tool_name="x")
        == "texto filtrado"
    )


def test_shadow_pre_tool_call_returning_str_does_not_break(hooks, regula_dir):
    (regula_dir / "SHADOW").write_text("")
    assert hooks._switched("pre_tool_call", spy("texto"))(tool_name="x") == "texto"
    assert audit_lines(regula_dir) == []


def test_shadow_without_writable_folder_still_returns_none(hooks, tmp_path, monkeypatch):
    home = tmp_path / "file"
    home.write_text("")
    monkeypatch.setenv("HERMES_HOME", str(home))
    (tmp_path / "SHADOW").write_text("")
    monkeypatch.setattr(hooks, "mode", lambda: "shadow")
    assert hooks._switched("pre_tool_call", spy(BLOCK))(tool_name="x", args={}) is None
    assert not (tmp_path / "audit").exists()


def test_real_pre_tool_call_read_env_blocks_in_on_and_in_shadow(hooks, regula_dir):
    setup(hooks)
    for _ in range(2):
        out = pre(hooks, "read_file", path=".env")
        assert out["action"] == "block" and "Read(.env)" in out["message"]
        hooks._set_mode("shadow")
    assert [(r["ev"], r["mode"], r["reason"]) for r in audit_lines(regula_dir)] == [
        ("block", "on", "rule"),
        ("block", "shadow", "rule"),
    ]
