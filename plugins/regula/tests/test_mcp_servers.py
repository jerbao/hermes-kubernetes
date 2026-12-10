"""regula: mcp_servers.py (.mcp.json servers with consent), mcp__ permission rules and the id format. Fake registration API."""

import hashlib
import json
import logging
import re
import threading
import types

import pytest

import hooks as H
import mcp_servers as M
from test_gate import Fake, pre, setup
from test_hooks import hooks as pkg, make_repo  # noqa: F401  (fixture)
from test_permissions import rules
from test_project_hooks import pre_hook, wired  # noqa: F401

SECRET = "SUPERSECRETVALUE"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("POD_SECRET", "PODSECRET123")
    saved = dict(M.API)
    for reg in (H._KNOWN, M._DONE, M._FAILED, M._NOTES):
        reg.clear()
    M._PENDING.clear()
    M._THREADS.clear()
    api = types.SimpleNamespace(calls=[], down=[], taken=set(), reject=False, tools=1)

    def register(defs):
        api.calls.append(defs)
        api.taken.update(defs)
        return [f"mcp__{k}__t" for k in defs]

    M.API.update(
        register=register,
        filter=lambda d: {} if api.reject else d,
        taken=lambda s: s in api.taken,
        count=lambda s: api.tools,
        shutdown=lambda s: (api.down.append(s), api.taken.discard(s)),
    )
    yield api
    for t in M._THREADS:
        t.join(5)
    M.API.clear()
    M.API.update(saved)


def found(servers, root="/repo"):
    return types.SimpleNamespace(root=root, agent_dir=None, files={".mcp.json": json.dumps({"mcpServers": servers})})


def go(f):
    notes = M.sync(f)
    [t.join(5) for t in list(M._THREADS)]
    return notes + M.sync(f)


def one(f):
    return M.items(f)[0]


def srv(**kw):
    return {"s": {"command": "node", "args": ["a.js"], "env": {"KEY": "envvalue"}, **kw}}


# ---- consentimento ----

def test_nao_autorizado_nunca_e_registrado_e_aparece_na_listagem(env):
    f = found({"s": {"command": "node", "args": ["a.js", "b"], "env": {"KEY": "v", "A": "w"}}})
    assert M.sync(f) == [] and [t.join(5) for t in M._THREADS] == [] and env.calls == []
    (line,) = M.listing(f)
    it = one(f)
    assert line.startswith("untrusted, not registered:") and it["id"] in line and "server='s'" in line
    assert "type='stdio'" in line and "command='node'" in line and "args=['a.js', 'b']" in line
    assert "env_keys=['A', 'KEY']" in line and f"/regula trust {it['id']}" in line and "root=/repo" in line


def test_trust_registra_com_cwd_na_raiz_e_nome_proj(env):
    f = found(srv(), root="/some/repo")
    it = one(f)
    assert H.command(f"trust {it['id']}").startswith(f"trusted {it['id']}")
    (note,) = go(f)
    assert "registered (1 tools" in note and "cwd='/some/repo'" in note
    assert env.calls == [{"proj_s": {"command": "node", "args": ["a.js"], "env": {"KEY": "envvalue"}, "cwd": "/some/repo"}}]
    assert go(f) == [] and len(env.calls) == 1 and M.listing(f) == []


@pytest.mark.parametrize("edit", [
    {"args": ["b.js"]}, {"env": {"KEY": "outro"}}, {"command": "deno"},
])
def test_mudar_args_env_valor_ou_command_invalida(env, edit):
    f = found(srv())
    H.trust(one(f)["id"])
    g = found(srv(**edit))
    assert one(g)["id"] != one(f)["id"] and M.sync(g) == [] and "untrusted" in M.listing(g)[0]
    assert [t.join(5) for t in M._THREADS] == [] and env.calls == []


