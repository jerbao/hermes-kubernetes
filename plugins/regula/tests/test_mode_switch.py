"""nyra-project: chave OFF/SHADOW (mode, _shadow_record, _switched e o laço que embrulha os 6 hooks)."""

import json

import pytest

from test_gate import pre, setup
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)

BLOCK = {"action": "block", "message": "nyra-project: project permissions could not be loaded (x)"}
TRUST = {"action": "block", "message": "nyra-project: the hook trust store is user-only"}
HOOKS = ("pre_llm_call", "post_tool_call", "pre_tool_call", "transform_tool_result", "post_llm_call",
         "on_session_finalize")


@pytest.fixture
def pasta(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    p = tmp_path / "home" / "nyra-project"
    p.mkdir(parents=True)
    return p


def spy(ret):
    calls = []

    def fn(*a, **k):
        calls.append(k)
        return ret

    fn.calls = calls
    return fn


def linhas(pasta):
    f = pasta / "shadow.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def test_mode_sem_arquivo_e_on(hooks, pasta):
    assert hooks.mode() == "on"


def test_mode_so_shadow_e_shadow(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    assert hooks.mode() == "shadow"


def test_mode_off_vence_shadow(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    (pasta / "OFF").write_text("")
    assert hooks.mode() == "off"


def test_mode_so_off_e_off(hooks, pasta):
    (pasta / "OFF").write_text("")
    assert hooks.mode() == "off"


@pytest.mark.parametrize("name", HOOKS)
def test_off_retorna_none_sem_executar_o_corpo(hooks, pasta, name):
    (pasta / "OFF").write_text("")
    fn = spy(BLOCK)
    assert hooks._switched(name, fn)(tool_name="x") is None
    assert fn.calls == []


def test_os_seis_hooks_reais_estao_embrulhados_e_off_nao_chama_o_corpo(hooks, pasta):
    (pasta / "OFF").write_text("")
    for name in HOOKS:
        assert getattr(getattr(hooks, name), "__name__", "") == "run", name
        assert getattr(hooks, name)(tool_name="read_file", args={"path": ".env"}, task_id="t",
                                    session_id="s", result="r") is None


def test_on_devolve_o_corpo_intacto(hooks, pasta):
    fn = spy(BLOCK)
    assert hooks._switched("pre_tool_call", fn)(tool_name="x") == BLOCK
    assert len(fn.calls) == 1
    assert linhas(pasta) == []


def test_shadow_pre_tool_call_vira_none_e_grava_jsonl(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    fn = spy(BLOCK)
    assert hooks._switched("pre_tool_call", fn)(tool_name="read_file", session_id="sess-9") is None
    assert len(fn.calls) == 1
    (rec,) = linhas(pasta)
    assert rec["tool"] == "read_file" and rec["action"] == "block"
    assert rec["message"] == BLOCK["message"] and rec["session"] == "sess-9"
    assert isinstance(rec["ts"], float)


INFRA = ["nyra-project: project permissions could not be loaded (boom)", "nyra-project: project hooks failed (boom)",
         "nyra-project: could not evaluate permissions (boom)"]
NAO_INFRA = ["Blocked by project rule Read(.env): .env", "nyra-project: hook h denied: no", "nyra-project: hook h blocked: no",
             "nyra-project: hook h could not run", "nyra-project: cannot resolve /x (untrackable cd)",
             "nyra-project: cannot expand glob *.py", "nyra-project: x"]


@pytest.mark.parametrize("msg", INFRA)
def test_shadow_so_block_de_infra_vira_none_e_grava(hooks, pasta, msg):
    (pasta / "SHADOW").write_text("")
    assert hooks._switched("pre_tool_call", spy({"action": "block", "message": msg}))(tool_name="t", args={}) is None
    assert [r["message"] for r in linhas(pasta)] == [msg]


@pytest.mark.parametrize("msg", NAO_INFRA)
def test_shadow_block_que_nao_e_infra_continua_bloqueando(hooks, pasta, msg):
    (pasta / "SHADOW").write_text("")
    got = {"action": "block", "message": msg}
    assert hooks._switched("pre_tool_call", spy(got))(tool_name="t", args={}) == got
    assert linhas(pasta) == []


def test_shadow_block_de_regra_explicita_continua_bloqueando(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    regra = {"action": "block", "message": "Blocked by project rule Read(.env): .env"}
    assert hooks._switched("pre_tool_call", spy(regra))(tool_name="read_file", args={}) == regra
    assert linhas(pasta) == []


def test_shadow_approve_continua(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    ask = {"action": "approve", "message": "ask"}
    assert hooks._switched("pre_tool_call", spy(ask))(tool_name="read_file", args={}) == ask


def test_shadow_block_de_infra_vira_none_e_grava(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    infra = {"action": "block", "message": "nyra-project: project permissions could not be loaded (x)"}
    assert hooks._switched("pre_tool_call", spy(infra))(tool_name="read_file", args={}) is None
    (rec,) = linhas(pasta)
    assert rec["message"] == infra["message"]


@pytest.mark.parametrize("modo", ["on", "shadow", "off"])
@pytest.mark.parametrize("cmd", ["touch /opt/data/nyra-project/OFF", "echo > $HERMES_HOME/nyra-project/SHADOW",
                                 "rm nyra-project/trust.json"])
def test_guard_do_switch_e_trust_vale_em_qualquer_modo(hooks, pasta, modo, cmd):
    if modo != "on":
        (pasta / modo.upper()).write_text("")
    fn = spy(None)
    out = hooks._switched("pre_tool_call", fn)(tool_name="terminal", args={"command": cmd})
    assert out == TRUST and fn.calls == []


def test_guard_nao_pega_arquivo_so_parecido_nem_tool_fora_do_gate(hooks, pasta):
    f = hooks._switched("pre_tool_call", spy(None))
    assert f(tool_name="terminal", args={"command": "cat nyra-project/OFFICE.md"}) is None
    assert f(tool_name="web_search", args={"query": "touch nyra-project/OFF"}) is None


def test_shadow_pre_tool_call_none_passa_e_nao_grava(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    assert hooks._switched("pre_tool_call", spy(None))(tool_name="x") is None
    assert linhas(pasta) == []


@pytest.mark.parametrize("name", [h for h in HOOKS if h != "pre_tool_call"])
def test_shadow_nos_outros_hooks_devolve_intacto_sem_gravar(hooks, pasta, name):
    (pasta / "SHADOW").write_text("")
    assert hooks._switched(name, spy(BLOCK))(tool_name="x") == BLOCK
    assert linhas(pasta) == []


def test_shadow_transform_tool_result_devolvendo_str(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    assert hooks._switched("transform_tool_result", spy("texto filtrado"))(tool_name="x") == "texto filtrado"


def test_shadow_pre_tool_call_devolvendo_str_nao_quebra(hooks, pasta):
    (pasta / "SHADOW").write_text("")
    assert hooks._switched("pre_tool_call", spy("texto"))(tool_name="x") == "texto"
    assert linhas(pasta) == []


def test_shadow_record_com_pasta_inexistente_nao_levanta(hooks, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "nao-existe"))
    hooks._shadow_record("x", BLOCK, "s")
    assert not (tmp_path / "nao-existe").exists()


def test_pre_tool_call_real_read_env_bloqueia_em_on_e_em_shadow(hooks, pasta):
    setup(hooks)
    for _ in range(2):
        out = pre(hooks, "read_file", path=".env")
        assert out["action"] == "block" and "Read(.env)" in out["message"]
        (pasta / "SHADOW").write_text("")
    assert linhas(pasta) == []
