"""regula: gate.check for the shortcut ledger on commit and push, with real git repos."""

import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import gate  # noqa: E402
from test_gate_pr import Run, commit, found, git, mkrepo, write  # noqa: E402

LEDGER = ".nyra/PENDENCIAS.md"
BASE = {LEDGER: "# Pendencias\n"}


def stage(root, files):
    write(root, files)
    git(root, "add", "-A")


def check(root, kind, **kw):
    run = Run(root)
    msg = gate.check(kind, f"git {kind}", run, found(root, **kw))
    assert len(run.calls) == 1
    return msg


def test_commit_com_shortcut_e_linha_no_livro_libera(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n", LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n"})
    assert check(root, "commit") is None


def test_commit_com_shortcut_sem_linha_no_livro_bloqueia_citando_o_livro(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert msg and LEDGER in msg


def test_commit_com_shortcut_sem_linha_usa_o_formato_unico_do_livro(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # " + "shortcut: x, y\n"})
    assert gate.LEDGER_LINE in check(root, "commit")


def test_commit_sem_shortcut_libera(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1\n"})
    assert check(root, "commit") is None


def test_repo_com_docs_memoria_usa_esse_livro(tmp_path):
    root = mkrepo(tmp_path, {"docs/MEMORIA.md": "# Memoria\n"})
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert msg and "docs/MEMORIA.md" in msg and LEDGER not in msg
    stage(root, {"docs/MEMORIA.md": "# Memoria\n- [ ] 2026-12-06 a.py:1: x, y\n"})
    assert check(root, "commit") is None


def test_shortcut_com_id_de_card_passa_no_commit_e_bloqueia_no_push(tmp_path):
    root = mkrepo(tmp_path, BASE)
    git(root, "checkout", "-q", "-b", "feat")
    stage(root, {"a.py": "x = 1  # shortcut: [t_aaaaaaaa]\n", LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: [t_aaaaaaaa]\n"})
    assert check(root, "commit") is None
    git(root, "commit", "-qm", "c")
    assert check(root, "push")


def test_shortcut_com_texto_completo_passa_no_push(tmp_path):
    root = mkrepo(tmp_path, BASE)
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"a.py": "x = 1  # shortcut: x, y\n", LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n"})
    assert check(root, "push") is None


def test_push_sem_upstream_usa_origin_head_e_pega_shortcut_nao_registrado(tmp_path):
    root = mkrepo(tmp_path, BASE)
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "push")
    assert msg and LEDGER in msg


def test_push_sem_remote_bloqueia_com_o_motivo(tmp_path):
    root = mkrepo(tmp_path, BASE, bare=False)
    commit(root, {"a.py": "x = 1\n"})
    msg = check(root, "push")
    assert msg and "remote" in msg.lower()


def test_sem_pasta_de_agente_e_sem_memoria_pergunta_uma_vez_quando_origin_e_github(tmp_path):
    root = mkrepo(tmp_path, bare=False, url="git@github.com:jerbao/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert msg and "ask the user once" in msg and "docs/pending.md" in msg and ".nyra/pending.md" in msg


def test_sem_pasta_de_agente_e_sem_memoria_pede_ao_usuario_quando_origin_e_outro_host(tmp_path):
    root = mkrepo(tmp_path, bare=False, url="git@gitlab.example.com:team/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert msg and "ask the user before creating docs/pending.md" in msg and ".nyra/pending.md" not in msg


def test_comentarios_slash_slash_e_slash_estrela_tambem_contam(tmp_path):
    root = mkrepo(tmp_path, BASE)
    for name, line in (("a.go", "x := 1 // shortcut: x, y\n"), ("b.c", "int x; /* shortcut: x, y */\n")):
        stage(root, {name: line})
        msg = check(root, "commit")
        assert msg and LEDGER in msg, name
        git(root, "reset", "-q")
        (root / name).unlink()


def test_palavra_shortcut_fora_de_comentario_nao_conta(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": 'shortcut = "shortcut: y"\n', "n.md": "shortcut: y\n"})
    assert check(root, "commit") is None


def test_commit_com_pathspec_leva_o_working_tree_e_bloqueia_shortcut_sem_linha(tmp_path):
    root = mkrepo(tmp_path, {**BASE, "a.py": "x = 0\n"})
    write(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = gate.check("commit", "git commit a.py -m x", Run(root), found(root))
    assert msg and LEDGER in msg


def test_linha_do_livro_de_outro_arquivo_nao_cobre_o_shortcut(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n", LEDGER: "# Pendencias\n- [ ] 2026-12-06 data.py:3: x, y\n"})
    msg = check(root, "commit")
    assert msg and "a.py" in msg and LEDGER in msg


def test_linha_do_livro_no_formato_arquivo_linha_cobre_o_shortcut(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n", LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n"})
    assert check(root, "commit") is None
