"""nyra-project: project.refs() and the @import collection done by project.load() in a real git repo."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import project  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return tmp_path


def run(command, timeout):
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout


def repo(home, files):
    root = home / "repos" / "proj"
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def test_refs_ignora_anotacao_java_e_codigo_inline_e_pontuacao_final():
    assert project.refs("@Override @Test see @README.md. and @docs/x, `@code/y.md` @a/b.") == ["README.md", "docs/x", "a/b"]


def test_refs_sem_duplicata():
    assert project.refs("@a.md @a.md") == ["a.md"]


def test_load_carrega_import_existente_que_nao_era_arquivo_de_contexto(home):
    root = repo(home, {"AGENTS.md": "see @README.md", "README.md": "RM"})
    found = project.load(run, str(root))
    assert found.imports == {"README.md": "RM"} and "README.md" not in found.files


def test_load_import_fora_da_raiz_nao_e_lido(home):
    (home / "repos").mkdir()
    (home / "repos" / "secret.md").write_text("SECRET")
    root = repo(home, {"AGENTS.md": "@../secret.md @/etc/hostname @~/x.md"})
    found = project.load(run, str(root))
    assert found.imports == {}


def test_load_import_symlink_para_fora_da_raiz_nao_e_lido(home):
    (home / "outside.md").write_text("SECRET")
    root = repo(home, {"AGENTS.md": "@link.md"})
    os.symlink(home / "outside.md", root / "link.md")
    assert project.load(run, str(root)).imports == {}


def test_load_segue_imports_ate_5_saltos(home):
    names = "abcdefg"
    files = {"AGENTS.md": "@a.md"}
    for c, n in zip(names, names[1:]):
        files[f"{c}.md"] = f"@{n}.md"
    files["g.md"] = "end"
    found = project.load(run, str(repo(home, files)))
    assert sorted(found.imports) == ["a.md", "b.md", "c.md", "d.md", "e.md"]


def test_load_import_por_symlink_nao_e_seguido_nem_dentro_do_repo(home):
    root = repo(home, {"AGENTS.md": "@notes.md @linkdir/x.md @ok.md", ".env.md": "SECRET", "real/x.md": "RX", "ok.md": "OK"})
    os.symlink(root / ".env.md", root / "notes.md")
    os.symlink(root / "real", root / "linkdir")
    assert project.load(run, str(root)).imports == {"ok.md": "OK"}


def test_build_mostra_import_por_symlink_como_nao_encontrado(home):
    import context
    root = repo(home, {"AGENTS.md": "@notes.md", ".env.md": "SECRET"})
    os.symlink(root / ".env.md", root / "notes.md")
    out = context.build(project.load(run, str(root)), set())
    assert "[import not found: notes.md]" in out and "SECRET" not in out.split("AGENTS.md", 1)[1].split("@notes.md", 1)[1]


def test_load_import_dentro_de_dot_git_nao_e_lido_mesmo_com_extensao_de_texto(home):
    root = repo(home, {"AGENTS.md": "@.git/notes.txt @ok.md", "ok.md": "OK"})
    (root / ".git" / "notes.txt").write_text("GITSECRET")
    assert project.load(run, str(root)).imports == {"ok.md": "OK"}
