"""regula: pre_tool_call / transform_tool_result gates in __init__.py with a recording fake Runner."""

import json
import os
import shlex
import subprocess

import pytest

import project
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)

CFG = {"permissions": {"deny": ["Read(.env)", "Edit(.env)"], "ask": ["Edit(docs/**)"]}}


def found(root="/repo"):
    return project.Project(root, ".claude", {".claude/settings.json": json.dumps(CFG)}, False)


class Fake:
    def __init__(self, *replies):
        self.calls, self.replies = [], list(replies)

    def __call__(self, task_id, cwd):
        def run(command, timeout):
            self.calls.append(command)
            return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return run


def setup(hooks, fake=None, cwd="/repo", warm=True):
    hooks.state.cwd = cwd
    hooks._runner = fake or Fake((0, ""))
    if warm:
        hooks._CACHE[cwd] = ("", found())
    return hooks._runner


def pre(hooks, tool, **args):
    return hooks.pre_tool_call(tool_name=tool, args=args, task_id="t")


def test_register_liga_sete_ganchos(hooks):
    seen = {}
    hooks.register(type("C", (), {"register_hook": lambda self, n, f: seen.__setitem__(n, f)})())
    assert seen == {"pre_llm_call": hooks.pre_llm_call, "post_tool_call": hooks.post_tool_call,
                    "pre_tool_call": hooks.pre_tool_call, "transform_tool_result": hooks.transform_tool_result,
                    "post_llm_call": hooks.post_llm_call, "on_session_finalize": hooks.on_session_finalize,
                    "pre_verify": hooks.pre_verify}


def test_register_liga_o_comando_quando_o_host_tem_register_command(hooks):
    cmds = {}
    ctx = type("C", (), {"register_hook": lambda self, n, f: None,
                         "register_command": lambda self, name, fn, *a, **k: cmds.__setitem__(name, fn)})()
    hooks.register(ctx)
    assert cmds == {"regula": hooks.hooks.command}


def test_read_file_negado_bloqueia(hooks):
    setup(hooks)
    out = pre(hooks, "read_file", path=".env")
    assert out["action"] == "block" and "Read(.env)" in out["message"]
    assert pre(hooks, "read_file", path="ok.txt") is None


def test_regra_ask_pede_aprovacao_com_rule_key(hooks):
    setup(hooks)
    out = pre(hooks, "write_file", path="docs/a.md")
    assert out["action"] == "approve" and out["rule_key"] == "regula:Edit(docs/**)"
    assert "Edit(docs/**)" in out["message"] and "write_file" in out["message"]


def test_terminal_e_search_files_tambem_passam_pelo_gate(hooks):
    setup(hooks)
    assert pre(hooks, "terminal", command="cat .env")["action"] == "block"
    assert pre(hooks, "search_files", path=".env")["action"] == "block"
    assert pre(hooks, "patch", path=".env")["action"] == "block"


def test_ferramenta_fora_do_gate_passa_sem_chamar_o_runner(hooks):
    fake = setup(hooks, Fake((1, "")), warm=False)
    for tool in ("web_search", "memory", "todo"):
        assert pre(hooks, tool, path=".env") is None
    assert fake.calls == []


def test_cache_quente_nao_chama_o_runner(hooks):
    fake = setup(hooks)
    pre(hooks, "read_file", path="a")
    pre(hooks, "terminal", command="ls")
    assert fake.calls == []


def test_args_que_nao_sao_dict_nao_levantam(hooks):
    setup(hooks)
    for args in (None, [], "x", 3):
        assert hooks.pre_tool_call(tool_name="read_file", args=args, task_id="t") is None


def test_falha_de_load_rapida_bloqueia_com_retry_now_e_nao_e_guardada(hooks):
    fake = setup(hooks, Fake((1, "boom")), warm=False)
    first = pre(hooks, "read_file", path="x")
    assert first["action"] == "block" and first["message"].endswith("; retry now)") and len(fake.calls) == 1
    again = pre(hooks, "terminal", command="ls")
    assert again["action"] == "block" and "retry now" in again["message"] and len(fake.calls) == 2
    assert pre(hooks, "web_search", query="q") is None and len(fake.calls) == 2


def test_cache_negativo_expira_depois_de_30s(hooks):
    fake = setup(hooks, Fake((1, "boom")), warm=False)
    key = ("t", "/repo")
    hooks._FAILED[key] = (hooks.time.monotonic() - 1, "old", float(hooks._FAIL_TTL))
    assert "retry in" in pre(hooks, "read_file", path="x")["message"] and len(fake.calls) == 0
    hooks._FAILED[key] = (hooks.time.monotonic() - hooks._FAIL_TTL - 1, "old", float(hooks._FAIL_TTL))
    pre(hooks, "read_file", path="x")
    assert len(fake.calls) == 1


def test_nao_e_repo_exit_3_devolve_none(hooks):
    fake = setup(hooks, Fake((3, "")), warm=False)
    assert pre(hooks, "read_file", path=".env") is None and len(fake.calls) == 1


