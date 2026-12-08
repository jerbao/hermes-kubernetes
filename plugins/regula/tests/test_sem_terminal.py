"""nyra-project: pre_tool_call sem terminal ativo nao cria terminal nem roda comando; runner remoto sem file sync."""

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

CASOS = [("terminal", {"command": "ls"}), ("read_file", {"path": "a.txt"})]


@pytest.mark.parametrize("tool,args", CASOS)
def test_sem_terminal_e_sem_session_cwd_nao_chama_file_ops_nem_runner(hooks, monkeypatch, tool, args):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    hooks.state.cwd = None
    hooks._runner = Fake((0, ""))
    assert pre(hooks, tool, **args) is None
    assert seen == [] and hooks._runner.calls == []


@pytest.mark.parametrize("tool,args", CASOS)
def test_sem_terminal_cache_vazio_com_session_cwd_nao_faz_cold_load(hooks, monkeypatch, tool, args):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    hooks.state.cwd = "/repo"
    hooks._CACHE.clear()
    hooks._runner = Fake((0, ""))
    loads = []
    monkeypatch.setattr(hooks.project, "load", lambda *a, **k: loads.append(a))
    assert pre(hooks, tool, **args) is None
    assert seen == [] and loads == [] and hooks._runner.calls == []


def com_regras(hooks, *deny):
    cfg = {"permissions": {"deny": list(deny)}}
    hooks._CACHE["/repo"] = ("", project.Project("/repo", ".claude", {".claude/settings.json": json.dumps(cfg)}, False))
    hooks.state.cwd = "/repo"
    hooks._runner = Fake((0, ""))


