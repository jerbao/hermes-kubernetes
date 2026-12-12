"""regula: gate.kind / gate.check for PRs, with real git repos and a fake `gh` on PATH."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import gate  # noqa: E402
import project  # noqa: E402

INFRA = "regula: could not evaluate"

FAKE_GH = f"""#!{sys.executable}
import json, os, re, sys
f = json.load(open(os.environ["GH_FIXTURE"]))
a = sys.argv[1:]
open(os.environ["GH_LOG"], "a").write(json.dumps(a) + "\\n")
while "-R" in a or "--repo" in a:
    i = a.index("-R" if "-R" in a else "--repo")
    del a[i:i + 2]
if a[:2] == ["pr", "view"]:
    print(json.dumps(f["pr"][a[2]]))
    sys.exit(0)
if a[:2] == ["api", "graphql"]:
    if f.get("graphql_reply"):
        print(json.dumps(f["graphql_reply"]))
        sys.exit(f.get("graphql_exit", 0))
    q = next(t for t in a if t.startswith("query="))
    repo = {{}}
    for i, oid in enumerate(re.findall(r'c\\d+:object\\(oid:"([0-9a-f]{{40}})"\\)', q)):
        if oid in f.get("absent", []):
            repo["c%d" % i] = None
        else:
            ctxs = [{{"context": s["context"], "state": s["state"].upper()}} for s in f["statuses"].get(oid, [])]
            repo["c%d" % i] = {{"status": {{"contexts": ctxs}} if ctxs else None}}
    print(json.dumps({{"data": {{"repository": repo}}}}))
    sys.exit(0)
