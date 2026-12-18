"""regula: ~ expanded with the terminal home, rule-file guard, per-session/task keys."""

import json
import os

import pytest

import project
from test_gate import Fake, pre, setup
from test_hooks import call, hooks, make_repo  # noqa: F401  (fixture)
from test_permissions import rules
from test_project_hooks import wired

ROOT = "/home/nyra/repo"
SECRET = {"permissions": {"deny": ["Read(secret/**)"]}}


def proj(cfg, root=ROOT):
    return project.Project(root, ".claude", {".claude/settings.json": json.dumps(cfg)}, False)


def tilde(hooks, cfg=SECRET, replies=((0, "/home/nyra\n/home/nyra\n"),), cwd=ROOT, warm=True):
    fake = setup(hooks, Fake(*replies), cwd=cwd, warm=False)
    if warm:
        hooks._CACHE[ROOT] = ("", proj(cfg))
    return fake


@pytest.fixture(autouse=True)
def pod_home(monkeypatch):
    monkeypatch.setenv("HOME", "/opt/data")


# ---- ~ com o home do terminal ----

@pytest.mark.parametrize("tool,args", [
    ("read_file", {"path": "~/repo/secret/k"}),
    ("search_files", {"path": "~/repo/secret", "pattern": "x"}),
    ("patch", {"mode": "patch", "patch": "*** Update File: ~/repo/secret/k\n+x\n"}),
    ("write_file", {"path": "~/repo/secret/k", "content": "x"}),
    ("terminal", {"command": "cat ~/repo/secret/k"}),
    ("terminal", {"command": "bash -c 'cat ~/repo/secret/k'"}),
    ("terminal", {"command": "echo `cat ~/repo/secret/k`"}),
])
def test_til_usa_o_home_do_terminal_nao_o_do_pod_e_bloqueia(hooks, tool, args):
    tilde(hooks)
    out = hooks.pre_tool_call(tool_name=tool, args=args, task_id="t")
    assert out and out["action"] == "block", (tool, args, out)


def test_til_de_outro_lugar_do_home_nao_e_bloqueado(hooks):
    tilde(hooks)
    assert pre(hooks, "read_file", path="~/other/x") is None
    assert pre(hooks, "terminal", command="cat ~/other/x") is None


def test_til_usuario_bloqueia_quando_ha_regra(hooks):
    tilde(hooks)
    assert pre(hooks, "read_file", path="~other/x")["action"] == "block"
    assert pre(hooks, "terminal", command="cat ~other/x")["action"] == "block"


def test_home_nao_resolvido_com_caminho_til_bloqueia(hooks):
    tilde(hooks, replies=((1, ""),))
    assert pre(hooks, "read_file", path="~/x")["action"] == "block"
    assert pre(hooks, "terminal", command="cat ~/x")["action"] == "block"


def test_decide_sem_home_e_com_til_bloqueia_e_com_home_julga():
    r = rules(SECRET["permissions"], root=ROOT)
    assert r.decide("read_file", {"path": "~/repo/secret/k"})[0] == "block"
    assert r.decide("read_file", {"path": "~/repo/secret/k"}, home="/elsewhere") is None
    assert r.decide("read_file", {"path": "~/repo/secret/k"}, home="/home/nyra")[0] == "block"
    assert r.decide("read_file", {"path": "~/repo/ok"}, home="/home/nyra") is None



def test_sem_regra_deny_ou_ask_til_nao_chama_o_terminal_nem_bloqueia(hooks):
    fake = tilde(hooks, cfg={"permissions": {}})
    assert pre(hooks, "read_file", path="~/repo/secret/k") is None
    assert pre(hooks, "terminal", command="cat ~/x") is None
    assert fake.calls == []


# ---- custo ----

