"""regula: every refusal leaves one line in the shared log (_reason table, _audited around pre/post_tool_call)."""

import json

import pytest

import permissions
from test_gate import pre, setup
from test_hooks import hooks  # noqa: F401  (fixture)

import gate

DENY = permissions.Rules(["Read(.env)"], [], "/repo").decide("read_file", {"path": ".env"})[1]
SECRET = "ghp_SECRETTOKEN123"
INFRA_MSG = f"{gate.INFRA} (ProjectError: exit code 255: fatal: {SECRET})"

# (message, reason, detail): the producers are the real ones where regula has a plain one
TABLE = [
    ("regula: the hook trust store is user-only", "trust_store", ""),
    (gate.sign_message(), "sign", ""),
    ("regula: the terminal is not open yet; run `pwd` first, then repeat the command", "terminal_not_open", ""),
    (INFRA_MSG, "gate_infra", "ProjectError: exit code 255"),
    (f"{gate.INFRA} (ProjectError: boom {SECRET})", "gate_infra", "ProjectError"),
    (f"{gate.INFRA} (no parens)", "gate_infra", ""),
    ("regula: PR blocked: commit abc1234 lacks regula/review.", "pr", ""),
    ("regula: commit blocked: a shortcut needs a ledger line", "ledger", "commit"),
    ("regula: push blocked: x has only `shortcut: [t_…]`", "ledger", "push"),
    ("regula: add blocked: y", "ledger", "add"),
    ("regula: all blocked: z", "ledger", "all"),
    (DENY, "rule", ""),
    ("regula: glob expansion failed (boom): ls *", "rule_glob", ""),
    ("regula: could not evaluate permissions: boom", "permissions_load", ""),
    ("regula: project permissions could not be loaded (boom)", "permissions_load", ""),
    ("regula: project hooks failed (boom)", "hooks_failed", ""),
    ("regula: hook h denied: no", "hook", ""),
    ("regula: hook h blocked: no", "hook", ""),
    ("pre_tool_call plugin callback timed out or is still running", "core_timeout", ""),
    ("regula: cannot resolve '/x' after an untrackable cd: cd x", "other", ""),
    ("something else", "other", ""),
    ("", "other", ""),
]


@pytest.fixture
def pasta(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    p = tmp_path / "home" / "regula"
    p.mkdir(parents=True)
    return p


def linhas(pasta):
    return [json.loads(x) for f in sorted((pasta.parent / "audit").glob("refusals-*.jsonl"))
            for x in f.read_text().splitlines()]


def spy(ret):
    def fn(*a, **k):
        return ret

    return fn


def test_the_rule_message_used_in_the_table_is_the_real_producer_output():
    assert DENY.startswith("Blocked by project rule Read(.env)")


@pytest.mark.parametrize("message,reason,detail", TABLE)
def test_reason_table(hooks, message, reason, detail):
    assert hooks._reason(message) == (reason, detail)


def test_first_match_wins_infra_over_hook_and_ledger_over_other(hooks):
    assert hooks._reason(f"{gate.INFRA} (regula: hook x: exit code 1)")[0] == "gate_infra"
    assert hooks._reason("regula: hook commit blocked: x")[0] == "hook"


def test_block_in_on_gives_one_line_and_the_hook_returns_the_same_dict(hooks, pasta):
    got = {"action": "block", "message": INFRA_MSG}
    out = hooks._audited("pre_tool_call", hooks._switched("pre_tool_call", spy(got)))(
        tool_name="terminal", session_id="s1", tool_call_id="c1", args={})
    assert out is got
    (rec,) = linhas(pasta)
    assert (rec["plugin"], rec["ev"], rec["mode"], rec["tool"], rec["reason"]) == (
        "regula", "block", "on", "terminal", "gate_infra")
    assert (rec["detail"], rec["s"], rec["call"]) == ("ProjectError: exit code 255", "s1", "c1")


def test_no_token_and_no_message_in_any_line(hooks, pasta):
    hooks._audited("pre_tool_call", hooks._switched("pre_tool_call", spy({"action": "block", "message": INFRA_MSG})))(
        tool_name="terminal", args={})
    text = "".join(f.read_text() for f in (pasta.parent / "audit").glob("*.jsonl"))
    assert SECRET not in text and "fatal" not in text


def test_real_rule_block_end_to_end_writes_one_block_line(hooks, pasta):
    setup(hooks)
    out = hooks.pre_tool_call(tool_name="read_file", args={"path": ".env"}, task_id="t", session_id="s", tool_call_id="c9")
    assert out["action"] == "block"
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["reason"], rec["mode"], rec["call"]) == ("block", "rule", "on", "c9")


