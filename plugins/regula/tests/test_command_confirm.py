"""regula: /regula state changes need approval (_approve, _confirm, _command, _exposed)."""

import itertools
import re
import sys
import time
import types

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)
from test_mode_switch import audit_lines, regula_dir  # noqa: F401  (fixture)

CODE = re.compile(r"/regula confirm (\d{6}) \(expires in 10 min\)")


class Ctx:
    def __init__(self, surface="cli", answer="apply"):
        self.surface, self.answer, self.asked = surface, answer, []

    def session_surface(self):
        return self.surface

    def ask_choice(self, question, choices):
        self.asked.append((question, choices))
        return self.answer


@pytest.fixture
def ctx(hooks, regula_dir, monkeypatch):
    monkeypatch.delenv("REGULA_CONFIRM", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    gw = types.ModuleType("gateway")
    sc = types.ModuleType("gateway.session_context")
    sc.NON_MESSAGING_SESSION_SURFACES = frozenset(
        {
            "",
            "api_server",
            "cli",
            "codex",
            "desktop",
            "gateway",
            "kanban",
            "local",
            "msgraph_webhook",
            "tool",
            "tui",
            "webhook",
        }
    )
    monkeypatch.setitem(sys.modules, "gateway", gw)
    monkeypatch.setitem(sys.modules, "gateway.session_context", sc)
    c = Ctx()
    hooks._CTX = c
    return c


def mode_on_disk(regula_dir):
    return (
        "off"
        if (regula_dir / "OFF").exists()
        else "shadow"
        if (regula_dir / "SHADOW").exists()
        else "on"
    )


def later(hooks, monkeypatch, seconds):
    now = time.monotonic()
    monkeypatch.setattr(hooks, "time", types.SimpleNamespace(monotonic=lambda: now + seconds))


def issue(hooks, action="off"):
    return CODE.search(hooks._command(action)).group(1)


def test_messaging_apply_applies(hooks, ctx, regula_dir):
    ctx.surface = "telegram"
    assert hooks._command("off") == "regula: off"
    assert ctx.asked == [("regula: off?", ["apply", "cancel"])]
    assert mode_on_disk(regula_dir) == "off" and hooks.mode() == "off"


@pytest.mark.parametrize("answer", ["cancel", None])
def test_messaging_cancel_or_none_applies_nothing(hooks, ctx, regula_dir, answer):
    ctx.surface, ctx.answer = "telegram", answer
    assert hooks._command("off") == "regula: cancelled"
    assert mode_on_disk(regula_dir) == "on" and hooks.mode() == "on"


def test_local_without_confirm_setting_applies_nothing_and_returns_a_code(hooks, ctx, regula_dir):
    out = hooks._command("off")
    assert CODE.search(out) and "expires in 10 min" in out
    assert ctx.asked == [] and mode_on_disk(regula_dir) == "on"


def test_confirm_from_messaging_asks_the_exact_action_and_applies_only_on_apply(
    hooks, ctx, regula_dir
):
    code = issue(hooks, "shadow")
    ctx.surface, ctx.answer = "telegram", "cancel"
    assert hooks._command(f"confirm {code}") == "regula: cancelled"
    assert mode_on_disk(regula_dir) == "on"
    ctx.surface = "cli"
    code = issue(hooks, "shadow")
    ctx.surface, ctx.answer = "telegram", "apply"
    assert hooks._command(f"confirm {code}") == "regula: shadow"
    assert ctx.asked[-1] == ("regula: shadow?", ["apply", "cancel"])
    assert mode_on_disk(regula_dir) == "shadow"


def test_a_code_works_once(hooks, ctx, regula_dir):
    code = issue(hooks)
    ctx.surface = "telegram"
    assert hooks._command(f"confirm {code}") == "regula: off"
    assert hooks._command(f"confirm {code}") == "regula: unknown or expired code"
    assert len(ctx.asked) == 1


def test_confirm_from_local_is_refused_and_keeps_the_code(hooks, ctx, regula_dir):
    code = issue(hooks)
    assert "works only from a messaging chat" in hooks._command(f"confirm {code}")
    assert mode_on_disk(regula_dir) == "on"
    ctx.surface = "telegram"
    assert hooks._command(f"confirm {code}") == "regula: off"


def test_code_expires_after_ten_minutes_and_is_audited(hooks, ctx, regula_dir, monkeypatch):
    code = issue(hooks)
    ctx.surface = "telegram"
    later(hooks, monkeypatch, 601)
    assert hooks._command(f"confirm {code}") == "regula: unknown or expired code"
    assert mode_on_disk(regula_dir) == "on"
    assert [r["reason"] for r in audit_lines(regula_dir)] == ["confirm_failed"]


def test_code_is_alive_just_inside_ten_minutes(hooks, ctx, regula_dir, monkeypatch):
    code = issue(hooks)
    ctx.surface = "telegram"
    later(hooks, monkeypatch, 590)
    assert hooks._command(f"confirm {code}") == "regula: off"


def test_ninth_open_code_drops_the_oldest(hooks, ctx, regula_dir, monkeypatch):
    n = itertools.count(1)
    monkeypatch.setattr(hooks, "secrets", types.SimpleNamespace(randbelow=lambda top: next(n)))
    codes = [issue(hooks) for _ in range(9)]
    assert len(hooks._CODES) == 8
    ctx.surface = "telegram"
    assert hooks._command(f"confirm {codes[0]}") == "regula: unknown or expired code"
    assert hooks._command(f"confirm {codes[1]}") == "regula: off"


@pytest.mark.parametrize("arg", ["confirm 000000", "confirm", "confirm 1 2"])
def test_wrong_code_or_no_argument_is_audited(hooks, ctx, regula_dir, arg):
    issue(hooks)
    ctx.surface = "telegram"
    assert hooks._command(arg) == "regula: unknown or expired code"
    assert [r["reason"] for r in audit_lines(regula_dir)] == ["confirm_failed"]
    assert mode_on_disk(regula_dir) == "on"


def test_confirm_setting_local_applies_from_a_local_surface(hooks, ctx, regula_dir, monkeypatch):
    monkeypatch.setenv("REGULA_CONFIRM", "local")
    assert hooks._command("off") == "regula: off"
    assert mode_on_disk(regula_dir) == "off"


def exposure(monkeypatch, backend, k8s=False, confirm=None):
    monkeypatch.setattr(
        sys.modules["tools.terminal_tool"], "_get_env_config", lambda: {"env_type": backend}
    )
    if k8s:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    if confirm:
        monkeypatch.setenv("REGULA_CONFIRM", confirm)


@pytest.mark.parametrize(
    "backend,k8s,confirm,warned",
    [
        ("local", False, None, True),
        ("docker", True, None, True),
        ("docker", False, "local", True),
        ("docker", False, None, False),
    ],
)
def test_risk_notice_follows_the_exposure(
    hooks, ctx, monkeypatch, caplog, backend, k8s, confirm, warned
):
    exposure(monkeypatch, backend, k8s, confirm)
    assert hooks._exposed() is warned
    listed = hooks._command("list")
    assert (hooks._RISK in listed) is warned
    if warned:
        assert listed.endswith(hooks._RISK)
    caplog.clear()
    hooks.register(types.SimpleNamespace(register_hook=lambda *a: None))
    assert (hooks._RISK in caplog.text) is warned


@pytest.mark.parametrize("action", ["off", "shadow", "on", "trust abc", "revoke abc"])
def test_state_changes_go_through_approval(hooks, ctx, regula_dir, monkeypatch, action):
    ran = []
    monkeypatch.setattr(hooks.hooks, "command", lambda a="": ran.append(a) or "ran")
    assert CODE.search(hooks._command(action))
    assert ran == [] and mode_on_disk(regula_dir) == "on"
    ctx.surface = "telegram"
    hooks._command(action)
    assert ctx.asked[-1][0] == f"regula: {action}?"
    assert ran == ([action] if action[0] in "tr" else [])


@pytest.mark.parametrize("bad", ["foo", "off now", "trust", "revoke a b", "on x"])
def test_anything_else_is_usage(hooks, ctx, bad):
    assert hooks._command(bad) == hooks._USAGE


@pytest.mark.parametrize(
    "surface,local", [("acp", True), ("cli", True), ("", True), ("telegram", False)]
)
def test_surface_acp_counts_as_local(hooks, ctx, surface, local):
    ctx.surface = surface
    out = hooks._command("on")
    assert bool(CODE.search(out)) is local
    assert (ctx.asked == []) is local
