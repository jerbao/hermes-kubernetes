"""regula: pre_tool_call asks the user before creating or publishing a repository (_publication)."""

import pytest

from test_gate import pre, setup
from test_hooks import hooks  # noqa: F401  (fixture)

PUBLISH = [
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
    "glab repo delete g/x --yes",
    "glab -R g/x repo delete --yes",
    "glab project delete g/x --yes",
    "glab repo create x",
    "glab repo new x",
    "glab repo fork g/x",
    "glab repo transfer g/x",
    "glab api -X DELETE projects/1",
    "glab api --method=DELETE projects/g%2Fx",
    "glab api -X DELETE projects/:fullpath",
    "glab api -X DELETE groups/7",
    "glab api -X DELETE https://gitlab.com/api/v4/projects/1",
    "glab api projects -f name=x",
    "glab api projects/user/3 -f name=x",
    "glab api -X POST projects/1/fork",
    "glab api -X PUT projects/1/transfer",
    "glab api -X PUT projects/1 -f visibility=public",
    "glab api -X PUT projects/1 --input b.json",
    "xargs glab repo delete",
    "gh repo delete o/r --yes",
    "gh repo new x",
]

# None = the message ends with the command itself (shlex.join keeps it unchanged)
NORMALIZE = [
    (
        "gh api graphql -f query='mutation{createRepository(input:{name:\"x\"}){repository{id}}}'",
        None,
    ),
    (
        "gh api graphql -f query='mutation{updateRepository(input:{repositoryId:\"i\",visibility:PUBLIC}){clientMutationId}}'",
        None,
    ),
    ("gh -R a/b repo edit --visibility public", None),
    ("gh -Ra/b repo edit --visibility public", None),
    (
        'gh api graphql -f query=\'mutation{updateRepository(input:{repositoryId:"i",description:"d"}){clientMutationId}}\'',
        None,
    ),
    ("gh --repo a/b repo edit --visibility=public", None),
    ("/usr/bin/gh repo create x", None),
    ("sh -c 'gh repo create x'", "gh repo create x"),
    ('bash -c "gh repo create x"', "gh repo create x"),
    (
        "gh api -XPATCH repos/a/b -f 'visibility'=public",
        "gh api -XPATCH repos/a/b -f visibility=public",
    ),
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
    ("glab api -X PUT 'projects/1?visibility=public'", None),
    ("gh api -X PATCH 'repos/o/r?private=false'", None),
    ("sudo bash -c 'glab repo delete g/x --yes'", "glab repo delete g/x --yes"),
]

READ_ONLY = [
    "gh repo view a/b",
    "gh repo list",
    "gh repo edit a/b --description x",
    "gh api user/repos --paginate",
    "gh api repos/a/b/forks",
    "gh api orgs/acme/repos",
    "rg 'gh repo fork'",
    "gh api -X DELETE repos/a/b/issues/1/labels/private",
    "gh api --method PUT repos/a/b/topics -f names[]=private",
    'gh api graphql -f query=\'{repository(owner:"a",name:"b"){visibility}}\'',
    "env FOO=1 ls",
    "sudo ls",
    "sudo -u nyra cat /x/gh",
    "gh api repos/a/b -X PATCH -f description=x",
    "gh issue list --search 'visibility=public'",
    "gh api graphql -f query='{viewer{login}}'",
    "gh api graphql -f query='{viewer{login,name}}'",
    'gh api graphql -f query="{viewer{login,name}}"',
    "gh api graphql -f query='{viewer{login}}' --jq '.data | {a,b}'",
    "ls repos",
    "glab repo view g/x",
    "glab repo list",
    "glab repo clone g/x",
    "glab repo update g/x --description y",
    "glab api projects",
    "glab api projects/1",
    "glab api 'projects?visibility=public'",
    "glab api -X GET projects -f visibility=public",
    "glab api groups/7/projects",
    "glab api -X PUT projects/1 -f description=y",
    "glab api -X DELETE projects/1/repository/branches/old",
    "glab mr create -t t",
    "gh project delete 1 --owner o",
]


UNREAD = "gh api graphql, with a query this check cannot read"


def assert_asks_user(out, snippet):
    assert out["action"] == "approve" and "rule_key" not in out
    assert (
        out["message"] == f"Creating, publishing or deleting a repository needs the user: {snippet}"
    )