def test_rule_block_in_shadow_stays_enforced_and_is_recorded_as_block(hooks, pasta):
    setup(hooks)
    (pasta / "SHADOW").write_text("")
    out = hooks.pre_tool_call(tool_name="read_file", args={"path": ".env"}, task_id="t", tool_call_id="c")
    assert out["action"] == "block"
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["mode"], rec["reason"]) == ("block", "shadow", "rule")


def test_load_failure_in_shadow_is_would_block_and_the_hook_returns_none(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    got = {"action": "block", "message": "regula: project permissions could not be loaded (x)"}
    out = hooks._audited("pre_tool_call", hooks._switched("pre_tool_call", spy(got)))(tool_name="t", args={})
    assert out is None
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["mode"], rec["reason"]) == ("would_block", "shadow", "permissions_load")
    assert not (pasta / "shadow.jsonl").exists()


def test_off_with_trust_store_args_still_blocks_and_records_mode_off(hooks, pasta):
    (pasta / "OFF").write_text("")
    out = hooks.pre_tool_call(tool_name="terminal", args={"command": "touch regula/OFF"}, task_id="t")
    assert out == {"action": "block", "message": "regula: the hook trust store is user-only"}
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["mode"], rec["reason"]) == ("block", "off", "trust_store")


def test_trust_store_block_in_on_is_recorded_once(hooks, pasta):
    hooks.pre_tool_call(tool_name="terminal", args={"command": "rm regula/trust.json"}, task_id="t")
    assert [(r["ev"], r["reason"]) for r in linhas(pasta)] == [("block", "trust_store")]


def test_allow_and_off_without_block_write_nothing(hooks, pasta):
    hooks._audited("pre_tool_call", spy(None))(tool_name="t")
    (pasta / "OFF").write_text("")
    hooks.pre_tool_call(tool_name="read_file", args={"path": ".env"}, task_id="t")
    assert linhas(pasta) == []


def approve(hooks, call):
    hooks._audited("pre_tool_call", spy({"action": "approve", "message": "ask"}))(tool_name="terminal", tool_call_id=call)


def test_approve_then_blocked_is_denied(hooks, pasta):
    approve(hooks, "c1")
    hooks._audited("post_tool_call", spy(None))(tool_name="terminal", status="blocked", tool_call_id="c1", session_id="s")
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["reason"], rec["tool"], rec["call"], rec["s"]) == ("denied", "approval", "terminal", "c1", "s")


def test_approve_then_ok_writes_nothing_and_forgets_the_id(hooks, pasta):
    approve(hooks, "c1")
    post = hooks._audited("post_tool_call", spy(None))
    post(tool_name="terminal", status="ok", tool_call_id="c1")
    post(tool_name="terminal", status="blocked", tool_call_id="c1")
    assert linhas(pasta) == [] and "c1" not in hooks._APPROVED


def test_blocked_without_an_approval_is_not_denied(hooks, pasta):
    hooks._audited("post_tool_call", spy(None))(tool_name="terminal", status="blocked", tool_call_id="never")
    assert linhas(pasta) == []


def test_denied_is_recorded_even_in_off_with_mode_off(hooks, pasta):
    approve(hooks, "c1")
    (pasta / "OFF").write_text("")
    hooks._audited("post_tool_call", hooks._switched("post_tool_call", spy(None)))(
        tool_name="terminal", status="blocked", tool_call_id="c1")
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["mode"]) == ("denied", "off")


