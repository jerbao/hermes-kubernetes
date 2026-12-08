"""nyra-project: hooks in __init__.py (pre_llm_call / post_tool_call) with a local sh Runner, no real Hermes."""

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import project  # noqa: E402  (so that `from .project import refs` and this share nothing global)


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    state = types.SimpleNamespace(cwd=None)

    def fake(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)
        return mod

    ops = types.SimpleNamespace(env=types.SimpleNamespace(cwd=None))
    fake("tools")
    fake("tools.approval", get_current_session_key=lambda default="": "sess")
    fake("tools.file_tools", _get_file_ops=lambda task_id: ops)
    fake("tools.terminal_tool", get_session_cwd=lambda key: state.cwd, _get_env_config=lambda: {"env_type": "local"})
    spec = importlib.util.spec_from_file_location("nyra_project_pkg", PLUGIN / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN)])
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "nyra_project_pkg", mod)
    spec.loader.exec_module(mod)
    mod.state = state
    return mod


def make_repo(tmp_path, files):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return root


def call(hooks, session="s1"):
    return hooks.pre_llm_call(session_id=session, task_id="t")


def test_pre_llm_call_devolve_contexto_na_primeira_vez_e_none_quando_nada_mudou(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "RULES-A"})
    hooks.state.cwd = str(root)
    first = call(hooks)
    assert set(first) == {"context"} and isinstance(first["context"], str)
    assert "RULES-A" in first["context"] and 'path="AGENTS.md"' in first["context"]
    assert call(hooks) is None


def test_sessoes_diferentes_recebem_o_contexto_cada_uma(tmp_path, hooks):
    hooks.state.cwd = str(make_repo(tmp_path, {"AGENTS.md": "A"}))
    assert call(hooks, "one") is not None and call(hooks, "two") is not None
    assert call(hooks, "one") is None


def test_devolve_de_novo_depois_de_editar_arquivo(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "OLD-TEXT"})
    hooks.state.cwd = str(root)
    assert call(hooks) is not None
    (root / "AGENTS.md").write_text("NEW-TEXT-LONGER")
    again = call(hooks)
    assert again and "NEW-TEXT-LONGER" in again["context"] and "OLD-TEXT" not in again["context"]
    assert call(hooks) is None


def test_devolve_de_novo_depois_de_apagar_arquivo(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "AGENTS-BODY", "CLAUDE.local.md": "LOCAL-BODY"})
    hooks.state.cwd = str(root)
    assert "LOCAL-BODY" in call(hooks)["context"]
    (root / "CLAUDE.local.md").unlink()
    again = call(hooks)
    assert again and "LOCAL-BODY" not in again["context"] and "AGENTS-BODY" in again["context"]


def test_post_tool_call_com_caminho_relativo_ao_cwd_faz_regra_paths_aparecer(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "A", ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE",
                                "src/a/x.py": ""})
    hooks.state.cwd = str(root / "src")
    first = call(hooks)
    assert "TS-RULE" not in first["context"]
    hooks.post_tool_call(tool_name="read_file", args={"path": "a/x.py"}, task_id="t", session_id="s1", status="ok")
    again = call(hooks)
    assert again and "TS-RULE" in again["context"]


def test_post_tool_call_ignora_ferramenta_sem_caminho_e_caminho_fora_da_raiz(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "A", ".claude/rules/all.md": "---\npaths: ['**']\n---\nALL-RULE"})
    hooks.state.cwd = str(root)
    call(hooks)
    hooks.post_tool_call(tool_name="read_file", args={"path": "../outside.txt"}, task_id="t", session_id="s1", status="ok")
    hooks.post_tool_call(tool_name="read_file", args={"path": "/etc/passwd"}, task_id="t", session_id="s1", status="ok")
    hooks.post_tool_call(tool_name="terminal", args={"path": "a.txt"}, task_id="t", session_id="s1", status="ok")
    hooks.post_tool_call(tool_name="read_file", args={}, task_id="t", session_id="s1")
    hooks.post_tool_call(tool_name="read_file", args=None, task_id="t", session_id="s1")
    assert call(hooks) is None
    hooks.post_tool_call(tool_name="write_file", args={"path": "new.txt"}, task_id="t", session_id="s1", status="ok")
    assert "ALL-RULE" in call(hooks)["context"]


def test_cwd_fora_de_repo_devolve_none_sem_excecao(tmp_path, hooks):
    plain = tmp_path / "plain"
    plain.mkdir()
    hooks.state.cwd = str(plain)
    assert call(hooks) is None
    hooks.post_tool_call(tool_name="read_file", args={"path": "x"}, task_id="t", session_id="s1")


def test_erro_interno_nao_levanta(hooks, monkeypatch):
    monkeypatch.setitem(sys.modules, "tools.approval", None)
    assert call(hooks) is None
    hooks.post_tool_call(tool_name="read_file", args={"path": "x"}, task_id="t", session_id="s1")


def test_post_tool_call_com_status_error_nao_marca_o_caminho(tmp_path, hooks):
    root = make_repo(tmp_path, {"AGENTS.md": "A", ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE"})
    hooks.state.cwd = str(root)
    call(hooks)
    for status in ("error", None):
        kw = {} if status is None else {"status": status}
        hooks.post_tool_call(tool_name="read_file", args={"path": "src/a.py"}, task_id="t", session_id="s1", **kw)
    assert call(hooks) is None
    hooks.post_tool_call(tool_name="read_file", args={"path": "src/a.py"}, task_id="t", session_id="s1", status="ok")
    assert "TS-RULE" in call(hooks)["context"]