@pytest.mark.parametrize("edit", [{"url": "https://x.test/other"}, {"headers": {"A": "2"}}])
def test_mudar_url_ou_headers_invalida(env, edit):
    base = {"r": {"type": "http", "url": "https://x.test/s", "headers": {"A": "1"}}}
    f = found(base)
    H.trust(one(f)["id"])
    g = found({"r": {**base["r"], **edit}})
    assert one(g)["id"] != one(f)["id"] and "untrusted" in M.listing(g)[0]
    assert M.sync(g) == [] and env.calls == []


def test_http_registra_url_e_headers_expandidos_sem_cwd(env):
    f = found({"r": {"type": "sse", "url": "https://x.test/s", "headers": {"A": "${CLAUDE_PROJECT_DIR}"}}})
    H.trust(one(f)["id"])
    go(f)
    assert env.calls == [{"proj_r": {"url": "https://x.test/s", "headers": {"A": "/repo"}, "transport": "sse"}}]


# ---- segredos ----

def leak_cases():
    return {
        "nested": {"command": "x", "args": ["${q:b ${KEY}"], "env": {"KEY": SECRET}},
        "default": {"command": "x", "args": ["${MISSING:-${KEY}}"], "env": {"KEY": SECRET}},
        "url": {"type": "http", "url": f"https://u:{SECRET}@h.test/p?t={SECRET}#{SECRET}", "headers": {"A": SECRET}},
        "hdr": {"type": "http", "url": "https://h.test", "headers": {"A": "${${B}", "B": SECRET}},
        "envref": {"command": "x", "args": ["${A}"], "env": {"A": "${${B}", "B": SECRET}},
        "pod": {"command": "x", "args": ["${POD_SECRET}"], "env": {"K": SECRET}},
    }


def test_valor_de_env_nunca_aparece_na_listagem_contexto_resposta_nem_log(env, caplog):
    caplog.set_level(logging.DEBUG)
    f = found(leak_cases())
    text = "\n".join(M.listing(f) + [i["text"] for i in M.items(f)] + [H.command("list")])
    for it in M.items(f):
        text += H.command(f"trust {it['id']}") + H.command(f"revoke {it['id']}") + H.section(f, [], True, 10**6)
    text += "\n".join(go(f)) + H.section(f, M.listing(f), True, 10**6)
    assert SECRET not in text and "PODSECRET123" not in text
    assert SECRET not in caplog.text and "PODSECRET123" not in caplog.text


def test_valor_de_env_so_vai_para_o_register_nunca_para_texto_visivel(env, caplog):
    f = found({"a": {"command": "x", "args": ["${KEY}"], "env": {"KEY": SECRET}}})
    H.trust(one(f)["id"])
    notes = go(f)
    assert env.calls[0]["proj_a"]["args"] == [SECRET] and SECRET not in "\n".join(notes) + caplog.text


def test_variavel_do_pod_nunca_e_expandida(env):
    f = found({"a": {"command": "x", "args": ["${POD_SECRET}", "${CLAUDE_PROJECT_DIR}", "${NOPE:-d}"]}})
    it = one(f)
    assert not it["supported"] and "unexpandable ${POD_SECRET}" in " ".join(it["odd"])
    assert H.command(f"trust {it['id']}").startswith("hook ") and go(f) == [] and env.calls == []
    assert "PODSECRET123" not in json.dumps(env.calls)


def test_default_vazio_e_variaveis_do_proprio_env_expandem(env):
    f = found({"b": {"command": "x", "args": ["${CLAUDE_PROJECT_DIR}/s", "${NOPE:-d}", "${E}"], "env": {"P": "${CLAUDE_PROJECT_DIR}", "E": "e"}}})
    H.trust(one(f)["id"])
    go(f)
    got = env.calls[0]["proj_b"]
    assert got["args"] == ["/repo/s", "d", "e"] and got["env"] == {"P": "/repo", "E": "e"}


@pytest.mark.parametrize("arg,why", [("${q:b ${KEY}", "malformed"), ("${A}", "expands to")])
def test_referencia_malformada_ou_que_expande_para_referencia_nao_e_suportada(env, arg, why):
    d = {"a": {"command": "x", "args": [arg], "env": {"A": "${${B}", "B": "v", "KEY": "k"}}}
    it = one(found(d))
    assert not it["supported"] and why in " ".join(it["odd"])