@pytest.mark.parametrize("cmd", PUBLISH)
def test_every_way_to_create_or_publish_asks_the_user(hooks, cmd):
    setup(hooks)
    assert_asks_user(pre(hooks, "terminal", command=cmd), cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "gh api graphql -F query=$x@q.gql",
        "gh api graphql -F que${x}ry=@q.gql",
        "gh api graphql --in${x}put q.json",
        "gh api graphql -F query=${x:-${y}}@q.gql",
        "gh api graphql {-F,query=@q.gql}",
    ],
    ids=["value", "field-name", "flag", "nested-default", "brace-list"],
)
def test_query_file_behind_an_empty_expansion_asks_the_user(hooks, cmd):
    setup(hooks)
    assert_asks_user(pre(hooks, "terminal", command=cmd), UNREAD)


def test_unread_query_approval_does_not_repeat_the_command(hooks):
    setup(hooks)
    out = pre(hooks, "terminal", command="export T=secretvalue; gh api graphql -F query=$x@q.gql")
    assert_asks_user(out, UNREAD)
    assert "secretvalue" not in out["message"]


@pytest.mark.parametrize("sep", [" && ", "; ", " | ", "\n"])
def test_chained_command_reports_only_the_gh_segment(hooks, sep):
    setup(hooks)
    assert_asks_user(
        pre(hooks, "terminal", command=f"cd /r{sep}gh repo create x --private"),
        "gh repo create x --private",
    )


@pytest.mark.parametrize("cmd", READ_ONLY)
def test_reads_pass_without_approval(hooks, cmd):
    setup(hooks)
    assert pre(hooks, "terminal", command=cmd) is None


def test_execute_code_with_same_text_is_not_handled_here(hooks):
    setup(hooks)
    assert (
        pre(
            hooks,
            "execute_code",
            code="import subprocess; subprocess.run('gh repo create x --private')",
        )
        is None
    )
    assert hooks._publication("execute_code", {"command": "gh repo create x"}) is None


def test_blocking_project_hook_beats_approve(hooks, monkeypatch):
    setup(hooks)
    block = {"action": "block", "message": "hook: no"}
    monkeypatch.setattr(hooks, "_hooks", lambda *a, **k: block)
    assert pre(hooks, "terminal", command="gh repo create x") == block


def test_non_blocking_project_hook_leaves_approve(hooks, monkeypatch):
    setup(hooks)
    monkeypatch.setattr(hooks, "_hooks", lambda *a, **k: None)
    assert_asks_user(pre(hooks, "terminal", command="gh repo create x"), "gh repo create x")


def test_applies_without_project_rules_loaded(hooks):
    hooks.state.cwd = None
    assert not hooks._CACHE
    assert_asks_user(
        pre(hooks, "terminal", command="cd /r && gh repo fork a/b"), "gh repo fork a/b"
    )
    assert pre(hooks, "terminal", command="gh repo view a/b") is None


@pytest.mark.parametrize("cmd,snippet", NORMALIZE)
def test_disguised_forms_ask_the_user_with_normalized_command(hooks, cmd, snippet):
    setup(hooks)
    out = pre(hooks, "terminal", command=cmd)
    assert out["action"] == "approve" and "rule_key" not in out
    assert out["message"].startswith(
        "Creating, publishing or deleting a repository needs the user: "
    )
    assert out["message"].endswith(snippet or hooks.shlex.join(hooks.shlex.split(cmd)))


def test_project_deny_rule_beats_approve(hooks):
    import json

    import project

    setup(hooks)
    cfg = {"permissions": {"deny": ["Bash(gh repo create:*)"]}}
    hooks._CACHE["/repo"] = (
        "",
        project.Project("/repo", ".claude", {".claude/settings.json": json.dumps(cfg)}, False),
    )
    out = pre(hooks, "terminal", command="gh repo create x")
    assert out["action"] == "block" and "gh repo create" in out["message"]
    assert pre(hooks, "terminal", command="gh repo fork a/b")["action"] == "approve"


def test_off_mode_still_asks_the_user_and_leaves_the_rest_alone(hooks, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "regula").mkdir()
    (tmp_path / "regula" / "OFF").write_text("")
    setup(hooks)
    assert hooks.mode() == "off"
    assert_asks_user(pre(hooks, "terminal", command="gh repo create x"), "gh repo create x")
    assert pre(hooks, "terminal", command="ls") is None


@pytest.mark.parametrize(
    "message", ["doc: gh repo create x", "doc: gh api graphql -F query=@q.gql"]
)
def test_commit_message_quoting_gh_is_not_publication(hooks, message):
    # call _publication directly: `git commit` goes through the PR gate (gate.py), which needs a simulated terminal
    assert hooks._publication("terminal", {"command": f"git commit -m '{message}'"}) is None
