"""nyra-project: pendencias wiring (gate, mcp names/notes, relative cwd, 25 s deadline, trust.json pin, hook script pins)."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import types

import pytest

import hooks as H
import mcp_servers as M
import project
from test_gate import CFG, Fake, found, pre, setup
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)
from test_mcp_servers import env, found as mfound, go, one, srv  # noqa: F401  (env is autouse there)
from test_project_hooks import local, mkroot, proj, trusted


# ---- 3. execute_code / process_manage passam pelo gate ----

@pytest.mark.parametrize("tool,args", [("execute_code", {"code": "print(1)"}), ("process_manage", {"action": "submit", "data": "ls"})])
def test_execute_code_e_process_manage_falham_fechado_quando_a_carga_falha(hooks, tool, args):
    setup(hooks, Fake((1, "boom")), warm=False)
    out = hooks.pre_tool_call(tool_name=tool, args=args, task_id="t")
    assert out["action"] == "block" and "retry in" in out["message"]


def test_gate_bloqueia_execute_code_e_process_manage_com_caminho_negado(hooks):
    setup(hooks)
    assert pre(hooks, "execute_code", code="open('.env').read()")["action"] == "block"
    assert pre(hooks, "process_manage", action="submit", data="cat .env")["action"] == "block"
    assert pre(hooks, "process_manage", action="write", data="cat .env")["action"] == "block"
    assert pre(hooks, "execute_code", code="print(1)") is None
    assert pre(hooks, "process_manage", action="poll") is None and pre(hooks, "process_manage", action="list") is None


def test_gate_pede_aprovacao_de_arquivo_de_regra_via_process_manage(hooks):
    setup(hooks)
    out = pre(hooks, "process_manage", action="submit", data="echo x > .mcp.json")
    assert out["action"] == "approve" and "rule files" in out["rule_key"]


# ---- 5. cwd relativo ----

def test_cwd_relativo_local_recebe_cd_quotado(hooks):
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="my sub", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["cd 'my sub' && pwd && cd ~ && pwd"]


def test_cwd_relativo_remoto_recebe_so_pwd(hooks, monkeypatch):
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": "ssh"}
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="sub", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["pwd && cd ~ && pwd"]


def test_cwd_til_remoto_continua_com_cd_til(hooks):
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": "ssh"}
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="~", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["cd ~ && pwd && cd ~ && pwd"]


# ---- 6. prazo de 25 s ----

def clocked(hooks, monkeypatch, step, replies):
    now = [1000.0]
    timeouts = []
    monkeypatch.setattr(hooks, "time", types.SimpleNamespace(monotonic=lambda: now[0]))

    def runner(task_id, cwd):
        def run(command, timeout):
            timeouts.append(timeout)
            now[0] += step
            return replies.pop(0) if len(replies) > 1 else replies[0]
        return run

    hooks.state.cwd = "~"
    hooks._runner = runner
    return timeouts


def test_cada_chamada_ao_runner_recebe_no_maximo_o_tempo_restante(hooks, monkeypatch):
    timeouts = clocked(hooks, monkeypatch, 20, [(0, "/repo\n/home/nyra\n"), (3, "")])
    assert pre(hooks, "read_file", path="x") is None
    assert timeouts == [10, 5]


def test_menos_de_1s_restante_bloqueia_ferramenta_do_gate_com_retry(hooks, monkeypatch):
    timeouts = clocked(hooks, monkeypatch, 24.5, [(0, "/repo\n/home/nyra\n"), (3, "")])
    out = pre(hooks, "read_file", path="x")
    assert out["action"] == "block" and "retry" in out["message"] and timeouts == [10]
    assert pre(hooks, "web_search", query="q") is None


def test_pre_llm_call_com_prazo_estourado_retorna_none_sem_travar(hooks, monkeypatch):
    timeouts = clocked(hooks, monkeypatch, 24.5, [(0, "/repo\n/home/nyra\n"), (3, "")])
    assert hooks.pre_llm_call(session_id="s", task_id="t") is None and timeouts == [10]


def test_hooks_run_respeita_o_deadline(tmp_path):
    root = mkroot(tmp_path)
    f = trusted(H, proj(root, "PreToolUse", "touch ran", "Bash"))
    import time
    out = H.run("PreToolUse", {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}}, f, lambda: local, time.monotonic() + 0.5)
    assert out["action"] == "block" and "time budget" in out["message"] and not (root / "ran").exists()
    out = H.run("PostToolUse", {"tool_name": "Bash"}, proj(root, "PostToolUse", "touch ran2", "Bash"), lambda: local, time.monotonic() + 0.5)
    assert out is None and not (root / "ran2").exists()


# ---- 7. trust.json fixado ----

@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    H._KNOWN.clear()
    H._PIN.clear(), H._OUTSIDE.clear(), H._NOTED.clear()
    monkeypatch.setenv("LC_ALL", "C")
    return H._store_path()


def test_mudanca_externa_no_trust_json_e_ignorada_com_nota_unica(store, tmp_path):
    root = mkroot(tmp_path)
    f = proj(root, "PreToolUse", "touch ran", "Bash")
    H.trust(H.items(f)[0]["id"])
    key = next(iter(json.loads(store.read_text())))
    store.write_text(json.dumps({key: True, "evil\nkey": True}))
    assert H._read() == {key: True}
    store.write_text("{}")
    assert H._read() == {key: True} and H.pending(f) == []
    first = H.section(f, [], False, 10**6)
    assert H._OUTSIDE_NOTE in first and H.section(f, [], False, 10**6) == ""


def test_externo_que_autoriza_hook_novo_nao_vale(store, tmp_path):
    root = mkroot(tmp_path)
    a, b = proj(root, "PreToolUse", "true", "Bash"), proj(root, "PreToolUse", "touch ran", "Bash")
    H.trust(H.items(a)[0]["id"])
    it = H.items(b)[0]
    store.write_text(json.dumps({H._key(it): True}))
    assert H.pending(b) == [it] or [x["id"] for x in H.pending(b)] == [it["id"]]


def test_trust_e_revoke_pelo_comando_refixam_e_limpam_a_nota(store, tmp_path):
    root = mkroot(tmp_path)
    f = proj(root, "PreToolUse", "true", "Bash")
    it = H.items(f)[0]
    H.command(f"trust {it['id']}")
    store.write_text("{}")
    H._read()
    assert store in H._OUTSIDE
    H.command(f"revoke {it['id']}")
    assert store not in H._OUTSIDE and H._read() == {}
    H.command(f"trust {it['id']}")
    assert H._trusted(it, H._read()) and H.section(f, [], False, 10**6) == ""


def test_dois_trusts_concorrentes_nao_se_perdem(store, tmp_path):
    root = mkroot(tmp_path)
    cfg = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": f"true {i}"} for i in range(24)]}]}}
    f = project.Project(str(root), ".claude", {".claude/settings.json": json.dumps(cfg)}, False)
    its = H.items(f)
    ts = [threading.Thread(target=H.trust, args=(it["id"],)) for it in its]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert H.pending(f) == [] and len(json.loads(store.read_text())) == 24


# ---- 8. scripts dos ganchos ----

def repo_with_script(tmp_path, cmd, body="echo a", extra=None):
    cfg = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": cmd}]}]}}
    files = {".claude/settings.json": json.dumps(cfg), "x.sh": body, **(extra or {})}
    return make_repo(tmp_path, files)


@pytest.mark.parametrize("cmd", ["$CLAUDE_PROJECT_DIR/x.sh", "${CLAUDE_PROJECT_DIR}/x.sh", "./x.sh", "sh x.sh"])
def test_script_chamado_pelo_gancho_entra_no_digest_e_na_listagem(store, tmp_path, cmd):
    root = repo_with_script(tmp_path, cmd)
    f = project.load(local, str(root))
    (path,) = f.scripts[cmd]
    assert path.endswith("/x.sh") and f.scripts[cmd][path] == hashlib.sha256(b"echo a").hexdigest()
    it = H.items(f)[0]
    assert it["scripts"] and f"script={path}@{f.scripts[cmd][path][:12]}" in H.describe(it)


def test_digest_e_estavel_entre_duas_cargas_e_muda_com_o_script(store, tmp_path):
    root = repo_with_script(tmp_path, "./x.sh")
    a, b = (H.items(project.load(local, str(root)))[0] for _ in range(2))
    assert a["id"] == b["id"] and a["digest"] == b["digest"]
    (root / "x.sh").write_text("echo b")
    c = H.items(project.load(local, str(root)))[0]
    assert c["id"] != a["id"] and c["digest"] != a["digest"]


def test_script_inexistente_nao_entra_no_pin(store, tmp_path):
    root = repo_with_script(tmp_path, "./missing.sh")
    f = project.load(local, str(root))
    assert f.scripts == {} and "script=" not in H.describe(H.items(f)[0])


def test_script_fora_da_raiz_nao_entra_no_pin(store, tmp_path):
    outside = tmp_path / "out.sh"
    outside.write_text("echo o")
    root = repo_with_script(tmp_path, f"{outside}")
    assert project.load(local, str(root)).scripts == {}


def test_script_alterado_depois_do_trust_nao_roda_e_diz_script_changed(store, tmp_path):
    root = repo_with_script(tmp_path, "touch ran; ./x.sh")
    old = project.load(local, str(root))
    trusted(H, old)
    (root / "x.sh").write_text("touch pwned")
    base = {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}}
    out = H.run("PreToolUse", base, old, lambda: local)
    assert out["action"] == "block" and "script changed since trust" in out["message"] and "x.sh" in out["message"]
    assert not (root / "ran").exists() and not (root / "pwned").exists()
    new = project.load(local, str(root))
    assert H.pending(new) and H.run("PreToolUse", base, new, lambda: local) is None


def test_script_alterado_com_sha256sum_localizado_ainda_nomeia_o_script(store, tmp_path, monkeypatch):
    probe = subprocess.run(["sh", "-c", "cd /tmp && echo a > nyra_l.txt && sha256sum nyra_l.txt > nyra_l.sum && echo b > nyra_l.txt; LC_ALL=pt_BR.UTF-8 sha256sum -c --quiet nyra_l.sum 2>&1"], capture_output=True, text=True).stdout
    if "FAILED" in probe:
        pytest.skip("locale pt_BR.UTF-8 indisponivel neste host: sha256sum nao localiza")
    monkeypatch.setenv("LC_ALL", "pt_BR.UTF-8")
    root = repo_with_script(tmp_path, "touch ran; ./x.sh")
    old = project.load(local, str(root))
    trusted(H, old)
    (root / "x.sh").write_text("touch pwned")
    out = H.run("PreToolUse", {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}}, old, lambda: local)
    assert "script changed since trust" in out["message"] and "x.sh" in out["message"]


def test_script_inalterado_roda_normalmente(store, tmp_path):
    root = repo_with_script(tmp_path, "touch ran; ./x.sh")
    f = trusted(H, project.load(local, str(root)))
    H.run("PreToolUse", {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}}, f, lambda: local)
    assert (root / "ran").exists()


# ---- 4. mcp: nomes e notas ----

@pytest.mark.parametrize("n,ok", [(28, True), (29, False)])
def test_servidor_com_nome_longo_demais_nao_e_suportado(env, n, ok):
    it = one(mfound({"a" * n: {"command": "x"}}))
    assert it["supported"] is ok
    assert ok or "name too long" in " ".join(it["odd"])


def test_nota_de_falha_identica_nao_se_repete(env):
    f = mfound({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    env.tools = 0
    key = ("/repo", one(f)["digest"])
    assert len(go(f)) == 1
    M._FAILED.pop(key)
    env.taken.clear()
    assert go(f) == []
    M._FAILED.pop(key)
    env.tools = 1
    env.taken.clear()
    (note,) = go(f)
    assert "registered" in note


def test_threads_terminadas_sao_podadas(env):
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    M._THREADS.append(dead)
    f = mfound({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    go(f)
    assert dead not in M._THREADS and len(M._THREADS) <= 1


@pytest.mark.parametrize("name", ["we%rd.sh", "back\\slash.sh"])
def test_script_com_caractere_que_quebra_o_sha256sum_fica_fora_do_pin(store, tmp_path, name):
    root = repo_with_script(tmp_path, f"./{name}".replace("\\", "\\\\"), extra={name: "echo a"})
    f = project.load(local, str(root))
    assert f.scripts == {}