def test_cwd_til_uma_chamada_ja_guarda_o_home(hooks):
    fake = tilde(hooks, replies=((0, f"{ROOT}\n/home/nyra\n"),), cwd="~")
    homes = lambda: [c for c in fake.calls if c.startswith("cd ~")]
    assert pre(hooks, "read_file", path="~/repo/ok") is None and len(homes()) == 1
    assert pre(hooks, "read_file", path="~/repo/secret/k")["action"] == "block" and len(homes()) == 1


def test_cwd_absoluto_com_til_faz_exatamente_uma_chamada(hooks):
    fake = tilde(hooks)
    pre(hooks, "read_file", path="~/repo/ok")
    pre(hooks, "terminal", command="cat ~/repo/ok")
    assert fake.calls == ["cd ~ && pwd && cd ~ && pwd"]


def test_cwd_absoluto_sem_til_nao_chama_o_runner(hooks):
    fake = tilde(hooks)
    pre(hooks, "read_file", path="repo/ok")
    assert fake.calls == []


@pytest.mark.parametrize("reply", ["/repo\n", "/repo\nrel\n", "rel\n/home/nyra\n", ""])
def test_cwd_til_com_resposta_sem_duas_linhas_absolutas_falha_fechado(hooks, reply):
    tilde(hooks, replies=((0, reply),), cwd="~")
    assert pre(hooks, "read_file", path="x")["action"] == "block"


# ---- arquivos de regra ----

RULE_FILES = [".claude/settings.json", ".claude/settings.local.json", ".claudeignore", ".mcp.json", ".agents/settings.json"]


@pytest.mark.parametrize("tool", ["write_file", "patch"])
@pytest.mark.parametrize("path", RULE_FILES)
def test_editar_arquivo_de_regra_pede_aprovacao(tool, path):
    out = rules({"deny": ["Read(.env)"]}).decide(tool, {"path": path})
    assert out and out[0] == "approve" and "rule files" in out[1], (tool, path, out)


@pytest.mark.parametrize("path", [
    "./.mcp.json", ".claude//settings.json", "sub/../.mcp.json", "../repo/.claudeignore", "/repo/.claude/settings.local.json",
    "/repo//.mcp.json", "./.agents/./settings.json",
])
def test_variacoes_do_caminho_continuam_pedindo_aprovacao(path):
    out = rules({}).decide("write_file", {"path": path})
    assert out and out[0] == "approve", path