def test_sem_terminal_regra_com_home_sem_home_em_cache_bloqueia_sem_file_ops_nem_runner(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    out = pre(hooks, "read_file", path="~/x")
    assert out["action"] == "block" and "no terminal yet" in out["message"]
    assert seen == [] and hooks._runner.calls == []


def test_sem_terminal_deny_com_regra_home_ainda_bloqueia_arquivo_comum(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    com_regras(hooks, "Read(.env)", "Read(~/.ssh/**)")
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert seen == [] and hooks._runner.calls == []


def test_sem_terminal_cd_home_bloqueia_com_dica_e_pwd_em_seguida_passa(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    com_regras(hooks, "Read(.env)")
    out = pre(hooks, "terminal", command="cd ~/x")
    assert out["action"] == "block" and "no terminal yet" in out["message"]
    assert pre(hooks, "terminal", command="pwd") is None
    assert seen == [] and hooks._runner.calls == []


def test_com_terminal_block_por_til_nao_resolvivel_nao_tem_a_dica(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    com_regras(hooks, "Read(.env)")
    hooks._runner = Fake((0, "/repo\n/home/u\n"))
    out = pre(hooks, "read_file", path="~user/x")
    assert out["action"] == "block" and "cannot resolve" in out["message"]
    assert "no terminal yet" not in out["message"]


def test_sem_terminal_glob_sob_deny_bloqueia_sem_runner(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    com_regras(hooks, "Read(.env)")
    assert pre(hooks, "terminal", command="cat .e*")["action"] == "block"
    assert seen == [] and hooks._runner.calls == []


def test_sem_terminal_home_ja_resolvido_em_cache_aplica_regra_home_sem_runner(hooks, monkeypatch):
    backend(monkeypatch, "ssh", None)
    seen = spy_file_ops(hooks, monkeypatch)
    com_regras(hooks, "Read(~/.ssh/**)")
    hooks._RESOLVED[("t", "~")] = "/home/u"
    assert pre(hooks, "read_file", path="~/.ssh/id")["action"] == "block"
    assert pre(hooks, "read_file", path="~/ok") is None
    assert seen == [] and hooks._runner.calls == []


def test_remoto_runner_executa_exec_dentro_de_without_file_sync(hooks, monkeypatch):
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
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")
    assert flag["during"] is True and flag["on"] is False


def test_remoto_runner_sem_without_file_sync_ainda_executa(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    spy_file_ops(hooks, monkeypatch, ShOps())
    monkeypatch.setitem(sys.modules, "tools.environments.file_sync", None)  # None => ImportError
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")


# --- fallback local de _without_file_sync (nenhum core traz without_file_sync) ---

SYSONE = Path(__file__).resolve().parents[2] / "sysone" / "__init__.py"


class Manager:
    def __init__(self):
        self.calls = []

    def sync(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def sem_core(monkeypatch, terminal_backends="ausente"):
    """terminal_backends: 'ausente' | 'sem_funcao'; tools.environments.file_sync sempre sem a funcao."""
    monkeypatch.setitem(sys.modules, "tools.environments.file_sync", None)
    if terminal_backends == "ausente":
        monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", None)
    else:
        monkeypatch.setitem(sys.modules, "terminal_backends", types.ModuleType("terminal_backends"))
        monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", types.ModuleType("terminal_backends.file_sync"))


def ops_com(manager):
    return types.SimpleNamespace(env=types.SimpleNamespace(cwd=None, _sync_manager=manager))


def sysone_mod():
    spec = importlib.util.spec_from_file_location("sysone_sob_teste", SYSONE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(params=["nyra", "sysone"])
def alvo(request, hooks):
    return hooks._without_file_sync if request.param == "nyra" else sysone_mod()._without_file_sync


@pytest.mark.parametrize("core", ["ausente", "sem_funcao"])
def test_fallback_local_sync_vira_noop_na_thread_dona_e_e_restaurado(alvo, monkeypatch, core):
    sem_core(monkeypatch, core)
    manager = Manager()
    antes = manager.sync
    with alvo(ops_com(manager)):
        manager.sync("a")
        assert manager.calls == []
    manager.sync("b")
    assert manager.calls == [(("b",), {})]
    assert manager.sync == antes


def test_fallback_local_outra_thread_aciona_o_sync_real(alvo, monkeypatch):
    sem_core(monkeypatch)
    manager = Manager()
    with alvo(ops_com(manager)):
        t = threading.Thread(target=manager.sync, args=("x",), kwargs={"k": 1})
        t.start()
        t.join(5)
        assert manager.calls == [(("x",), {"k": 1})]


def test_fallback_local_restaura_o_sync_mesmo_com_excecao(alvo, monkeypatch):
    sem_core(monkeypatch)
    manager = Manager()
    with pytest.raises(RuntimeError):
        with alvo(ops_com(manager)):
            raise RuntimeError("boom")
    manager.sync()
    assert len(manager.calls) == 1


@pytest.mark.parametrize("ops", [None, types.SimpleNamespace(), types.SimpleNamespace(env=types.SimpleNamespace())])
def test_fallback_local_sem_ops_ou_sem_sync_manager_nao_levanta(alvo, monkeypatch, ops):
    sem_core(monkeypatch)
    with alvo(ops):
        pass


def test_fallback_local_runner_sem_sync_manager_ainda_executa(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    sem_core(monkeypatch)
    spy_file_ops(hooks, monkeypatch, ShOps())
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")


def test_fallback_local_runner_suprime_sync_durante_exec(hooks, monkeypatch):
    backend(monkeypatch, "ssh", object())
    sem_core(monkeypatch)
    manager = Manager()

    class Ops(ShOps):
        env = types.SimpleNamespace(cwd=None, _sync_manager=manager)

        def _exec(self, command, timeout=None, cwd=None):
            self.env._sync_manager.sync()
            return super()._exec(command, timeout, cwd)

    spy_file_ops(hooks, monkeypatch, Ops())
    assert hooks._runner("t", None)("echo ok", 5) == (0, "ok\n")
    assert manager.calls == []


# --- ordem dos cores ---

def stub_tools(monkeypatch, usado):
    @contextlib.contextmanager
    def without_file_sync():
        usado.append("tools")
        yield

    for name in ("tools.environments", "tools.environments.file_sync"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["tools.environments.file_sync"].without_file_sync = without_file_sync


def test_terminal_backends_ausente_usa_stub_de_tools_environments(hooks, monkeypatch):
    usado = []
    monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", None)
    stub_tools(monkeypatch, usado)
    manager = Manager()
    with hooks._without_file_sync(ops_com(manager)):
        manager.sync()
    assert usado == ["tools"] and len(manager.calls) == 1  # o fallback local nao entrou


def test_terminal_backends_sem_without_file_sync_cai_para_tools_environments(hooks, monkeypatch):
    usado = []
    sem_core(monkeypatch, "sem_funcao")
    stub_tools(monkeypatch, usado)
    manager = Manager()
    with hooks._without_file_sync(ops_com(manager)):
        manager.sync()
    assert usado == ["tools"] and len(manager.calls) == 1


def test_terminal_backends_com_without_file_sync_tem_prioridade(hooks, monkeypatch):
    usado = []
    stub_tools(monkeypatch, [])

    @contextlib.contextmanager
    def novo():
        usado.append("novo")
        yield

    monkeypatch.setitem(sys.modules, "terminal_backends", types.ModuleType("terminal_backends"))
    mod = types.ModuleType("terminal_backends.file_sync")
    mod.without_file_sync = novo
    monkeypatch.setitem(sys.modules, "terminal_backends.file_sync", mod)
    with hooks._without_file_sync(ops_com(Manager())):
        pass
    assert usado == ["novo"]