def test_token_literal_nos_args_e_exibido_comportamento_aceito(env):
    f = found({"a": {"command": "x", "args": ["--token=LITERALTOKEN"]}})
    assert "--token=LITERALTOKEN" in M.listing(f)[0]


def test_url_na_listagem_mostra_scheme_host_path_sem_usuario_query_nem_fragmento(env):
    f = found({"r": {"type": "http", "url": "https://user:pw@h.test:8/p/q?token=TOK#frag"}})
    line = M.listing(f)[0]
    assert "url='https://h.test:8/p/q?…'" in line
    assert not any(x in line for x in ("user", "pw", "TOK", "frag"))
    assert "url='https://h.test/p'" in M.listing(found({"r": {"type": "http", "url": "https://h.test/p"}}))[0]


def test_url_ilegivel_nao_derruba_a_listagem(env):
    f = found({"r": {"type": "http", "url": "http://[bad/"}, "n": {"type": "http", "url": 3}})
    assert len(M.listing(f)) == 2 and [i["supported"] for i in M.items(f)] == [True, False]
    assert "<unparseable url>" in M._url("http://[bad/") and M._url(3) == "<unparseable url>"


def test_args_sao_cortados_em_200(env):
    f = found({"l": {"command": "x", "args": ["y" * 300, "z" * 200]}})
    line = M.listing(f)[0]
    assert "y" * 200 + "…" in line and "y" * 201 not in line and "z" * 200 in line and "…'" not in "z" * 200


def test_header_keys_sao_listadas_sem_valores(env):
    f = found({"r": {"type": "http", "url": "https://h.test", "headers": {"B": SECRET, "A": SECRET}}})
    line = M.listing(f)[0]
    assert "header_keys=['A', 'B']" in line and SECRET not in line


# ---- escopo por repo e dono ----

def test_mesma_definicao_em_duas_raizes_tem_ids_diferentes_e_trust_vale_so_para_a_raiz(env):
    d = {"s": {"command": "node", "args": ["a.js"]}}
    a, b = found(d, "/rootA"), found(d, "/rootB")
    ia, ib = one(a), one(b)
    assert ia["id"] != ib["id"] and ia["digest"] == ib["digest"]
    said = H.command(f"trust {ia['id']}")
    store = H._read()
    assert "root=/rootA" in said and H._trusted(ia, store) and not H._trusted(ib, store)
    assert "root=/rootB" in M.listing(b)[0] and M.sync(b) == [] and M.listing(a) == []
    assert env.calls == []
    go(a)
    assert env.calls == [{"proj_s": {"command": "node", "args": ["a.js"], "env": {}, "cwd": "/rootA"}}]


def test_trust_em_a_nao_registra_b(env):
    d = {"s": {"command": "node"}}
    a, b = found(d, "/rootA"), found(d, "/rootB")
    H.trust(one(a)["id"])
    go(b)
    assert env.calls == [] and ("/rootB", one(b)["digest"]) not in M._DONE


def test_nome_ocupado_recusa_b_revoke_de_b_nao_derruba_e_revoke_de_a_derruba(env):
    d = {"s": {"command": "node"}}
    a, b = found(d, "/rootA"), found(d, "/rootB")
    ia, ib = one(a), one(b)
    H.trust(ia["id"])
    assert "registered (1 tools" in go(a)[0]
    H.trust(ib["id"])
    (note,) = go(b)
    assert "already exists" in note and len(env.calls) == 1 and ("/rootB", ib["digest"]) not in M._DONE
    assert "not registered in this process" in H.command(f"revoke {ib['id']}") and env.down == []
    assert "unregistered 'proj_s'" in H.command(f"revoke {ia['id']}") and env.down == ["proj_s"]
    assert "not registered in this process" in H.command(f"revoke {ia['id']}") and env.down == ["proj_s"]


def test_nomes_repetidos_no_mesmo_arquivo_sao_recusados(env):
    items = M.items(found({"a_b": {"command": "x"}, "a.b": {"command": "x"}}))
    assert [i["supported"] for i in items] == [True, False]
    assert "collides" in " ".join(items[1]["odd"]) or "letters" in " ".join(items[1]["odd"])


