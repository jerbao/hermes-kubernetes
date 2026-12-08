"""regula: pre_tool_call pede ao usuario antes de criar ou publicar um repositorio (_publication)."""

import pytest

from test_gate import pre, setup
from test_hooks import hooks  # noqa: F401  (fixture)

PUBLICA = [
    "gh repo create x --private",
    "gh repo create org/x --public --source=. --push",
    "gh repo fork a/b --clone",
    "gh repo edit a/b --visibility public",
    "gh repo edit a/b --visibility=public --accept-visibility-change-consequences",
    "gh api user/repos -f name=x",
    "gh api /user/repos --method POST -f name=x",
    "gh api -X POST orgs/acme/repos -f name=x",
    "gh api repos/a/b/forks -X POST",
    "gh api repos/a/template/generate -F name=x",
    "gh api repos/a/b -X PATCH -F private=false",
    "gh api repos/a/b -X PATCH -f visibility=public",
    "gh api repos/a/b -fvisibility=public -X PATCH",
    "gh api graphql --input q.json",
    "xargs -n1 gh repo create",
    "xargs gh repo create",
    "gh api repos/a/b -X DELETE",
    "sudo -- gh repo create x",
    "env -a x gh repo create y --public",
    "xargs --replace gh repo create y",
    "xargs --eof gh repo create y",
    "sudo -u gh repo create x",
    "sudo echo gh repo create",
]

# None = a mensagem termina no proprio comando (shlex.join o mantem igual)
NORMALIZA = [
    ("gh api graphql -f query='mutation{createRepository(input:{name:\"x\"}){repository{id}}}'", None),
    ("gh api graphql -f query='mutation{updateRepository(input:{repositoryId:\"i\",visibility:PUBLIC}){clientMutationId}}'", None),
    ("gh -R a/b repo edit --visibility public", None),
    ("gh -Ra/b repo edit --visibility public", None),
    ("gh api graphql -f query='mutation{updateRepository(input:{repositoryId:\"i\",description:\"d\"}){clientMutationId}}'", None),
    ("gh --repo a/b repo edit --visibility=public", None),
    ("/usr/bin/gh repo create x", None),
    ("sh -c 'gh repo create x'", "gh repo create x"),
    ('bash -c "gh repo create x"', "gh repo create x"),
    ("gh api -XPATCH repos/a/b -f 'visibility'=public", "gh api -XPATCH repos/a/b -f visibility=public"),
    ("gh api repos/a/b/transfer -f new_owner=org", None),
    ("gh repo rename novo -R a/b", None),
    ("timeout 30 gh repo create x", None),
    ("env gh repo create x", None),
    ("sudo gh repo create x", None),
    ("env GH_TOKEN=x gh repo create x", None),
    ("sudo -u nyra gh repo create x", None),
    ("sudo -E env A=1 gh repo create x", None),
    ("bash -lc 'gh repo create x'", "gh repo create x"),
    ("eval 'gh repo create x'", "gh repo create x"),
    ("sudo bash -c 'gh repo create x'", "gh repo create x"),
    ("sudo eval 'gh repo create x'", "gh repo create x"),
    ("gh api graphql -F query=@m.graphql", None),
    ("gh api repos/a/b -X PATCH --input b.json", None),
    ("gh api repos/a/b --field=private=false", None),
    ("env -S 'gh repo create x'", None),
    ('env --split-string="gh repo create x --public"', None),
    ('env --split-string "gh repo create x"', None),
]

LEITURA = [
    "gh repo view a/b",
    "gh repo list",
    "gh repo edit a/b --description x",
    "gh api user/repos --paginate",
    "gh api repos/a/b/forks",
    "gh api orgs/acme/repos",
    "rg 'gh repo fork'",
    "gh api repos/a/b/issues -f title='private key leak'",
    "gh api repos/a/b/issues/1/comments -f body=visibility",
    "gh api -X DELETE repos/a/b/issues/1/labels/private",
    "gh api --method PUT repos/a/b/topics -f names[]=private",
    "gh api graphql -f query='{repository(owner:\"a\",name:\"b\"){visibility}}'",
    "env FOO=1 ls",
    "sudo ls",
    "sudo -u nyra cat /x/gh",
    "gh api repos/a/b/issues -X POST --input i.json",
    "gh api repos/a/b -X PATCH -f description=x",
    "gh issue list --search 'visibility=public'",
    "gh api graphql -f query='{viewer{login}}'",
    "gh api repos/a/b/pulls -f title=x -f head=y -f base=main",
    "ls repos",
]