sys.stderr.write("unexpected gh call: %r" % (a,))
sys.exit(1)
"""


def git(root, *args):
    r = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=_env(root))
    return r.stdout.strip()


def _env(root):
    tmp = Path(root).parent
    return {**os.environ, "PATH": os.pathsep.join([str(tmp / 'bin'), os.path.dirname(sys.executable), os.environ['PATH']]),
            "GH_FIXTURE": str(tmp / "gh.json"), "GH_LOG": str(tmp / "gh.log"), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def write(root, files):
    for name, text in files.items():
        p = Path(root) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def mkrepo(tmp_path, files=None, bare=True, url=None):
    """tmp_path/work: main with `files`; origin = bare repo (pushed, origin/HEAD set) or `url` or none."""
    root = tmp_path / "work"
    (tmp_path / "bin").mkdir(exist_ok=True)
    gh = tmp_path / "bin" / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "gh.json").write_text(json.dumps({"statuses": {}, "pr": {}}))
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    write(root, files or {"README.md": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    if bare:
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        git(root, "remote", "add", "origin", str(origin))
        git(root, "push", "-q", "-u", "origin", "main")
        git(root, "remote", "set-head", "origin", "main")
    elif url:
        git(root, "remote", "add", "origin", url)
    return root


def commit(root, files, msg="c"):
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-qm", msg)
    return git(root, "rev-parse", "HEAD")


def feature(tmp_path, files, files_main=None):
    root = mkrepo(tmp_path, files_main)
    git(root, "checkout", "-q", "-b", "feat")
    sha = commit(root, files)
    git(root, "push", "-q", "origin", "feat")
    return root, sha


def statuses(root, sha, **ctx):
    p = Path(root).parent / "gh.json"
    f = json.loads(p.read_text())
    f["statuses"][sha] = [{"context": f"regula/{ {'revisor': 'review', 'homologador': 'acceptance'}[k]}", "state": v} for k, v in ctx.items()]
    p.write_text(json.dumps(f))


class Run:
    def __init__(self, root):
        self.root, self.calls = root, []

    def __call__(self, command, timeout):
        self.calls.append(command)
        r = subprocess.run(command, shell=True, cwd=self.root, env=_env(self.root), capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode, r.stdout


def found(root, agent_dir=".nyra", files=None):
    return project.Project(str(root), agent_dir, files or {}, False)


def pr(root, command="gh pr create --fill", **kw):
    run = Run(root)
    msg = gate.check("pr", command, run, found(root, **kw))
    assert len(run.calls) == 1
    return msg


CODE = {"internal/x.go": "package x\n"}


def test_ponta_com_revisor_e_homologador_success_libera(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    assert pr(root) is None


def test_sem_revisor_bloqueia_citando_status_e_sha_curto(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, homologador="success")
    msg = pr(root)
    assert msg and "regula/review" in msg and sha[:7] in msg and not msg.startswith(INFRA)


def test_revisor_failure_bloqueia(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="failure", homologador="success")
    msg = pr(root)
    assert msg and "regula/review" in msg and sha[:7] in msg


def test_sem_homologador_bloqueia_e_nao_cita_revisor_ok(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg and sha[:7] in msg


def test_homologador_failure_bloqueia(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="failure")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_status_so_no_commit_anterior_bloqueia(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    new = commit(root, {"internal/y.go": "package y\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg and new[:7] in msg


def test_diff_so_docs_libera_sem_status(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "notes.rst": "n\n", "docs/guia.md": "g\n"})
    assert pr(root) is None


def test_diff_so_requirements_txt_exige_revisor(tmp_path):
    root, _ = feature(tmp_path, {"requirements.txt": "x==1\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_diff_so_codigo_dentro_de_docs_exige_revisor(tmp_path):
    root, _ = feature(tmp_path, {"docs/x.py": "x = 1\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_diff_so_markdown_e_rst_libera_sem_status(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "docs/guia.md": "g\n", "docs/ref.rst": "r\n"})
    assert pr(root) is None


def test_docs_mais_codigo_exige_status(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "internal/x.go": "package x\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_gate_glob_sem_match_dispensa_homologador_mas_exige_revisor(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {".nyra/homologacao.md": "# H\ngate: cmd/** deploy/**\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "h")
    sha = git(root, "rev-parse", "HEAD")
    statuses(root, sha, revisor="success")
    assert pr(root) is None
    statuses(root, sha)
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_gate_glob_com_match_exige_homologador(tmp_path):
    root, _ = feature(tmp_path, {"cmd/main.go": "package main\n", ".nyra/homologacao.md": "gate: cmd/** deploy/**\n"})
    sha = git(root, "rev-parse", "HEAD")
    statuses(root, sha, revisor="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg and "regula/review" not in msg


def test_sem_linha_gate_com_codigo_exige_homologador(tmp_path):
    root, _ = feature(tmp_path, {**CODE, ".nyra/homologacao.md": "# so notas\n"})
    sha = git(root, "rev-parse", "HEAD")
    statuses(root, sha, revisor="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_sem_arquivo_de_homologacao_com_codigo_exige_homologador(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_pr_merge_usa_headrefoid_e_base_do_gh_nao_a_branch_local(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    git(root, "checkout", "-q", "main")
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d["pr"]["5"] = {"headRefOid": sha, "baseRefName": "main"}
    f.write_text(json.dumps(d))
    assert pr(root, "gh pr merge 5 --squash") is None
    d["statuses"][sha] = [{"context": "regula/review", "state": "success"}]
    f.write_text(json.dumps(d))
    msg = pr(root, "gh pr merge 5 --squash")
    assert msg and "regula/acceptance" in msg and sha[:7] in msg


def test_runner_com_exit_diferente_de_zero_bloqueia_com_prefixo_de_infra(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = gate.check("pr", "gh pr create", lambda c, t: (1, "REGULA-GATE {}"), found(root))
    assert msg and msg.startswith(INFRA)


def test_saida_sem_linha_nyra_gate_bloqueia_com_prefixo_de_infra(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = gate.check("pr", "gh pr create", lambda c, t: (0, "lixo\n"), found(root))
    assert msg and msg.startswith(INFRA)


def test_linha_nyra_gate_com_json_invalido_bloqueia_com_prefixo_de_infra(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = gate.check("pr", "gh pr create", lambda c, t: (0, "REGULA-GATE {nao json\n"), found(root))
    assert msg and msg.startswith(INFRA)


def test_kind_pr():
    assert gate.kind("gh pr create --fill") == "pr"
    assert gate.kind("cd x && gh pr merge 3 --squash") == "pr"


def test_kind_nao_pr():
    assert gate.kind("gh pr view 3") is None
    assert gate.kind('echo "gh pr merge"') is None
    assert gate.kind("git log") is None


def test_kind_status():
    cmd = "gh api -X POST repos/a/b/statuses/s -f context=regula/review -f state=success"
    assert gate.kind(cmd) == "status"


def test_kind_commit_e_push():
    assert gate.kind("git commit -m x") == "commit"
    assert gate.kind("git -C r commit") == "commit"
    assert gate.kind("git hermes-commit -m x") == "commit"
    assert gate.kind("git push origin b") == "push"


def test_status_de_revisor_ou_homologador_e_bloqueado(tmp_path):
    root = mkrepo(tmp_path)
    for ctx in ("regula/review", "regula/acceptance"):
        cmd = f"gh api -X POST repos/a/b/statuses/s -f state=success -f context={ctx}"
        msg = gate.check("status", cmd, Run(root), found(root))
        assert msg and "only the reviewer and the acceptance tester sign" in msg


def test_status_de_outro_contexto_libera(tmp_path):
    root = mkrepo(tmp_path)
    cmd = "gh api -X POST repos/a/b/statuses/s -f state=success -f context=ci/build"
    assert gate.check("status", cmd, Run(root), found(root)) is None


def test_kind_pr_com_repo_antes_ou_depois_de_pr():
    for cmd in ("gh -R o/r pr merge 3", "gh --repo o/r pr create", "gh pr --repo o/r merge 3"):
        assert gate.kind(cmd) == "pr", cmd


def test_kinds_dentro_de_if_chaves_negacao_e_for():
    assert "push" in gate.kinds("if true; then git push; fi")
    assert "push" in gate.kinds("{ git push; }")
    assert "push" in gate.kinds("! git push")
    assert "commit" in gate.kinds("for x in a; do git commit -m x; done")


def test_kinds_dentro_de_shell_c_e_eval():
    assert "pr" in gate.kinds('bash -c "gh pr create"')
    assert "push" in gate.kinds("sh -c 'git push'")
    assert "commit" in gate.kinds('bash -lc "git commit -m x"')
    assert "pr" in gate.kinds("eval gh pr merge 1")


def test_kinds_texto_citado_e_leitura_continuam_none():
    for cmd in ('echo "gh pr merge"', 'grep "git push" f', "gh pr view 3", "git log"):
        assert gate.kind(cmd) is None, cmd


def test_status_via_input_com_contexto_desconhecido_bloqueia(tmp_path):
    root = mkrepo(tmp_path)
    cmd = "gh api repos/o/r/statuses/abc --input f.json"
    msg = gate.check("status", cmd, Run(root), found(root))
    assert msg and "only the reviewer and the acceptance tester sign" in msg


def test_status_com_contexto_literal_de_outro_nome_libera(tmp_path):
    root = mkrepo(tmp_path)
    cmd = "gh api repos/o/r/statuses/abc -f context=ci/build -f state=success"
    assert gate.check("status", cmd, Run(root), found(root)) is None
    assert gate.kind(cmd) == "status"


def test_pr_merge_com_R_repassa_repo_ao_pr_view_e_ao_api(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    git(root, "checkout", "-q", "main")
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d["pr"]["5"] = {"headRefOid": sha, "baseRefName": "main"}
    f.write_text(json.dumps(d))
    assert pr(root, "gh pr merge -R o/r 5 --squash") is None
    calls = [json.loads(l) for l in (tmp_path / "gh.log").read_text().splitlines()]

    def has_repo(c):
        return any(c[i:i + 2] in (["--repo", "o/r"], ["-R", "o/r"]) for i in range(len(c)))

    assert [c for c in calls if c[0] == "pr" and not has_repo(c)] == []
    # `gh api` não aceita -R: o repo vai em -f o=/n=
    assert _repos_consultados(tmp_path) == {("o", "r")}
    assert any(c[0] == "pr" for c in calls)


def test_status_com_contexto_de_variavel_ou_crase_bloqueia_sem_runner():
    for cmd in ('gh api repos/o/r/statuses/abc -f context="$C" -f state=success',
                "gh api repos/o/r/statuses/abc -f context=`cat f` -f state=success"):
        msg = gate.check("status", cmd, None, None)
        assert msg and "only the reviewer and the acceptance tester sign" in msg, cmd


def test_gh_api_de_leitura_nao_bloqueia():
    for cmd in ("gh api repos/o/r/statuses/abc", "gh api repos/o/r/commits/abc/status"):
        assert "status" not in gate.kinds(cmd), cmd


def test_gh_api_de_escrita_em_statuses_e_status():
    for flag in ("-X POST", "--method POST", "-f a=b", "-F a=b", "--field a=b", "--raw-field a=b", "--input f.json"):
        assert "status" in gate.kinds(f"gh api {flag} repos/o/r/statuses/abc"), flag


def test_kinds_acha_o_comando_atras_de_wrappers():
    for cmd in ("sudo -u x bash -c \"git push\"", "timeout 60 git push", "timeout -s KILL 5 git push",
                "nice git push", "nice -n 5 git push", "xargs -n1 git push", "env -i A=1 git push"):
        assert "push" in gate.kinds(cmd), cmd


def _graphql_calls(tmp_path):
    calls = [json.loads(l) for l in (tmp_path / "gh.log").read_text().splitlines()]
    return [c for c in calls if c[:2] == ["api", "graphql"]]


def _repos_consultados(tmp_path):
    return {(next(t[2:] for t in c if t.startswith("o=")), next(t[2:] for t in c if t.startswith("n=")))
            for c in _graphql_calls(tmp_path)}


def _fixture(tmp_path, **kv):
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d.update(kv)
    f.write_text(json.dumps(d))


def test_pr_create_com_head_de_fork_consulta_status_no_repo_do_fork(tmp_path):
    for i, head in enumerate(("--head jerbao:x", "--head=jerbao:x")):
        d = tmp_path / str(i)
        d.mkdir()
        root, sha = feature(d, CODE)
        cmd = f"gh pr create -R Up/repo {head} --fill"
        assert "missing" in pr(root, cmd)
        statuses(root, sha, revisor="success", homologador="success")
        assert pr(root, cmd) is None
        assert _repos_consultados(d) == {("jerbao", "repo")}


def test_pr_create_com_head_sem_dono_continua_em_repos_do_upstream(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    assert pr(root, "gh pr create -R Up/repo --head x --fill") is None
    assert _repos_consultados(tmp_path) == {("Up", "repo")}


def herdado(tmp_path, antes, depois, tip=None, **ancestral):
    """Ancestral com verdicts (default: os dois success) e uma ponta que só tem `depois`."""
    root, old = feature(tmp_path, antes)
    statuses(root, old, **(ancestral or {"revisor": "success", "homologador": "success"}))
    tip_sha = commit(root, depois)
    if tip:
        statuses(root, tip_sha, **tip)
    return root, old, tip_sha


def test_py_so_formatacao_herda(tmp_path):
    root, *_ = herdado(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [\n    1,\n    2,\n]\n"})
    assert pr(root) is None


def test_py_com_logica_diferente_bloqueia(tmp_path):
    root, old, tip = herdado(tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 2\n"})
    msg = pr(root)
    assert msg and "do not carry over" in msg and old[:7] in msg and tip[:7] in msg


def test_comentario_shortcut_novo_bloqueia(tmp_path):
    root, *_ = herdado(tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 1  # " + "shortcut: sem cache, medir antes\n"})
    msg = pr(root)
    assert msg and "shortcut" in msg and "do not carry over" not in msg


def test_yaml_true_virando_on_bloqueia(tmp_path):
    root, *_ = herdado(tmp_path, {"c.yaml": "k: true\n"}, {"c.yaml": "k: on\n"})
    msg = pr(root)
    assert msg and "do not carry over" in msg


def test_yaml_so_reformata_herda(tmp_path):
    root, *_ = herdado(tmp_path, {"c.yaml": "k: [1, 2]\nz: a\n"}, {"c.yaml": "k:\n  - 1\n  - 2\nz:   a\n"})
    assert pr(root) is None


def test_python3_do_host_sem_pyyaml_bloqueia_herdado_em_yaml(tmp_path):
    root, *_ = herdado(tmp_path, {"c.yaml": "k: [1, 2]\n"}, {"c.yaml": "k:\n  - 1\n  - 2\n"})
    assert pr(root) is None  # com yaml o mesmo par herda: só o python3 muda abaixo
    py = tmp_path / "bin" / "python3"
    py.write_text(f'#!/bin/sh\nexec {sys.executable} -S "$@"\n')  # -S: sem site-packages, logo sem yaml
    py.chmod(0o755)
    assert subprocess.run([str(py), "-c", "import yaml"], capture_output=True, env=_env(root)).returncode != 0
    msg = pr(root)
    assert msg and "do not carry over" in msg and "c.yaml (ModuleNotFoundError)" in msg, msg


def test_json_1_virando_1_ponto_0_bloqueia(tmp_path):
    root, *_ = herdado(tmp_path, {"c.json": '{"n": 1}\n'}, {"c.json": '{"n": 1.0}\n'})
    msg = pr(root)
    assert msg and "do not carry over" in msg


def test_json_reindentado_herda(tmp_path):
    root, *_ = herdado(tmp_path, {"c.json": '{"a":1,"b":[1,2]}\n'}, {"c.json": '{\n  "a": 1,\n  "b": [\n    1,\n    2\n  ]\n}\n'})
    assert pr(root) is None


def test_js_sem_leitor_bloqueia_mesmo_sem_mudar_o_sentido(tmp_path):
    root, *_ = herdado(tmp_path, {"a.js": "var x = 1;\n"}, {"a.js": "var x = 1;  \n"})
    msg = pr(root)
    assert msg and "do not carry over" in msg


def test_failure_na_ponta_com_ancestral_verde_bloqueia(tmp_path):
    root, _, tip = herdado(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"}, tip={"revisor": "failure"})
    msg = pr(root)
    assert msg and "regula/review (failure)" in msg and tip[:7] in msg


def test_ancestral_so_com_review_nao_cobre_acceptance(tmp_path):
    root, *_ = herdado(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"}, revisor="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_ancestral_a_mais_de_20_commits_nao_e_achado(tmp_path):
    root, _, _ = herdado(tmp_path, {"a.py": "x = 1\n"}, {"n0.md": "0\n"})
    for i in range(1, 22):
        commit(root, {f"n{i}.md": f"{i}\n"})
    msg = pr(root)
    assert msg and "regula/review (missing)" in msg and "do not carry over" not in msg


def test_so_md_junto_com_py_formatado_herda(tmp_path):
    root, *_ = herdado(tmp_path, {"a.py": "x = [1,2]\n", "R.md": "a\n"}, {"a.py": "x = [1, 2]\n", "R.md": "b\n"})
    assert pr(root) is None


def test_go_e_rs_so_formatacao_herdam(tmp_path):
    for i, (tool, nome, a, b) in enumerate([("gofmt", "a.go", "package x\nvar v = []int{1,2}\n", "package x\n\nvar v = []int{1, 2}\n"),
                                            ("rustfmt", "a.rs", "fn f(){let x=1;}\n", "fn f() {\n    let x = 1;\n}\n")]):
        if not shutil.which(tool):
            pytest.skip(f"{tool} ausente")
        d = tmp_path / str(i)
        d.mkdir()
        root, *_ = herdado(d, {nome: a}, {nome: b})
        assert pr(root) is None, nome


def bloqueia(tmp_path, antes, depois, *motivo):
    root, *_ = herdado(tmp_path, antes, depois)
    msg = pr(root)
    assert msg and "do not carry over" in msg and all(m in msg for m in motivo), msg


def test_yaml_tag_resolvida_diferente_bloqueia(tmp_path):
    for i, (a, b) in enumerate([("v: 1.10\n", 'v: "1.10"\n'), ("k: on\n", 'k: "on"\n'), ("v: !!str 1\n", "v: 1\n")]):
        d = tmp_path / str(i)
        d.mkdir()
        bloqueia(d, {"c.yaml": a}, {"c.yaml": b}, "c.yaml (content)")


def test_yaml_ancora_e_fluxo_para_bloco_herda(tmp_path):
    root, *_ = herdado(tmp_path, {"c.yaml": "a: &x [1, 2]\nb: *x\n"}, {"c.yaml": "a: &x\n  - 1\n  - 2\nb: *x\n"})
    assert pr(root) is None


def test_chmod_x_sem_mudar_conteudo_bloqueia(tmp_path):
    root, old = feature(tmp_path, {"a.py": "x = 1\n"})
    statuses(root, old, revisor="success", homologador="success")
    git(root, "update-index", "--chmod=+x", "a.py")
    git(root, "commit", "-qm", "chmod")
    msg = pr(root)
    assert msg and "a.py (mode or file type)" in msg


def test_py_comentarios_novos_e_shebang_trocado_bloqueiam(tmp_path):
    casos = [("x = 1\n", "x = 1  # type: ignore\n"), ("x = 1\n", "x = 1  # noqa\n"),
             ("#!/usr/bin/env python3\nx = 1\n", "#!/usr/bin/env python\nx = 1\n")]
    for i, (a, b) in enumerate(casos):
        d = tmp_path / str(i)
        d.mkdir()
        bloqueia(d, {"a.py": a}, {"a.py": b}, "a.py (content)")


def test_py_so_espaco_antes_do_comentario_herda(tmp_path):
    root, *_ = herdado(tmp_path, {"a.py": "x = 1 #c\n"}, {"a.py": "x = 1  # c\n"})
    assert pr(root) is None


def test_xml_texto_com_espacos_bloqueia_e_indentacao_herda(tmp_path):
    bloqueia(tmp_path, {"a.xml": "<a> x </a>\n"}, {"a.xml": "<a>x</a>\n"}, "a.xml (content)")
    d = tmp_path / "ok"
    d.mkdir()
    root, *_ = herdado(d, {"a.xml": "<a><b/></a>\n"}, {"a.xml": "<a>\n  <b/>\n</a>\n"})
    assert pr(root) is None


def test_mensagem_cita_arquivo_e_motivo_sem_leitor(tmp_path):
    bloqueia(tmp_path, {"x.js": "var a;\n"}, {"x.js": "var b;\n"}, "x.js (no layout-only check for this file type)")


def test_dois_ancestrais_herda_do_mais_recente(tmp_path):
    root, old = feature(tmp_path, {"a.py": "x = 1\n"})
    statuses(root, old, revisor="success", homologador="success")
    mid = commit(root, {"a.py": "x = 2\n"})
    statuses(root, mid, revisor="success", homologador="success")
    commit(root, {"a.py": "x   =   2\n"})
    assert pr(root) is None


def test_toml_ini_pyi_formato_herda_e_mudanca_bloqueia(tmp_path):
    pares = [("c.toml", 'a = [1,2]\n', 'a = [ 1, 2 ]\n', 'a = [1,3]\n'),
             ("c.ini", "[s]\nk=1\n", "[s]\nk = 1\n", "[s]\nk = 2\n"),
             ("t.pyi", "def f(a:int)->int: ...\n", "def f(a: int) -> int: ...\n", "def f(a: str) -> int: ...\n")]
    for i, (nome, a, igual, outro) in enumerate(pares):
        d = tmp_path / f"i{i}"
        d.mkdir()
        root, *_ = herdado(d, {nome: a}, {nome: igual})
        assert pr(root) is None, nome
        d = tmp_path / f"b{i}"
        d.mkdir()
        bloqueia(d, {nome: a}, {nome: outro}, f"{nome} (content)")


def test_uma_unica_chamada_graphql_mesmo_com_20_ancestrais(tmp_path):
    root, _, _ = herdado(tmp_path, {"a.py": "x = 1\n"}, {"n0.md": "0\n"})
    for i in range(1, 25):
        commit(root, {f"n{i}.md": f"{i}\n"})
    pr(root)
    calls = _graphql_calls(tmp_path)
    assert len(calls) == 1
    q = next(t for t in calls[0] if t.startswith("query="))
    assert q.count("object(oid:") == 20 and "c19:object" in q and "c20:object" not in q
    assert len((tmp_path / "gh.log").read_text().splitlines()) == 1


def test_sem_placeholder_o_repo_vai_com_F_e_com_R_vai_com_f(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    assert pr(root) is None
    c = _graphql_calls(tmp_path)[0]
    assert ["-F", "o={owner}", "-F", "n={repo}"] == [c[i] for i in (c.index("o={owner}") - 1, c.index("o={owner}"), c.index("n={repo}") - 1, c.index("n={repo}"))]


def test_resposta_com_errors_e_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    _fixture(tmp_path, graphql_reply={"data": {"repository": None}, "errors": [{"message": "Could not resolve"}]}, graphql_exit=1)
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_repository_null_sem_errors_e_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    _fixture(tmp_path, graphql_reply={"data": {"repository": None}})
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_errors_com_repository_preenchido_ainda_e_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    ok = {"status": {"contexts": [{"context": "regula/review", "state": "SUCCESS"}, {"context": "regula/acceptance", "state": "SUCCESS"}]}}
    _fixture(tmp_path, graphql_reply={"data": {"repository": {"c0": ok}}, "errors": [{"message": "partial"}]})
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_ponta_ausente_no_repo_c0_null_e_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    _fixture(tmp_path, absent=[sha])
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_estado_em_maiusculas_da_api_libera(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, revisor="success", homologador="success")
    assert pr(root) is None
    ok = {"status": {"contexts": [{"context": "regula/review", "state": "SUCCESS"}, {"context": "regula/acceptance", "state": "SUCCESS"}]}}
    _fixture(tmp_path, graphql_reply={"data": {"repository": {"c0": ok}}})
    assert pr(root) is None


def test_estado_pending_na_ponta_nao_herda(tmp_path):
    root, _, tip = herdado(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"}, tip={"revisor": "pending"})
    msg = pr(root)
    assert msg and "regula/review (pending)" in msg and tip[:7] in msg


def test_ancestral_null_e_sem_status_nao_quebram_e_bloqueiam(tmp_path):
    root, old, tip = herdado(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"})
    _fixture(tmp_path, absent=[old])
    msg = pr(root)
    assert msg and "regula/review (missing)" in msg and "do not carry over" not in msg