# ---- falhas ----

def test_falha_de_registro_nao_marca_feito_gera_nota_e_tenta_de_novo_apos_backoff(env, monkeypatch):
    f = found({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    env.tools = 0
    key = ("/repo", one(f)["digest"])
    (note,) = go(f)
    assert "exposed no tools" in note and key not in M._DONE and key in M._FAILED and len(env.calls) == 1
    assert go(f) == [] and len(env.calls) == 1
    M._FAILED[key] -= M._RETRY + 1
    env.tools = 1
    env.taken.clear()
    (note,) = go(f)
    assert "registered (1 tools" in note and len(env.calls) == 2 and M._DONE[key] == "proj_s"


def test_filtro_de_seguranca_que_recusa_gera_nota_visivel(env):
    f = found({"c": {"command": "sh"}})
    H.trust(one(f)["id"])
    env.reject = True
    (note,) = go(f)
    assert "security filter" in note and env.calls == []


def test_excecao_do_register_mostra_so_o_tipo_nunca_a_mensagem(env, caplog):
    caplog.set_level(logging.WARNING)
    M.API["register"] = lambda d: (_ for _ in ()).throw(ValueError(f"detail {SECRET}"))
    f = found({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    (note,) = go(f)
    assert "ValueError" in note and SECRET not in note and "detail" not in note and SECRET not in caplog.text
    assert ("/repo", one(f)["digest"]) not in M._DONE and go(f) == []


def test_excecao_do_shutdown_no_revoke_mostra_so_o_tipo(env):
    f = found({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    go(f)
    M.API["shutdown"] = lambda s: (_ for _ in ()).throw(RuntimeError(f"x {SECRET}"))
    said = H.command(f"revoke {one(f)['id']}")
    assert "could not unregister 'proj_s' (RuntimeError)" in said and SECRET not in said


def test_revoke_durante_a_conexao_derruba_o_servidor(env):
    gate, block = threading.Event(), threading.Event()
    real = M.API["register"]
    M.API["register"] = lambda d: (gate.set(), block.wait(5), real(d))[2]
    f = found({"slow": {"command": "x"}})
    it = one(f)
    H.trust(it["id"])
    assert M.sync(f) == [] and gate.wait(5) and M.sync(f) == []
    assert "not registered in this process" in H.command(f"revoke {it['id']}")
    block.set()
    [t.join(5) for t in M._THREADS]
    assert env.down == ["proj_slow"] and ("/repo", it["digest"]) not in M._DONE


@pytest.mark.parametrize("name,ok", [("x__y", False), ("x_", False), ("a.b", False), ("a-b", False), ("_x", True), ("x_y", True), ("x1", True)])
def test_nomes_suportados(env, name, ok):
    assert one(found({name: {"command": "x"}}))["supported"] is ok


@pytest.mark.parametrize("d", [
    {"type": "ws", "url": "u"}, {"command": "x", "cwd": "/"}, {"command": 3}, {"command": "x", "args": "a"},
    {"command": "x", "env": {"A": 1}}, {"type": "http", "url": 3}, {"type": "http", "url": "u", "headers": []}, 7,
])
def test_definicoes_malformadas_ou_com_chaves_extras_nao_sao_suportadas(env, d):
    f = found({"s": d})
    it = one(f)
    assert not it["supported"] and go(f) == [] and env.calls == []


def test_mcp_json_quebrado_vira_uma_entrada_nao_suportada(env):
    f = types.SimpleNamespace(root="/r", agent_dir=None, files={".mcp.json": '{"mcpServers": {"a"'})
    assert [i["supported"] for i in M.items(f)] == [False]


# ---- regras mcp__ em permissions ----

@pytest.mark.parametrize("rule", ["mcp__proj_s", "mcp__proj_s__*"])
def test_deny_do_servidor_bloqueia_todas_as_ferramentas(rule):
    r = rules({"deny": [rule]})
    for tool in ("mcp__proj_s__t", "mcp__proj_s__other"):
        assert r.decide(tool, {})[0] == "block", tool
    assert r.decide("mcp__proj_sx__t", {}) is None and r.decide("mcp__other__t", {}) is None


def test_deny_de_uma_ferramenta_so_bloqueia_essa():
    r = rules({"deny": ["mcp__proj_s__t"]})
    assert r.decide("mcp__proj_s__t", {})[0] == "block" and r.decide("mcp__proj_s__u", {}) is None


def test_regra_sem_asterisco_nao_casa_servidor_de_prefixo_parecido():
    assert rules({"deny": ["mcp__proj_s"]}).decide("mcp__proj_sx__t", {}) is None
    assert rules({"deny": ["mcp__proj_s__*"]}).decide("mcp__proj_sx__t", {}) is None


def test_glob_no_meio_do_nome_da_ferramenta():
    r = rules({"ask": ["mcp__proj_s__get_*"]})
    assert r.decide("mcp__proj_s__get_x", {})[0] == "approve" and r.decide("mcp__proj_s__put_x", {}) is None


def test_deny_vence_ask_em_mcp():
    r = rules({"deny": ["mcp__proj_s"], "ask": ["mcp__proj_s__t"]})
    out = r.decide("mcp__proj_s__t", {})
    assert out[0] == "block" and "mcp__proj_s" in out[1]


def test_ask_em_mcp_devolve_a_regra_como_chave():
    assert rules({"ask": ["mcp__proj_s"]}).decide("mcp__proj_s__t", {}) == ("approve", "regula:mcp__proj_s")


def test_mcp_nao_e_julgado_por_regras_de_caminho():
    assert rules({"deny": ["Read(.env)", "Bash(rm *)"]}).decide("mcp__proj_s__t", {"path": ".env"}) is None


def test_regra_mcp_com_parenteses_nao_vira_regra_mcp():
    assert rules({"deny": ["mcp__proj_s(x)"]}).decide("mcp__proj_s__t", {}) is None


def test_pre_tool_call_deny_bloqueia_ask_aprova_e_outro_servidor_passa(tmp_path, pkg):
    wired(tmp_path, pkg, {"permissions": {"deny": ["mcp__proj_x__*"], "ask": ["mcp__proj_y"]}})
    assert pkg.pre_tool_call(tool_name="mcp__proj_x__t", args={"a": 1}, task_id="t")["action"] == "block"
    out = pkg.pre_tool_call(tool_name="mcp__proj_y__t", args={}, task_id="t")
    assert out["action"] == "approve" and out["rule_key"] == "regula:mcp__proj_y"
    assert pkg.pre_tool_call(tool_name="mcp__proj_z__t", args={}, task_id="t") is None


def test_falha_ao_carregar_as_regras_nao_bloqueia_ferramenta_mcp(pkg):
    fake = setup(pkg, Fake((1, "boom")), warm=False)
    assert pre(pkg, "mcp__proj_s__t", a=1) is None and len(fake.calls) == 1
    assert pre(pkg, "read_file", path="x")["action"] == "block"


def test_gancho_do_projeto_ainda_roda_em_ferramenta_mcp(tmp_path, pkg):
    cfg = {"hooks": {"PreToolUse": [{"matcher": "mcp__srv__.*", "hooks": [{"type": "command", "command": "exit 2"}]}]}}
    wired(tmp_path, pkg, cfg)
    assert pkg.pre_tool_call(tool_name="mcp__srv__tool", args={}, task_id="t")["action"] == "block"
    assert pkg.pre_tool_call(tool_name="mcp__other__tool", args={}, task_id="t") is None


# ---- formato do id ----

def canon_mcp(name, d):
    return json.dumps({"kind": "mcp", "name": name, "def": d}, sort_keys=True, separators=(",", ":"))


def test_id_mcp_tem_12_hex_depende_da_raiz_e_a_chave_de_trust_e_raiz_mais_digest(env):
    d = {"command": "node", "args": ["a.js"]}
    a, b = one(found({"s": d}, "/rootA")), one(found({"s": d}, "/rootB"))
    canon = canon_mcp("s", d)
    assert re.fullmatch(r"[0-9a-f]{12}", a["id"]) and a["id"] != b["id"]
    assert a["id"] == hashlib.sha256(f"/rootA\n{canon}".encode()).hexdigest()[:12]
    assert a["digest"] == hashlib.sha256(canon.encode()).hexdigest()
    H._write({f"/rootA\n{a['digest']}": True})
    assert H._trusted(a, H._read()) and not H._trusted(b, H._read())


def spec_hook(root):
    cfg = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}]}}
    return types.SimpleNamespace(root=root, agent_dir=".claude", files={".claude/settings.json": json.dumps(cfg)})


def test_id_de_hook_tem_12_hex_depende_da_raiz_e_o_trust_antigo_continua_valido(env):
    a, b = H.items(spec_hook("/rootA"))[0], H.items(spec_hook("/rootB"))[0]
    spec = {"event": "PreToolUse", "matcher": "Bash", "type": "command", "command": "true", "timeout": None}
    canon = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    assert re.fullmatch(r"[0-9a-f]{12}", a["id"]) and a["id"] != b["id"] and a["digest"] == b["digest"]
    assert a["id"] == hashlib.sha256(f"/rootA\n{canon}".encode()).hexdigest()[:12]
    assert a["digest"] == hashlib.sha256(canon.encode()).hexdigest()
    H._write({f"/rootA\n{a['digest']}": True})
    assert H.pending(spec_hook("/rootA")) == [] and len(H.pending(spec_hook("/rootB"))) == 1


def test_hooks_e_mcp_no_mesmo_store_nao_se_confundem(env):
    f = found({"s": {"command": "true"}}, "/rootA")
    H.trust(one(f)["id"])
    assert len(H.pending(spec_hook("/rootA"))) == 1


def test_nome_renomeado_ocupa_o_nome_do_servidor_e_o_seguinte_colide(env):
    items = M.items(found({"a.b": {"command": "x"}, "a_b": {"command": "x"}}))
    assert [i["supported"] for i in items] == [False, False] and "collides" in " ".join(items[1]["odd"])


def test_regra_de_ferramenta_exata_nao_casa_sufixo_com_dois_sublinhados():
    r = rules({"deny": ["mcp__proj_s__t"]})
    assert r.decide("mcp__proj_s__t__x", {}) is None and r.decide("mcp__proj_s__t", {})[0] == "block"


def test_pre_llm_call_lista_servidor_nao_autorizado_so_na_primeira_vez_e_depois_registra(tmp_path, pkg):
    PH, PM = pkg.hooks, pkg.mcp_servers  # o fixture carrega o plugin como pacote: módulos próprios, não os do topo
    calls, gate = [], threading.Event()  # a nota "registered" sai uma vez só: segura o register até a chamada que dispara a thread voltar
    PM.API.update(register=lambda d: (gate.wait(30), calls.append(d), [f"mcp__{k}__t" for k in d])[2], filter=lambda d: d,
                  taken=lambda s: False, count=lambda s: 1, shutdown=lambda s: None)
    root = make_repo(tmp_path, {".mcp.json": json.dumps({"mcpServers": {"s": {"command": "node", "env": {"K": SECRET}}}})})
    pkg.state.cwd = str(root)
    first = pkg.pre_llm_call(session_id="s1", task_id="t")["context"]
    assert "untrusted, not registered" in first and "server='s'" in first and SECRET not in first
    assert pkg.pre_llm_call(session_id="s1", task_id="t") is None and calls == []
    PH.trust(next(i for i in PH._KNOWN.values() if i.get("kind") == "mcp")["id"])
    pkg.pre_llm_call(session_id="s1", task_id="t")
    gate.set()
    [t.join(30) for t in PM._THREADS]
    out = pkg.pre_llm_call(session_id="s1", task_id="t")["context"]
    assert "mcp server 'proj_s' registered (1 tools" in out and SECRET not in out
    assert calls[0]["proj_s"]["cwd"] == str(root)
