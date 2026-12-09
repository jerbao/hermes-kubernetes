"""regula: docs/ e pasta de agente por posse (REGULA_OWNERS), teto por arquivo e livro excluído, com repos git reais."""

import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import context  # noqa: E402
import gate  # noqa: E402
import project  # noqa: E402
from test_gate_ledger import check, stage  # noqa: E402
from test_gate_pr import CODE, feature, git, mkrepo, pr, statuses, write  # noqa: E402
from test_project import home, put, repo, run  # noqa: E402,F401  (home é fixture autouse)

SHORT = {"a.py": "x = 1  # short" "cut: x, y\n"}
LINE = "- [ ] 2026-12-08 a.py:1: x, y\n"


def owners(monkeypatch, value):
    real = project.setting
    monkeypatch.setattr(project, "setting", lambda name, default=None: value if name == "REGULA_OWNERS" else real(name, default))


@pytest.mark.parametrize("origin", [
    "git@github.com:jerbao/r.git", "https://github.com/jerbao/r.git", "https://github.com/jerbao/r",
    "ssh://git@github.com/jerbao/r.git", "ssh://git@github.com:22/jerbao/r.git",
])
def test_ownership_sem_lista_github_e_pessoal(monkeypatch, origin):
    owners(monkeypatch, "")
    assert project.ownership(origin) == "personal"


@pytest.mark.parametrize("origin", [
    "git@gitlab.x.com:team/r.git", "https://gitlab.x.com/team/r.git", "ssh://git@gitlab.x.com/team/r.git",
])
def test_ownership_sem_lista_outro_host_e_trabalho(monkeypatch, origin):
    owners(monkeypatch, "")
    assert project.ownership(origin) == "work"


@pytest.mark.parametrize("origin,want", [
    ("git@github.com:jerbao/r.git", "personal"),
    ("https://github.com/jerbao/r", "personal"),
    ("ssh://git@github.com/jerbao/r.git", "personal"),
    ("git@gitlab.x.com:t/r.git", "work"),
    ("https://gitlab.x.com/t/r.git", "work"),
    ("ssh://git@gitlab.x.com/t/r.git", "work"),
    ("git@github.com:outro/r.git", "third-party"),
    ("https://github.com/outro/r", "third-party"),
    ("ssh://git@github.com/outro/r.git", "third-party"),
    ("git@github.com:jerbao2/r.git", "third-party"),  # prefixo por segmento, não por texto
    ("git@gitlab.y.com:t/r.git", "third-party"),
])
def test_ownership_com_lista_decide_por_host_e_dono(monkeypatch, origin, want):
    owners(monkeypatch, "github.com/jerbao gitlab.x.com")
    assert project.ownership(origin) == want


# ---- gate sem livro e sem pasta de agente, por tipo ----

def no_ledger(tmp_path, url):
    root = mkrepo(tmp_path, bare=False, url=url)
    stage(root, SHORT)
    return root