def aprova(out, trecho):
    assert out["action"] == "approve" and "rule_key" not in out
    assert out["message"] == f"Creating or publishing a repository needs the user: {trecho}"


@pytest.mark.parametrize("cmd", PUBLICA)
def test_cada_forma_de_criar_ou_publicar_pede_ao_usuario(hooks, cmd):
    setup(hooks)
    aprova(pre(hooks, "terminal", command=cmd), cmd)


@pytest.mark.parametrize("sep", [" && ", "; ", " | ", "\n"])
def test_comando_encadeado_traz_so_o_trecho_do_gh(hooks, sep):
    setup(hooks)
    aprova(pre(hooks, "terminal", command=f"cd /r{sep}gh repo create x --private"), "gh repo create x --private")


@pytest.mark.parametrize("cmd", LEITURA)
def test_leituras_passam_sem_approve(hooks, cmd):
    setup(hooks)
    assert pre(hooks, "terminal", command=cmd) is None


def test_execute_code_com_o_mesmo_texto_nao_e_tratado_aqui(hooks):
    setup(hooks)
    assert pre(hooks, "execute_code", code="import subprocess; subprocess.run('gh repo create x --private')") is None
    assert hooks._publication("execute_code", {"command": "gh repo create x"}) is None


def test_hook_de_projeto_que_bloqueia_vence_o_approve(hooks, monkeypatch):
    setup(hooks)
    block = {"action": "block", "message": "hook: no"}
    monkeypatch.setattr(hooks, "_hooks", lambda *a, **k: block)
    assert pre(hooks, "terminal", command="gh repo create x") == block


def test_hook_de_projeto_que_nao_bloqueia_deixa_o_approve(hooks, monkeypatch):
    setup(hooks)
    monkeypatch.setattr(hooks, "_hooks", lambda *a, **k: None)
    aprova(pre(hooks, "terminal", command="gh repo create x"), "gh repo create x")


def test_vale_sem_regras_de_projeto_carregadas(hooks):
    hooks.state.cwd = None
    assert not hooks._CACHE
    aprova(pre(hooks, "terminal", command="cd /r && gh repo fork a/b"), "gh repo fork a/b")
    assert pre(hooks, "terminal", command="gh repo view a/b") is None


@pytest.mark.parametrize("cmd,trecho", NORMALIZA)
def test_formas_disfarcadas_pedem_ao_usuario_com_o_comando_normalizado(hooks, cmd, trecho):
    setup(hooks)
    out = pre(hooks, "terminal", command=cmd)
    assert out["action"] == "approve" and "rule_key" not in out
    assert out["message"].startswith("Creating or publishing a repository needs the user: ")
    assert out["message"].endswith(trecho or hooks.shlex.join(hooks.shlex.split(cmd)))


def test_regra_deny_do_projeto_vence_o_approve(hooks):
    import json

    import project

    setup(hooks)
    cfg = {"permissions": {"deny": ["Bash(gh repo create:*)"]}}
    hooks._CACHE["/repo"] = ("", project.Project("/repo", ".claude", {".claude/settings.json": json.dumps(cfg)}, False))
    out = pre(hooks, "terminal", command="gh repo create x")
    assert out["action"] == "block" and "gh repo create" in out["message"]
    assert pre(hooks, "terminal", command="gh repo fork a/b")["action"] == "approve"


def test_modo_off_ainda_pede_ao_usuario_e_nao_mexe_no_resto(hooks, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "regula").mkdir()
    (tmp_path / "regula" / "OFF").write_text("")
    setup(hooks)
    assert hooks.mode() == "off"
    aprova(pre(hooks, "terminal", command="gh repo create x"), "gh repo create x")
    assert pre(hooks, "terminal", command="ls") is None


def test_mensagem_de_commit_que_cita_o_gh_nao_e_publicacao(hooks):
    # direto em _publication: `git commit` passa pelo portao de PR (gate.py), que precisa de terminal simulado
    assert hooks._publication("terminal", {"command": "git commit -m 'doc: gh repo create x'"}) is None
