"""nyra-project: permissions.Rules built from settings files and .claudeignore."""

import json
import os
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import permissions  # noqa: E402
import project  # noqa: E402


def mk(files, root="/repo"):
    return permissions.Rules.from_project(
        project.Project(root=root, agent_dir=".claude", files=files, agent_dir_ignored=False))


def rules(settings=None, local=None, ignore=None, root="/repo"):
    files = {}
    if settings is not None:
        files[".claude/settings.json"] = json.dumps({"permissions": settings})
    if local is not None:
        files[".claude/settings.local.json"] = json.dumps({"permissions": local})
    if ignore is not None:
        files[".claudeignore"] = ignore
    return mk(files, root)


def decide(r, tool, path, **kw):
    return r.decide(tool, {"path": path}, **kw)


def v4a(*headers):
    return {"mode": "patch", "patch": "*** Begin Patch\n" + "\n".join(headers) + "\n*** End Patch"}


def test_deny_vence_ask():
    r = rules({"deny": ["Read(.env)"], "ask": ["Read(.env)"]})
    assert decide(r, "read_file", ".env")[0] == "block"


def test_ask_sem_deny_pede_aprovacao():
    r = rules({"ask": ["Edit(docs/**)"]})
    assert decide(r, "write_file", "docs/a.md") == ("approve", "nyra-project:Edit(docs/**)")


def test_sem_regra_retorna_none():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "ok.txt") is None
    assert decide(rules(), "read_file", ".env") is None
    assert decide(r, "terminal", ".env") is None
    assert r.decide("read_file", {}) is None


def test_read_env_casa_em_subpasta():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "sub/.env")[0] == "block"
    assert decide(r, "read_file", "sub/.env.example") is None


def test_edit_glob_casa_profundo_e_nao_casa_outra_pasta():
    r = rules({"deny": ["Edit(src/**)"]})
    assert decide(r, "write_file", "src/a/b.py")[0] == "block"
    assert decide(r, "write_file", "lib/x.py") is None


def test_settings_json_e_local_sao_mesclados():
    r = rules({"deny": ["Read(a)"]}, {"deny": ["Read(b)"], "ask": ["Read(c)"]})
    assert decide(r, "read_file", "a")[0] == "block"
    assert decide(r, "read_file", "b")[0] == "block"
    assert decide(r, "read_file", "c")[0] == "approve"


def test_claudeignore_bloqueia_leitura_e_escrita():
    r = rules(ignore="# comentario\n\nsecrets/\n*.pem\n")
    for tool in ("read_file", "write_file", "patch", "search_files"):
        assert decide(r, tool, "secrets/a.txt")[0] == "block", tool
        assert decide(r, tool, "k/x.pem")[0] == "block", tool
    assert decide(r, "read_file", "ok.txt") is None
    assert decide(r, "read_file", "comentario") is None


def test_caminho_fora_da_raiz_retorna_none():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "/etc/.env") is None
    assert decide(r, "read_file", "../x/.env") is None
    assert decide(r, "read_file", "/repository/.env") is None


def test_caminho_absoluto_dentro_da_raiz_e_julgado():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "/repo/.env")[0] == "block"
    assert decide(r, "read_file", "/repo/a/../.env")[0] == "block"


def test_ferramentas_mapeiam_para_read_e_edit():
    r = rules({"deny": ["Edit(w)"], "ask": ["Read(r)"]})
    for tool in ("read_file", "search_files"):
        assert decide(r, tool, "r")[0] == "approve" and decide(r, tool, "w") is None
    for tool in ("write_file", "patch"):
        assert decide(r, tool, "w")[0] == "block" and decide(r, tool, "r") is None


def test_deny_de_read_tambem_bloqueia_write_e_patch_no_mesmo_caminho():
    r = rules({"deny": ["Read(.env)"]})
    for tool in ("write_file", "patch"):
        assert decide(r, tool, ".env")[0] == "block", tool
        assert decide(r, tool, "ok")  is None


def test_ask_de_read_nao_afeta_escrita():
    assert decide(rules({"ask": ["Read(a)"]}), "write_file", "a") is None


def test_json_malformado_nao_levanta_e_demais_fontes_valem():
    r = mk({".claude/settings.json": "{not json", ".claude/settings.local.json": "[1,2]", ".claudeignore": "x"})
    assert decide(r, "read_file", "x")[0] == "block"
    for body in ('{"permissions": 3}', '{"permissions": {"deny": "Read(x)"}}', '{"permissions": {"deny": [1, null]}}'):
        mk({"settings.json": body})