def test_post_hook_still_runs_the_inner_hook_and_returns_its_result(hooks, pasta):
    seen = []
    approve(hooks, "c1")
    out = hooks._audited("post_tool_call", lambda **k: seen.append(k) or "r")(tool_name="t", status="blocked", tool_call_id="c1")
    assert out == "r" and len(seen) == 1


def test_approved_ids_are_bounded_to_256_dropping_the_oldest(hooks, pasta):
    for i in range(300):
        approve(hooks, f"c{i}")
    assert len(hooks._APPROVED) == 256
    assert "c0" not in hooks._APPROVED and "c43" not in hooks._APPROVED
    assert "c44" in hooks._APPROVED and "c299" in hooks._APPROVED


def test_approve_without_a_call_id_stores_nothing(hooks, pasta):
    hooks._audited("pre_tool_call", spy({"action": "approve", "message": "ask"}))(tool_name="terminal")
    assert "" not in hooks._APPROVED and not hooks._APPROVED


def clock(hooks, monkeypatch, seconds):
    now = [100.0]
    monkeypatch.setattr(hooks.time, "monotonic", lambda: now[0])

    def fn(**k):
        now[0] += seconds
        return None

    return fn


@pytest.mark.parametrize("seconds,slow", [(29.9, False), (30.0, True), (45.0, True)])
def test_slow_hook_is_recorded_from_30_seconds(hooks, pasta, monkeypatch, seconds, slow):
    out = hooks._audited("pre_tool_call", clock(hooks, monkeypatch, seconds))(
        tool_name="terminal", session_id="s", tool_call_id="c")
    assert out is None
    recs = linhas(pasta)
    if not slow:
        assert recs == []
        return
    (rec,) = recs
    assert (rec["ev"], rec["reason"], rec["tool"], rec["mode"], rec["call"]) == (
        "slow", "over_hook_limit", "terminal", "on", "c")


def test_slow_block_writes_both_lines(hooks, pasta, monkeypatch):
    fn = clock(hooks, monkeypatch, 31.0)
    hooks._audited("pre_tool_call", lambda **k: fn() or {"action": "block", "message": "x"})(tool_name="t")
    assert [r["ev"] for r in linhas(pasta)] == ["block", "slow"]


def test_slow_hook_that_raises_propagates_and_still_writes_the_slow_line(hooks, pasta, monkeypatch):
    tick = clock(hooks, monkeypatch, 31.0)

    def boom(**k):
        tick()
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        hooks._audited("pre_tool_call", boom)(tool_name="terminal", session_id="s", tool_call_id="c")
    (rec,) = linhas(pasta)
    assert (rec["ev"], rec["reason"], rec["tool"], rec["call"]) == ("slow", "over_hook_limit", "terminal", "c")


def test_a_failing_recorder_never_changes_what_the_hook_returns(hooks, pasta, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk")

    monkeypatch.setattr(hooks.audit, "refusal", boom)
    got = {"action": "block", "message": "x"}
    assert hooks._audited("pre_tool_call", spy(got))(tool_name="t") is got


@pytest.mark.parametrize("name", ["pre_llm_call", "transform_tool_result", "post_llm_call", "on_session_finalize", "pre_verify"])
def test_other_hooks_are_not_wrapped(hooks, name):
    fn = spy(None)
    assert hooks._audited(name, fn) is fn


def test_the_seven_real_hooks_still_take_the_off_switch(hooks, pasta):
    (pasta / "OFF").write_text("")
    for name in ("pre_llm_call", "post_tool_call", "pre_tool_call", "transform_tool_result", "post_llm_call",
                 "on_session_finalize", "pre_verify"):
        assert getattr(hooks, name)(tool_name="read_file", args={"path": ".env"}, task_id="t", session_id="s",
                                    result="r") is None, name


def test_no_shadow_file_and_no_shadow_record_left(hooks, pasta):
    assert not hasattr(hooks, "_shadow_record")
    (pasta / "SHADOW").write_text("")
    hooks.pre_tool_call(tool_name="read_file", args={"path": ".env"}, task_id="t")
    assert not (pasta / "shadow.jsonl").exists()
