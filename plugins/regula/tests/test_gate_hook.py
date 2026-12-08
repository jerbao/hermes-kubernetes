"""nyra-project: gate.code_kinds e o hook _gate (terminal fechado, process_manage)."""

import pytest

import gate
from test_gate import pre, setup
from test_hooks import hooks  # noqa: F401  (fixture)
from test_live import spy_file_ops


@pytest.mark.parametrize("code", [
    "print('rode git push depois')", "x=1  # depois: gh pr create", "s='use git commit -m'", "print(1)",
    "c='com'+'mit'; subprocess.run(['git',c])",  # limite declarado: comando montado por variável
])
def test_code_kinds_vazio(code):
    assert gate.code_kinds(code) == []


@pytest.mark.parametrize("code,want", [
    ("subprocess.run(['git','commit','-m','x'])", ["commit"]),
    ("os.system('git commit -m x')", ["commit"]),
    ("terminal('cd r && git push')", ["push"]),
    ("subprocess.run(['gh','pr','merge','7'])", ["pr"]),
    ("s = 'gh api repos/o/r/statuses/a -f context=nyra/revisor'", ["status"]),
    ("def broken(:\n git push", ["push"]),
])
def test_code_kinds_acha(code, want):
    assert gate.code_kinds(code) == want


def test_terminal_fechado_bloqueia_commit_sem_runner_nem_file_ops(hooks, monkeypatch):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "terminal", command="git commit -m x")
    assert got and got["action"] == "block" and "not open" in got["message"]
    assert fake.calls == [] and seen == []


def test_terminal_fechado_ls_nao_bloqueia(hooks, monkeypatch):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    assert pre(hooks, "terminal", command="ls") is None
    assert fake.calls == [] and seen == []


def test_terminal_vivo_segue_para_o_gate_normal(hooks, monkeypatch):
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: True)
    monkeypatch.setattr(hooks, "_abs", lambda *a, **k: "/repo")
    got = pre(hooks, "terminal", command="git commit -m x")
    assert not (got and "not open" in got.get("message", ""))
    assert fake.calls  # o gate rodou comandos no runner


def test_process_manage_examina_data_e_nao_session_id(hooks, monkeypatch):
    spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "process_manage", action="submit", data="git push")
    assert got and "not open" in got["message"]
    assert pre(hooks, "process_manage", action="poll", session_id="git push") is None