def test_padrao_invalido_nao_derruba_from_project_e_vizinhas_valem():
    r = rules({"deny": ["Read(\\)", "Read(a)"]})
    assert decide(r, "read_file", "a")[0] == "block"


def test_patch_v4a_deny_em_qualquer_caminho_bloqueia():
    r = rules({"deny": ["Edit(secret/**)"]})
    for header in ("*** Update File: secret/a", "*** Add File: secret/a", "*** Delete File: secret/a",
                   "*** Move File: ok -> secret/a", "*** Move File: secret/a -> ok", "***Delete File:  secret/a"):
        out = r.decide("patch", v4a("*** Update File: fine", header))
        assert out and out[0] == "block", header
    assert r.decide("patch", v4a("*** Update File: fine", "*** Add File: also/fine")) is None


def test_patch_v4a_ask_em_qualquer_caminho_pede_aprovacao():
    r = rules({"ask": ["Edit(docs/**)"]})
    for header in ("*** Update File: docs/a", "*** Add File: docs/a", "*** Delete File: docs/a",
                   "*** Move File: ok -> docs/a", "*** Move File: docs/a -> ok"):
        out = r.decide("patch", v4a("*** Update File: fine", header))
        assert out == ("approve", "nyra-project:Edit(docs/**)"), header


def test_patch_v4a_deny_vence_ask_entre_caminhos_diferentes():
    r = rules({"deny": ["Edit(a)"], "ask": ["Edit(b)"]})
    assert r.decide("patch", v4a("*** Update File: b", "*** Update File: a"))[0] == "block"


def test_patch_v4a_sem_path_nao_levanta():
    r = rules({"deny": ["Edit(a)"]})
    assert r.decide("patch", {"mode": "patch", "patch": None}) is None
    assert r.decide("patch", {"mode": "patch"}) is None


def test_symlink_para_arquivo_negado_bloqueia(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / ".env").write_text("x")
    os.symlink(tmp_path / ".env", tmp_path / "link")
    os.symlink(tmp_path / ".env", tmp_path / "sub" / "link2")
    r = rules({"deny": ["Read(.env)"]}, root=str(tmp_path))
    assert decide(r, "read_file", "link")[0] == "block"
    assert decide(r, "read_file", str(tmp_path / "sub" / "link2"))[0] == "block"
    assert decide(r, "write_file", "link")[0] == "block"


def test_raiz_que_e_symlink_nao_escapa_nem_bloqueia_o_que_e_livre(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.symlink(real, tmp_path / "alias")
    r = rules({"deny": ["Read(.env)"]}, root=str(tmp_path / "alias"))
    assert decide(r, "read_file", ".env")[0] == "block"
    assert decide(r, "read_file", "ok") is None


def test_symlink_que_aponta_para_fora_da_raiz_nao_e_julgado_pelo_alvo(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("x")
    os.symlink(tmp_path / "outside.txt", root / "link")
    r = rules({"deny": ["Read(outside.txt)"]}, root=str(root))
    assert decide(r, "read_file", "link") is None


def test_search_files_sem_path_vazio_ou_none_e_julgado_como_ponto():
    r = rules({"deny": ["Read"]})
    for args in ({}, {"path": ""}, {"path": None}, {"path": "  "}):
        assert r.decide("search_files", args)[0] == "block", args
    assert r.decide("read_file", {}) is None
    scoped = rules({"deny": ["Read(src/**)"]})
    assert scoped.decide("search_files", {}) is None


def test_cwd_resolve_caminho_relativo_ao_subdiretorio():
    r = rules({"deny": ["Read(sub/secret)"]})
    assert decide(r, "read_file", "secret", cwd="/repo/sub")[0] == "block"
    assert decide(r, "read_file", "secret") is None
    assert decide(r, "read_file", "secret", cwd="/repo/other") is None
    assert decide(r, "read_file", "../sub/secret", cwd="/repo/other")[0] == "block"
    assert decide(r, "read_file", "secret", cwd="/elsewhere") is None


def test_search_files_em_diretorio_negado_por_padrao_de_pasta():
    r = rules(ignore="secrets/\n")
    assert r.decide("search_files", {"path": "secrets"})[0] == "block"
    assert r.decide("search_files", {"path": "."}) is None
