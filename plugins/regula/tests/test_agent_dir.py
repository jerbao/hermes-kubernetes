"""regula: REGULA_AGENT_DIR troca a pasta de agente própria (padrão .nyra) em project, context e gate."""

import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import context  # noqa: E402
import gate  # noqa: E402
import project  # noqa: E402
from test_gate_ledger import check, stage  # noqa: E402
from test_gate_pr import mkrepo  # noqa: E402
from test_project import home, put, repo, run  # noqa: E402,F401  (home é fixture autouse)

ENV = "REGULA_AGENT_DIR"


def test_padrao_e_nyra_com_par_de_docs_nyra_md(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert project.own_dir() == ".nyra"
    assert project.own_docs() == ("NYRA.md", "NYRA.local.md")
    assert project.agent_dirs() == (".claude", ".agents", ".gemini", ".codex", ".cursor", ".nyra")


def test_valor_valido_vira_pasta_propria_e_nome_dos_docs(monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    assert project.own_dir() == ".agentx"
    assert project.own_docs() == ("AGENTX.md", "AGENTX.local.md")
    assert project.agent_dirs()[-1] == ".agentx" and ".nyra" not in project.agent_dirs()


@pytest.mark.parametrize("valor", ["../x", "agentx", ".a/b", ".", "..", ".a b", ".a;rm", "/abs", ".x\n.y"])
def test_valor_invalido_cai_em_nyra(monkeypatch, valor):
    monkeypatch.setenv(ENV, valor)
    assert project.own_dir() == ".nyra"
    assert project.own_docs() == ("NYRA.md", "NYRA.local.md")


def test_pasta_conhecida_no_valor_nao_duplica(monkeypatch):
    monkeypatch.setenv(ENV, ".claude")
    assert project.agent_dirs() == (".claude", ".agents", ".gemini", ".codex", ".cursor")


def test_load_acha_a_pasta_e_le_o_doc_com_o_nome_novo(home, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    r = repo(home)
    put(r / ".agentx" / "AGENTX.md", "REGRA-X")
    put(r / ".agentx" / "AGENTX.local.md", "LOCAL-X")
    got = project.load(run, str(r))
    assert got.agent_dir == ".agentx"
    assert got.files[".agentx/AGENTX.md"] == "REGRA-X" and got.files[".agentx/AGENTX.local.md"] == "LOCAL-X"


def test_load_com_valor_novo_ignora_nyra_e_com_padrao_ignora_agentx(home, monkeypatch):
    r = repo(home)
    put(r / ".nyra" / "NYRA.md", "N")
    put(r / ".agentx" / "AGENTX.md", "X")
    monkeypatch.setenv(ENV, ".agentx")
    assert project.load(run, str(r)).agent_dir == ".agentx"
    monkeypatch.delenv(ENV)
    assert project.load(run, str(r)).agent_dir == ".nyra"
    (r / ".nyra" / "NYRA.md").unlink()
    (r / ".nyra").rmdir()
    assert project.load(run, str(r)).agent_dir is None


def test_load_com_valor_invalido_procura_nyra(home, monkeypatch):
    monkeypatch.setenv(ENV, "../x")
    r = repo(home)
    put(r / ".nyra" / "NYRA.md", "N")
    got = project.load(run, str(r))
    assert got.agent_dir == ".nyra" and got.files[".nyra/NYRA.md"] == "N"


def test_load_de_pasta_conhecida_tem_precedencia_sobre_a_propria(home, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    r = repo(home)
    (r / ".agentx").mkdir()
    (r / ".claude").mkdir()
    assert project.load(run, str(r)).agent_dir == ".claude"


def test_contexto_cita_a_pasta_propria_quando_o_repo_nao_tem_pasta(monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    out = context.build(project.Project("/r", None, {}, False), set())
    assert out.endswith("\nProject agent folder: .agentx/ (create on first write)")


def test_contexto_inclui_o_doc_da_pasta_propria(monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    files = {".agentx/AGENTX.md": "REGRA-X"}
    out = context.build(project.Project("/r", ".agentx", files, False), set())
    assert "REGRA-X" in out and "Project agent folder: .agentx/" in out


LEDGER = ".agentx/PENDENCIAS.md"


def test_gate_do_commit_exige_linha_em_agentx_pendencias(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit", agent_dir=".agentx")
    assert msg and LEDGER in msg and ".nyra/" not in msg


def test_gate_do_commit_libera_com_a_linha_em_agentx_pendencias(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n", LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n"})
    assert check(root, "commit", agent_dir=".agentx") is None


def test_gate_sem_pasta_manda_criar_na_pasta_propria(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    root = mkrepo(tmp_path, bare=False, url="git@github.com:jerbao/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".agentx/PENDENCIAS.md" in msg and ".nyra/PENDENCIAS.md" not in msg


def test_gate_com_valor_invalido_manda_criar_em_nyra(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "../x")
    root = mkrepo(tmp_path, bare=False, url="git@github.com:jerbao/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".nyra/PENDENCIAS.md" in msg