def test_gate_third_party_manda_criar_em_pasta_propria_e_excluir_no_git(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    root = no_ledger(tmp_path, "git@github.com:outro/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".nyra/pending.md" in msg and ".git/info/exclude" in msg and "never .gitignore" in msg


def test_gate_personal_pergunta_uma_vez_docs_ou_pasta_propria(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    root = no_ledger(tmp_path, "git@github.com:jerbao/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert msg and "ask the user once" in msg and "docs/pending.md" in msg and ".nyra/pending.md" in msg
    assert "never .gitignore" not in msg


def test_gate_work_pede_ao_usuario_antes_de_criar_docs_pending(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao gitlab.x.com")
    root = no_ledger(tmp_path, "git@gitlab.x.com:team/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert msg and "ask the user before creating docs/pending.md" in msg
    assert "never .gitignore" not in msg and ".nyra/pending.md" not in msg


def test_gate_third_party_usa_a_pasta_propria_configurada(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    monkeypatch.setenv("REGULA_AGENT_DIR", ".agentx")
    root = no_ledger(tmp_path, "git@github.com:outro/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".agentx/pending.md" in msg and ".agentx/ to .git/info/exclude" in msg


# ---- ordem dos livros existentes ----

@pytest.mark.parametrize("books,first", [
    (["docs/pending.md", ".nyra/pending.md", "docs/MEMORIA.md", ".claude/PENDENCIAS.md"], "docs/pending.md"),
    ([".nyra/pending.md", "docs/MEMORIA.md", ".claude/PENDENCIAS.md"], ".nyra/pending.md"),
    (["docs/MEMORIA.md", ".claude/PENDENCIAS.md"], "docs/MEMORIA.md"),
    ([".claude/PENDENCIAS.md"], ".claude/PENDENCIAS.md"),
])
def test_livro_existente_vale_na_ordem_docs_propria_memoria_pendencias(tmp_path, books, first):
    root = mkrepo(tmp_path, {b: "# livro\n" for b in books})
    stage(root, SHORT)
    msg = check(root, "commit", agent_dir=None)
    assert msg and f"has no line in {first};" in msg


def test_pasta_de_agente_sem_livro_espera_pending_md_nela(tmp_path):
    root = mkrepo(tmp_path, {".claude/settings.json": "{}\n"})
    stage(root, SHORT)
    msg = check(root, "commit", agent_dir=".claude")
    assert msg and "has no line in .claude/pending.md;" in msg


# ---- livro excluído (<own>/ em .git/info/exclude) ----

def exclude(root, entry=".nyra/"):
    with open(Path(root) / ".git" / "info" / "exclude", "a") as fh:
        fh.write(entry + "\n")


def excluded_repo(tmp_path, ledger_text):
    root = mkrepo(tmp_path)
    exclude(root)
    write(root, {".nyra/pending.md": ledger_text})
    assert git(root, "check-ignore", ".nyra/pending.md") == ".nyra/pending.md"
    return root


def test_livro_excluido_com_linha_no_disco_libera_o_commit(tmp_path):
    root = excluded_repo(tmp_path, "# pending\n" + LINE)
    stage(root, SHORT)
    assert check(root, "commit") is None


def test_livro_excluido_sem_linha_do_arquivo_bloqueia_citando_o_livro(tmp_path):
    root = excluded_repo(tmp_path, "# pending\n- [ ] 2026-12-08 outro.py:3: x, y\n")
    stage(root, SHORT)
    msg = check(root, "commit")
    assert msg and "a.py" in msg and ".nyra/pending.md" in msg


def test_pr_com_known_limit_e_linha_no_livro_excluido_libera(tmp_path):
    root, sha = feature(tmp_path, CODE)
    exclude(root)
    write(root, {".nyra/pending.md": "# pending\n" + LINE})
    statuses(root, sha, revisor="success", homologador="success")
    assert pr(root, "gh pr create --body 'Known limit: no GPU'") is None


def test_pr_com_known_limit_e_livro_excluido_sem_linha_bloqueia(tmp_path):
    root, sha = feature(tmp_path, CODE)
    exclude(root)
    write(root, {".nyra/pending.md": "# pending\n- [x] 2026-12-08 a.py:1: feito\n"})
    statuses(root, sha, revisor="success", homologador="success")
    msg = pr(root, "gh pr create --body 'Known limit: no GPU'")
    assert msg and "Known limit" in msg and "pending.md" in msg


# ---- resolução de contexto (project.load) ----

def test_docs_index_vence_a_pasta_de_agente(home):
    r = repo(home)
    put(r / "docs" / "index.md", "DOCS")
    put(r / ".nyra" / "index.md", "NYRA")
    files = project.load(run, str(r)).files
    assert files["docs/index.md"] == "DOCS" and ".nyra/index.md" not in files


def test_so_status_na_pasta_de_agente_e_carregado(home):
    r = repo(home)
    put(r / ".nyra" / "status.md", "STATUS-NYRA")
    assert project.load(run, str(r)).files[".nyra/status.md"] == "STATUS-NYRA"


def test_docs_vence_por_arquivo_e_o_outro_cai_na_pasta_de_agente(home):
    r = repo(home)
    put(r / "docs" / "index.md", "DOCS")
    put(r / ".nyra" / "index.md", "NYRA")
    put(r / ".nyra" / "status.md", "STATUS-NYRA")
    files = project.load(run, str(r)).files
    assert files["docs/index.md"] == "DOCS" and files[".nyra/status.md"] == "STATUS-NYRA"
    assert "docs/status.md" not in files and ".nyra/index.md" not in files


def test_build_inclui_index_e_status(home):
    r = repo(home)
    put(r / "docs" / "index.md", "INDEX-OK")
    put(r / ".nyra" / "status.md", "STATUS-OK")
    out = context.build(project.load(run, str(r)), set())
    assert "INDEX-OK" in out and "STATUS-OK" in out
    assert out.index("INDEX-OK") < out.index("STATUS-OK")


def test_build_corta_status_acima_de_8000_com_nota_e_mantem_o_comeco(home):
    r = repo(home)
    put(r / "docs" / "status.md", "COMECO" + "s" * 8994)  # 9000 chars
    out = context.build(project.load(run, str(r)), set())
    assert "COMECO" in out and "s" * 7990 in out and "s" * 8000 not in out
    assert "[docs/status.md cut at 8000 of 9000+ chars;" in out
    assert "truncated at" not in out


def test_build_corta_index_acima_de_6000_com_nota(home):
    r = repo(home)
    put(r / "docs" / "index.md", "i" * 6500)
    out = context.build(project.load(run, str(r)), set())
    assert "[docs/index.md cut at 6000 of 6500+ chars;" in out and "i" * 6001 not in out


def test_arquivo_sem_teto_proprio_e_cortado_em_cap_e_nao_omitido(home):
    r = repo(home)
    put(r / "AGENTS.md", "a" * (context.CAP + 5000))
    out = context.build(project.load(run, str(r)), set())
    assert f"[AGENTS.md cut at {context.CAP} of {context.CAP + 5000}+ chars;" in out and "a" * context.CAP in out
