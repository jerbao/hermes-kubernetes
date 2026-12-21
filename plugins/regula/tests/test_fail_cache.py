"""regula: negative cache for permissions loading (_FAILED / _FAIL_TTL / _FAIL_MIN_COST) with a fake clock."""

import types

import pytest

import project
from test_gate import found, pre
from test_hooks import hooks  # noqa: F401  (fixture)

PREFIX = "regula: project permissions could not be loaded ("
KEY = ("t", "/repo")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def world(hooks, monkeypatch):
    """Fake clock; `load` spends `cost` seconds and fails (or returns the project if cost is None)."""
    clock = Clock()
    box = types.SimpleNamespace(clock=clock, cost=0.0, ok=False, calls=0)

    def load(run, cwd, timeout=None):
        box.calls += 1
        clock.now += box.cost
        if box.ok:
            return found()
        raise project.ProjectError("exit code 255: boom")

    hooks.state.cwd = "/repo"
    monkeypatch.setattr(hooks, "time", types.SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(hooks.project, "load", load)
    hooks._runner = lambda task_id, cwd: None
    hooks._FAILED.clear()
    hooks._CACHE.clear()
    box.hooks = hooks
    return box


def fail(w, cost):
    w.cost = cost
    return pre(w.hooks, "read_file", path="x")


def test_falha_abaixo_de_1s_nao_e_guardada_e_a_proxima_chamada_tenta_de_novo(world):
    out = fail(world, 0.2)
    assert out["action"] == "block" and out["message"].startswith(PREFIX)
    assert out["message"].endswith("; retry now)")
    assert world.hooks._FAILED == {} and world.calls == 1
    assert fail(world, 0.2)["action"] == "block"
    assert world.calls == 2


def test_falha_de_exatamente_1s_ja_e_guardada_por_2s(world):
    out = fail(world, 1.0)
    assert out["message"].endswith("; retry in 3s)") and KEY in world.hooks._FAILED
    world.clock.now += 1.9
    assert pre(world.hooks, "terminal", command="ls")["action"] == "block" and world.calls == 1
    world.clock.now += 0.2
    fail(world, 1.0)
    assert world.calls == 2


def test_janela_e_o_dobro_do_custo(world):
    out = fail(world, 5.0)
    assert out["message"].startswith(PREFIX) and "retry in 11s" in out["message"]
    world.clock.now += 9.5
    pre(world.hooks, "read_file", path="x")
    assert world.calls == 1
    world.clock.now += 1.0
    fail(world, 5.0)
    assert world.calls == 2


def test_falhas_seguidas_dobram_a_janela_ate_o_teto(world):
    fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == 2.0
    world.clock.now += 3
    fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == 4.0
    world.clock.now += 5
    fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == 8.0
    for _ in range(3):
        world.clock.now += world.hooks._FAIL_TTL + 1
        fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == world.hooks._FAIL_TTL


def test_custo_alto_e_limitado_pelo_teto(world):
    out = fail(world, 20.0)
    assert f"retry in {int(world.hooks._FAIL_TTL) + 1}s" in out["message"]
    assert world.hooks._FAILED[KEY][2] == world.hooks._FAIL_TTL


def test_sucesso_limpa_e_a_proxima_falha_comeca_do_custo(world):
    fail(world, 5.0)
    world.clock.now += 11
    world.ok = True
    assert pre(world.hooks, "read_file", path="x") is None
    assert KEY not in world.hooks._FAILED
    world.ok = False
    world.hooks._CACHE.clear()
    fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == 2.0


def test_a_chamada_que_falhou_continua_bloqueada_nos_dois_casos(world):
    for cost in (0.1, 3.0):
        world.hooks._FAILED.clear()
        out = fail(world, cost)
        assert out["action"] == "block" and out["message"].startswith(PREFIX)


def test_falha_antiga_fora_de_janela_mais_ttl_nao_conta_como_repeticao(world):
    fail(world, 1.0)
    world.clock.now += 2.0 + world.hooks._FAIL_TTL + 1     # janela 2s + TTL: passou
    fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == 2.0              # 2*cost, not 2*previous window


def test_falha_dentro_de_janela_mais_ttl_continua_dobrando(world):
    fail(world, 1.0)
    world.clock.now += 2.0 + world.hooks._FAIL_TTL - 1     # still inside
    fail(world, 1.0)
    assert world.hooks._FAILED[KEY][2] == 4.0