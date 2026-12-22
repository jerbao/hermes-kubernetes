"""regula: REGULA_AGENT_DIR swaps the own agent folder (default .nyra) in project, context and gate."""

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
from test_project import home, put, repo, run  # noqa: E402,F401  (home is an autouse fixture)

ENV = "REGULA_AGENT_DIR"


def test_default_is_nyra_with_docs_nyra_md_pair(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert project.own_dir() == ".nyra"
    assert project.own_docs() == ("NYRA.md", "NYRA.local.md")
    assert project.agent_dirs() == (".claude", ".agents", ".gemini", ".codex", ".cursor", ".nyra")


def test_valid_value_becomes_own_folder_and_docs_name(monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    assert project.own_dir() == ".agentx"
    assert project.own_docs() == ("AGENTX.md", "AGENTX.local.md")
    assert project.agent_dirs()[-1] == ".agentx" and ".nyra" not in project.agent_dirs()


@pytest.mark.parametrize(
    "raw_value", ["../x", "agentx", ".a/b", ".", "..", ".a b", ".a;rm", "/abs", ".x\n.y"]
)
def test_invalid_value_falls_back_to_nyra(monkeypatch, raw_value):
    monkeypatch.setenv(ENV, raw_value)
    assert project.own_dir() == ".nyra"
    assert project.own_docs() == ("NYRA.md", "NYRA.local.md")


def test_known_folder_in_value_is_not_duplicated(monkeypatch):
    monkeypatch.setenv(ENV, ".claude")
    assert project.agent_dirs() == (".claude", ".agents", ".gemini", ".codex", ".cursor")


def test_load_finds_the_folder_and_reads_the_doc_with_the_new_name(home, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    r = repo(home)
    put(r / ".agentx" / "AGENTX.md", "REGRA-X")
    put(r / ".agentx" / "AGENTX.local.md", "LOCAL-X")
    got = project.load(run, str(r))
    assert got.agent_dir == ".agentx"
    assert (
        got.files[".agentx/AGENTX.md"] == "REGRA-X"
        and got.files[".agentx/AGENTX.local.md"] == "LOCAL-X"
    )


def test_load_with_new_value_ignores_nyra_and_with_default_ignores_agentx(home, monkeypatch):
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


def test_load_with_invalid_value_looks_in_nyra(home, monkeypatch):
    monkeypatch.setenv(ENV, "../x")
    r = repo(home)
    put(r / ".nyra" / "NYRA.md", "N")
    got = project.load(run, str(r))
    assert got.agent_dir == ".nyra" and got.files[".nyra/NYRA.md"] == "N"


def test_load_known_folder_takes_precedence_over_own_folder(home, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    r = repo(home)
    (r / ".agentx").mkdir()
    (r / ".claude").mkdir()
    assert project.load(run, str(r)).agent_dir == ".claude"


def test_context_cites_own_folder_when_repo_has_no_folder(monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    out = context.build(project.Project("/r", None, {}, False), set())
    assert out.endswith("\nProject agent folder: .agentx/ (create on first write)")


def test_context_includes_the_doc_from_own_folder(monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    files = {".agentx/AGENTX.md": "REGRA-X"}
    out = context.build(project.Project("/r", ".agentx", files, False), set())
    assert "REGRA-X" in out and "Project agent folder: .agentx/" in out


LEDGER = ".agentx/PENDENCIAS.md"


def test_commit_gate_requires_line_in_agentx_pending(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit", agent_dir=".agentx")
    assert msg and LEDGER in msg and ".nyra/" not in msg


def test_commit_gate_allows_with_line_in_agentx_pending(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    stage(
        root,
        {
            "a.py": "x = 1  # shortcut: x, y\n",
            LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n",
        },
    )
    assert check(root, "commit", agent_dir=".agentx") is None


def test_gate_without_folder_says_create_in_own_folder(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, ".agentx")
    root = mkrepo(tmp_path, bare=False, url="git@github.com:jerbao/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".agentx/pending.md" in msg and ".nyra/pending.md" not in msg


def test_gate_with_invalid_value_says_create_in_nyra(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV, "../x")
    root = mkrepo(tmp_path, bare=False, url="git@github.com:jerbao/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".nyra/pending.md" in msg