def test_erro_interno_em_decide_bloqueia(hooks, monkeypatch):
    setup(hooks)
    monkeypatch.setattr(hooks.permissions.Rules, "decide", lambda *a, **k: 1 / 0)
    assert pre(hooks, "terminal", command="ls")["action"] == "block"


def test_cwd_til_e_resolvido_pelo_runner_e_as_regras_valem(hooks):
    fake = setup(hooks, Fake((0, "motd\n/repo\n/repo\n")), cwd="~", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert fake.calls == ["cd ~ && pwd && cd ~ && pwd"]
    assert pre(hooks, "read_file", path="ok") is None and len(fake.calls) == 1


def test_cwd_til_com_subpasta_mantem_o_til_sem_aspas(hooks):
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="~/my dir", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["cd ~/'my dir' && pwd && cd ~ && pwd"]


def test_falha_na_resolucao_do_cwd_bloqueia_read_mas_nao_web_search(hooks):
    fake = setup(hooks, Fake((1, "")), cwd="~", warm=False)
    out = pre(hooks, "read_file", path="x")
    assert out["action"] == "block" and "cannot resolve" in out["message"]
    assert pre(hooks, "web_search", query="q") is None
    fake.replies = [(0, "relative/path\n")]
    hooks._FAILED.clear()
    assert pre(hooks, "patch", path="x")["action"] == "block"


@pytest.mark.parametrize("cwd", ["~/a'b", "~/a$(touch PWNED)b", "/tmp/a'b", "/tmp/x$(touch PWNED)"])
def test_cwd_malicioso_nao_executa_nada_e_vai_quotado(hooks, tmp_path, cwd):
    sent = []

    def real(task_id, c):
        def run(command, timeout):
            sent.append(command)
            done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=10, cwd=tmp_path)
            return done.returncode, done.stdout
        return run

    setup(hooks, cwd=cwd, warm=False)
    hooks._runner = real
    out = pre(hooks, "read_file", path="x")
    if cwd.startswith("~/"):  # nonexistent absolute cwd = no project (passes); quoting is still proven below
        assert out["action"] == "block"
    assert not list(tmp_path.rglob("PWNED")) and not os.path.exists("PWNED") and not os.path.exists("/tmp/PWNED")
    quoted = shlex.quote(cwd[2:] if cwd.startswith("~/") else cwd)
    assert any(quoted in c for c in sent), sent


def search(hooks, **data):
    return hooks.transform_tool_result(tool_name="search_files", args={}, result=json.dumps(data), task_id="t")


def test_transform_remove_matches_negadas_e_desconta_total(hooks):
    setup(hooks)
    out = json.loads(search(hooks, total_count=3, matches=[{"path": ".env", "line": 1, "content": "K=1"},
                                                          {"path": "a.py", "line": 2, "content": "v"},
                                                          {"path": "sub/.env", "line": 1, "content": "z"}]))
    assert [m["path"] for m in out["matches"]] == ["a.py"] and out["total_count"] == 1
    assert out["_regula"] == "[regula: 2 results hidden by project permissions]"


def test_transform_files_e_counts_com_um_resultado(hooks):
    setup(hooks)
    out = json.loads(search(hooks, total_count=2, files=[".env", "ok.py"]))
    assert out["files"] == ["ok.py"] and out["total_count"] == 1 and "1 result hidden" in out["_regula"]
    out = json.loads(search(hooks, total_count=2, counts={".env": 3, "ok.py": 1}))
    assert out["counts"] == {"ok.py": 1} and "1 result hidden" in out["_regula"]


def test_transform_matches_text_remove_arquivo_negado_com_suas_linhas(hooks):
    setup(hooks)
    out = json.loads(search(hooks, total_count=3, matches_text="a.py\n  1: x\n.env\n  4: y\n  5: z"))
    assert out["matches_text"] == "a.py\n  1: x" and "2 results hidden" in out["_regula"]


def test_transform_sem_negados_devolve_none(hooks):
    setup(hooks)
    assert search(hooks, total_count=1, files=["ok.py"], matches=[{"path": "ok.py"}]) is None


def test_transform_ignora_outras_ferramentas_e_resultado_invalido(hooks):
    setup(hooks)
    assert hooks.transform_tool_result(tool_name="read_file", result=json.dumps({"files": [".env"]}), task_id="t") is None
    for result in ("not json", "[1]", None, 3):
        assert hooks.transform_tool_result(tool_name="search_files", result=result, task_id="t") is None


def test_transform_nao_chama_o_runner_com_cache_frio(hooks):
    fake = setup(hooks, warm=False)
    assert search(hooks, total_count=1, files=[".env"]) is None and fake.calls == []


def test_transform_nao_esconde_resultado_de_regra_ask(hooks):
    setup(hooks)
    hooks._CACHE["/repo"] = ("", project.Project("/repo", ".claude", {".claude/settings.json": json.dumps(
        {"permissions": {"ask": ["Read(docs/**)"]}})}, False))
    assert search(hooks, total_count=1, files=["docs/a.md"]) is None