def test_symlink_para_arquivo_de_regra_pede_aprovacao(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    os.symlink(tmp_path / ".claude" / "settings.json", tmp_path / "innocent.txt")
    r = rules({}, root=str(tmp_path))
    assert r.decide("write_file", {"path": "innocent.txt"})[0] == "approve"
    assert r.decide("patch", {"path": str(tmp_path / "innocent.txt")})[0] == "approve"


def test_leitura_do_arquivo_de_regra_nao_pergunta():
    assert rules({}).decide("read_file", {"path": ".mcp.json"}) is None


def test_deny_explicito_vence_o_ask_implicito_dos_arquivos_de_regra():
    out = rules({"deny": ["Edit(.mcp.json)"]}).decide("write_file", {"path": ".mcp.json"})
    assert out[0] == "block" and "Edit(.mcp.json)" in out[1]


def test_ask_explicito_vence_o_ask_implicito():
    assert rules({"ask": ["Edit(.mcp.json)"]}).decide("write_file", {"path": ".mcp.json"}) == ("approve", "regula:Edit(.mcp.json)")


@pytest.mark.parametrize("path", ["sub/.mcp.json", "sub/.claude/settings.json", "x/.claudeignore", ".mcp.json.bak", "mcp.json"])
def test_arquivo_parecido_fora_da_raiz_ou_com_outro_nome_passa(path):
    assert rules({}).decide("write_file", {"path": path}) is None


def test_gate_aprova_edicao_do_arquivo_de_regra(hooks):
    setup(hooks)
    out = pre(hooks, "write_file", path=".mcp.json", content="{}")
    assert out["action"] == "approve" and "rule files" in out["rule_key"]


# ---- sessões e tasks ----

def test_falha_de_carga_na_task_a_nao_bloqueia_a_task_b_no_mesmo_cwd(hooks):
    calls = []

    def runner(task_id, cwd):
        def run(command, timeout):
            calls.append(task_id)
            return (1, "boom") if task_id == "A" else (3, "")
        return run

    hooks.state.cwd = "/repo"
    hooks._runner = runner
    assert hooks.pre_tool_call(tool_name="read_file", args={"path": "x"}, task_id="A")["action"] == "block"
    assert hooks.pre_tool_call(tool_name="read_file", args={"path": "x"}, task_id="A")["action"] == "block"
    assert calls == ["A", "A"]      # a falha rápida não é guardada
    assert hooks.pre_tool_call(tool_name="read_file", args={"path": "x"}, task_id="B") is None
    assert calls == ["A", "A", "B"]


def test_arquivo_tocado_na_sessao_s1_nao_ativa_regra_paths_na_s2(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "A", ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE", "src/a.py": ""})
    hooks.state.cwd = str(root)
    assert "TS-RULE" not in call(hooks, "s1")["context"] and "TS-RULE" not in call(hooks, "s2")["context"]
    hooks.post_tool_call(tool_name="read_file", args={"path": "src/a.py"}, task_id="t", status="ok", session_id="s1")
    assert "TS-RULE" in call(hooks, "s1")["context"]
    again = call(hooks, "s2")
    assert again is None or "TS-RULE" not in again["context"]


def test_sem_session_id_a_task_id_separa_os_toques(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "A", ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE", "src/a.py": ""})
    hooks.state.cwd = str(root)
    hooks.pre_llm_call(session_id="", task_id="t1")
    hooks.post_tool_call(tool_name="read_file", args={"path": "src/a.py"}, task_id="t1", status="ok")
    assert "TS-RULE" in hooks.pre_llm_call(session_id="", task_id="t1")["context"]
    other = hooks.pre_llm_call(session_id="", task_id="t2")
    assert "TS-RULE" not in other["context"]


def test_session_id_e_task_id_vazios_reenviam_o_sessionstart_sem_compartilhar(tmp_path, hooks):
    cfg = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo x >> n"}]}]}}
    root = wired(tmp_path, hooks, cfg)
    (root / "n").unlink(missing_ok=True)
    one = hooks.pre_llm_call(session_id="", task_id="")
    two = hooks.pre_llm_call(session_id="", task_id="")
    assert one is not None and two is not None
    assert (root / "n").read_text() == "x\nx\n"



def test_sem_regra_deny_ou_ask_til_nunca_bloqueia(hooks):
    tilde(hooks, cfg={"permissions": {}}, replies=((1, ""),))
    assert pre(hooks, "read_file", path="~/repo/secret/k") is None
    assert pre(hooks, "terminal", command="cat ~/x") is None


def test_home_relativo_na_resposta_do_cwd_nao_vira_home_valido(hooks):
    import importlib  # noqa: F401
    tilde(hooks, replies=((0, f"{ROOT}\nrel\n"),), cwd="~")
    assert pre(hooks, "read_file", path="~/repo/ok")["action"] == "block"


def test_sem_session_id_a_mesma_task_nao_recebe_o_contexto_duas_vezes(tmp_path, hooks):
    hooks.state.cwd = str(make_repo(tmp_path, {"AGENTS.md": "A"}))
    assert hooks.pre_llm_call(session_id="", task_id="t1") is not None
    assert hooks.pre_llm_call(session_id="", task_id="t1") is None
    assert hooks.pre_llm_call(session_id="", task_id="t2") is not None


def test_decide_sem_regras_nao_resolve_til_nem_bloqueia():
    r = rules({})
    assert r.decide("read_file", {"path": "~/x"}) is None and r.decide("terminal", {"command": "cat ~/x"}) is None
