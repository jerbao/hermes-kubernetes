"""regula: _live — backend remoto sem terminal ativo nao cria terminal dentro de pre_llm_call/_fire."""

import subprocess
import sys
import types

import pytest

from test_gate import Fake, found, pre, setup
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)
from test_fire_cache_vazio import CALLS


def backend(monkeypatch, env_type, active, lifecycle=True):
    """env_type do terminal; active = o que get_active_env devolve (None = sem terminal vivo)."""
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": env_type}
    if lifecycle:
        asked = []
        mod = types.ModuleType("tools.terminal_tool_lifecycle")
        mod.get_active_env = lambda task_id: asked.append(task_id) or active
        monkeypatch.setitem(sys.modules, "tools.terminal_tool_lifecycle", mod)
        return asked
    # sem get_active_env o `from ... import` levanta ImportError; um None em sys.modules quebraria o rebind_loaded_modules do skeleton
    monkeypatch.setitem(sys.modules, "tools.terminal_tool_lifecycle", types.ModuleType("tools.terminal_tool_lifecycle"))


def spy_file_ops(hooks, monkeypatch, ops=None):
    seen = []

    def get_file_ops(task_id):
        seen.append(task_id)
        if ops is None:
            raise AssertionError("_get_file_ops chamado: criaria um terminal")
        return ops

    monkeypatch.setattr(sys.modules["tools.file_tools"], "_get_file_ops", get_file_ops)
    return seen


class ShOps:
    """ops remoto falso: _exec roda sh local, como um terminal ssh ja ativo."""

    env = types.SimpleNamespace(cwd=None)

    def _exec(self, command, timeout=None, cwd=None):
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
        return types.SimpleNamespace(exit_code=done.returncode, stdout=done.stdout)


def test_ssh_sem_terminal_ativo_pre_llm_call_devolve_none_sem_tocar_no_terminal(hooks, monkeypatch):
    asked = backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    hooks.state.cwd = "/repo"
    monkeypatch.setattr(hooks, "_cwd", lambda t: pytest.fail("_cwd chamado"))
    assert hooks.pre_llm_call(session_id="s", task_id="t") is None
    assert seen == [] and asked == ["t"]


def test_ssh_sem_terminal_ativo_task_id_vazio_pergunta_por_default(hooks, monkeypatch):
    asked = backend(monkeypatch, "ssh", None)
    spy_file_ops(hooks, monkeypatch)
    assert hooks.pre_llm_call(session_id="s", task_id="") is None
    assert asked == ["default"]


@pytest.mark.parametrize("name", CALLS)
def test_ssh_sem_terminal_ativo_ganchos_com_cache_populado_nao_tocam_no_terminal(hooks, monkeypatch, name):
    backend(monkeypatch, "ssh", None)
    setup(hooks, Fake((0, "")))  # _CACHE populado
    seen = spy_file_ops(hooks, monkeypatch)
    ran = []
    monkeypatch.setattr(hooks, "_cwd", lambda t: pytest.fail("_cwd chamado"))
    monkeypatch.setattr(hooks.hooks, "run", lambda *a, **k: ran.append(a))
    CALLS[name](hooks)
    assert seen == [] and ran == [] and hooks._runner.calls == []


def test_ssh_com_terminal_ativo_pre_llm_call_carrega_o_projeto(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, {"AGENTS.md": "RULES-A"})
    backend(monkeypatch, "ssh", object())
    seen = spy_file_ops(hooks, monkeypatch, ShOps())
    hooks.state.cwd = str(root)
    out = hooks.pre_llm_call(session_id="s", task_id="t")
    assert out and "RULES-A" in out["context"]
    assert seen


def test_local_sem_terminal_ativo_pre_llm_call_segue_normal(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, {"AGENTS.md": "RULES-A"})
    backend(monkeypatch, "local", None)
    hooks.state.cwd = str(root)
    out = hooks.pre_llm_call(session_id="s", task_id="t")
    assert out and "RULES-A" in out["context"]


def test_sem_modulo_lifecycle_mantem_comportamento_antigo(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, {"AGENTS.md": "RULES-A"})
    backend(monkeypatch, "ssh", None, lifecycle=False)
    seen = spy_file_ops(hooks, monkeypatch, ShOps())
    hooks.state.cwd = str(root)
    out = hooks.pre_llm_call(session_id="s", task_id="t")
    assert out and "RULES-A" in out["context"]
    assert seen


def test_sem_modulo_lifecycle_fire_segue_para_hooks_run(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None, lifecycle=False)
    setup(hooks, Fake((0, "")))
    seen = []
    monkeypatch.setattr(hooks.hooks, "run", lambda ev, *a, **k: seen.append(ev))
    CALLS["post_llm_call"](hooks)
    assert seen == ["Stop"]


@pytest.mark.parametrize("tool,args", [("read_file", {"path": ".env"}), ("terminal", {"command": "cat .env"})])
def test_ssh_sem_terminal_ativo_pre_tool_call_ainda_avalia_regras_deny(hooks, monkeypatch, tool, args):
    backend(monkeypatch, "ssh", None)
    setup(hooks)
    out = pre(hooks, tool, **args)
    assert out["action"] == "block" and "Read(.env)" in out["message"]
    assert pre(hooks, "read_file", path="ok.txt") is None
