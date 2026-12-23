"""Regressions of the review backlog: publication, cache, gate, context and the brainstorm server."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import context
import gate
import project
import pytest

from test_context import proj
from test_gate import pre, setup
from test_gate_pr import Run, feature, found
from test_hooks import call, hooks, make_repo  # noqa: F401  (fixture)

SERVER = Path(__file__).resolve().parents[1] / "skills/brainstorming/scripts/server.cjs"


@pytest.mark.parametrize(
    "tool,args",
    [
        ("terminal", {"command": "gh repo delete o/r --yes"}),
        ("process_manage", {"action": "write", "data": "gh repo create x"}),
        ("process_manage", {"action": "submit", "data": "gh repo delete o/r --yes"}),
    ],
)
def test_repo_command_asks_the_user(hooks, tool, args):  # noqa: F811
    setup(hooks)
    out = pre(hooks, tool, **args)
    assert out and out["action"] == "approve", out
    assert "needs the user: gh repo" in out["message"]


@pytest.mark.parametrize("doc", ["docs/index.md", "docs/status.md"])
def test_cache_is_reloaded_when_a_project_doc_changes(tmp_path, hooks, doc):  # noqa: F811
    root = str(make_repo(tmp_path, {"AGENTS.md": "A", doc: "old"}))
    run = Run(root)
    first = hooks._load(run, root)
    assert hooks._load(run, root) is first
    path = Path(root) / doc
    path.write_text("new text")
    later = time.time() + 60
    os.utime(path, (later, later))
    assert hooks._load(run, root) is not first


def test_sent_keeps_a_digest_and_session_end_forgets_the_session(tmp_path, hooks):  # noqa: F811
    hooks.state.cwd = str(make_repo(tmp_path, {"AGENTS.md": "RULES-A"}))
    call(hooks, "s1")
    call(hooks, "s2")
    assert "RULES-A" not in hooks._SENT["s1"] and len(hooks._SENT["s1"]) == 64
    hooks._TOUCHED.update({("s1", "/r"): {"a"}, ("s2", "/r"): {"b"}})
    hooks.on_session_finalize(session_id="s1", task_id="t")
    assert set(hooks._SENT) == {"s2"} and set(hooks._TOUCHED) == {("s2", "/r")}


@pytest.mark.parametrize(
    "command,kind",
    [("/usr/bin/gh pr merge 1", "pr"), ("/usr/bin/git push", "push")],
)
def test_full_path_to_the_program_is_gated(command, kind):
    assert gate.kinds(command) == [kind]


@pytest.mark.parametrize("method", ["-X PUT", "-XPUT", "--method=PUT", "-X=PUT"])
def test_api_merge_is_a_merge_of_that_pr(method):
    command = f"gh api {method} repos/o/r/pulls/1/merge"
    assert gate.kinds(command) == ["pr"]
    got = gate._pr_args(command)
    assert (got["merge"], got["number"], got["repo"]) == (True, "1", "o/r")


def test_get_on_the_merge_path_is_not_gated():
    assert gate.kinds("gh api repos/o/r/pulls/1/merge") == []


def test_graphql_merge_is_refused(tmp_path):
    root, _ = feature(tmp_path, {"a.py": "x\n"})
    command = (
        "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'"
    )
    assert gate.kinds(command) == ["pr"]
    msg = gate.check("pr", command, Run(root), found(root))
    assert (
        msg
        and (
            "this API merge does not name a literal repo and PR; "
            "use `gh pr merge <number> -R <owner/repo>`"
        )
        in msg
    ), msg


def test_unreadable_settings_withhold_the_imports():
    files = {"AGENTS.md": "@a.md", ".claude/settings.json": "{not json"}
    out = context.build(proj(files, imports={"a.md": "IMPORTED-BODY"}), set())
    assert "IMPORTED-BODY" not in out


@pytest.mark.skipif(not shutil.which("node"), reason="node is missing")
def test_brainstorm_server_serves_dollar_patterns_unchanged(tmp_path):
    content = "<p>cost $$5, $& and $' stay</p>"
    (tmp_path / "content").mkdir()
    (tmp_path / "content" / "screen.html").write_text(content)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("BRAINSTORM_")}
    env.update(BRAINSTORM_DIR=str(tmp_path), BRAINSTORM_PORT=str(port), BRAINSTORM_TOKEN="t" * 32)
    server = subprocess.Popen(
        ["node", str(SERVER)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        cookie = {"Cookie": f"brainstorm-key-{port}={'t' * 32}"}
        request = urllib.request.Request(f"http://127.0.0.1:{port}/", headers=cookie)
        deadline = time.monotonic() + 15
        while True:
            try:
                page = urllib.request.urlopen(request, timeout=5).read().decode()
                break
            except ConnectionError:
                pass
            except urllib.error.URLError:
                if time.monotonic() > deadline:
                    raise
            time.sleep(0.1)
    finally:
        server.terminate()
        server.wait(10)
    assert content in page


def settings(*deny):
    return json.dumps({"permissions": {"deny": list(deny)}})


def ruled(hooks, files):
    setup(hooks)
    hooks._CACHE["/repo"] = ("", project.Project("/repo", ".claude", files, False))


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_broken_local_settings_keep_the_valid_deny(tmp_path, monkeypatch, hooks, mode):  # noqa: F811
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home" / "regula").mkdir(parents=True)
    if mode == "shadow":
        (tmp_path / "home" / "regula" / "SHADOW").write_text("")
    ruled(
        hooks,
        {
            ".claude/settings.json": settings("Read(.env)", "mcp__srv__drop"),
            ".claude/settings.local.json": "{broken",
        },
    )
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert pre(hooks, "mcp__srv__drop")["action"] == "block"
    assert pre(hooks, "mcp__srv__get") is None
    other = pre(hooks, "read_file", path="ok.txt")
    if mode == "shadow":  # shadow lifts load failures only
        assert other is None
    else:
        assert "project permissions could not be loaded" in other["message"], other
        assert "settings.local.json" in other["message"]


@pytest.mark.parametrize("action", ["write", "submit"])
def test_carriage_return_ends_a_typed_command(hooks, action):  # noqa: F811
    ruled(hooks, {".claude/settings.json": settings("Bash(rm:*)")})
    out = pre(hooks, "process_manage", action=action, data="echo a\rgh repo delete o/r --yes")
    assert out and out["action"] == "approve" and "gh repo delete" in out["message"], out
    out = pre(hooks, "process_manage", action=action, data="echo a\rrm -rf build")
    assert out and out["action"] == "block", out


# 2: gh api merges


@pytest.mark.parametrize(
    "command,repo",
    [
        ("gh api -iXPUT repos/o/r/pulls/7/merge", "o/r"),
        ("gh api --method=put repos/o/r/pulls/7/merge", "o/r"),
        ("gh --hostname github.com api -X PUT repos/o/r/pulls/7/merge", "o/r"),
        ("gh api -X PUT https://api.github.com/repos/o/r/pulls/7/merge", "o/r"),
        ("gh api -X PUT repos/{owner}/{repo}/pulls/7/merge", ""),
        ("gh api -X PUT -f note=/repos/x/y/pulls/9/merge repos/o/r/pulls/7/merge", "o/r"),
    ],
)
def test_api_merge_spellings_name_the_pr(command, repo):
    assert gate.kinds(command) == ["pr"]
    got = gate._pr_args(command)
    assert (got["merge"], got["repo"], got["number"]) == (True, repo, "7")


@pytest.mark.parametrize(
    "path",
    [
        "repos/o/r/pulls/$N/merge",
        "repos/$R/pulls/7/merge",
        "repos/other/{repo}/pulls/7/merge",
    ],
)
def test_api_merge_without_a_literal_target_is_refused(path):
    command = f"gh api -X PUT {path}"
    assert gate.kinds(command) == ["pr"]
    with pytest.raises(ValueError, match="does not name a literal repo and PR"):
        gate._pr_args(command)


@pytest.mark.parametrize(
    "command",
    [
        "gh api repos/o/r/issues/1/comments -f body='see repos/o/r/pulls/7/merge'",
        'gh api graphql -f query=\'mutation { addComment(input: {body: "mergePullRequest"}) '
        "{ clientMutationId } }'",
        'gh api graphql -f query=\'query { search(query: "mergePullRequest", type: ISSUE) '
        "{ issueCount } }'",
    ],
)
def test_text_that_mentions_a_merge_is_not_one(command):
    assert gate.kinds(command) == []


QUERY = "gh api graphql -f query="


@pytest.mark.parametrize(
    "command,merges",
    [
        ("gh -Ro/r pr merge 5", True),
        ("gh pr -Ro/r merge 5", True),
        ("gh -R o/r pr merge 5", True),
        ("gh -XPUT api repos/o/r/pulls/5/merge", True),
        ("gh api -X PUT repos/o/r/pulls/5/merge", True),
        (QUERY + "'mutation { mergePullRequest(input: {}) { clientMutationId } }'", True),
        (QUERY + "'query { a(b: \"mutation mergePullRequest\") { c } }'", False),
        (
            QUERY + '\'mutation { addComment(input: {body: """mergePullRequest"""}) { x } }\'',
            False,
        ),
    ],
)
def test_merge_detection_with_glued_flags_and_graphql_strings(command, merges):
    assert ("pr" in gate.kinds(command)) is merges


@pytest.mark.parametrize("command", ["gh -Ro/r pr merge 5", "gh pr merge 5 -Ro/r"])
def test_glued_repo_flag_names_the_repo(command):
    got = gate._pr_args(command)
    assert (got["repo"], got["number"]) == ("o/r", "5")


@pytest.mark.parametrize(
    "command",
    [
        "gh -Ro/r repo delete",
        "gh --hostname github.com repo delete o/r",
        "gh api -iXDELETE repos/o/r",
    ],
)
def test_repo_deletion_spellings_ask_the_user(hooks, command):  # noqa: F811
    setup(hooks)
    out = pre(hooks, "terminal", command=command)
    assert out and out["action"] == "approve", out
    assert "needs the user" in out["message"]


@pytest.mark.parametrize(
    "command",
    [
        'gh api -H "Accept: application/vnd.github+json" -X DELETE repos/o/r',
        "gh api -X DELETE https://api.github.com/repos/o/r",
        "gh api --jq .a/b -X DELETE repos/o/r",
        "gh repo --yes=true delete o/r",
        "gh api user/repos -if name=x",
    ],
)
def test_repo_changes_behind_other_options_ask_the_user(hooks, command):  # noqa: F811
    setup(hooks)
    out = pre(hooks, "terminal", command=command)
    assert out and out["action"] == "approve" and "needs the user" in out["message"], out


@pytest.mark.parametrize("command", ["gh repo view o/r", "gh api repos/o/r"])
def test_repo_reads_do_not_ask(hooks, command):  # noqa: F811
    setup(hooks)
    assert pre(hooks, "terminal", command=command) is None


@pytest.mark.parametrize(
    "command,repo",
    [
        ("gh pr -sd merge 5", ""),
        ("gh pr -t x merge 5", ""),
        ("gh pr --admin=true merge 5", ""),
        ("gh pr merge -t x 5", ""),
        ("gh pr merge 5 -dR o/r", "o/r"),
        ("gh pr merge 5 -dRo/r", "o/r"),
        ("gh pr merge -dR o/r 5", "o/r"),
        ("gh pr merge -s 5 -R o/r", "o/r"),
    ],
)
def test_merge_with_clustered_and_valued_flags(command, repo):
    assert gate.kinds(command) == ["pr"]
    got = gate._pr_args(command)
    assert (got["merge"], got["repo"], got["number"]) == (True, repo, "5")


@pytest.mark.parametrize(
    "command",
    [
        "gh -X GET api repos/o/r/pulls/5/merge -X PUT",
        "gh api -XPUT -fRef=x repos/o/r/pulls/5/merge",
    ],
)
def test_api_merge_with_repeated_and_glued_options(command):
    assert gate.kinds(command) == ["pr"]
    got = gate._pr_args(command)
    assert (got["merge"], got["repo"], got["number"]) == (True, "o/r", "5")


@pytest.mark.parametrize(
    "command",
    [
        "gh --method=GET api -X DELETE repos/o/r",
        "gh api -XDELETE -fRef=x repos/o/r",
        "gh api -XPOST -fRef=x user/repos",
        "glab api --output json -X POST projects/1/issues/1/notes -f body=x",
        "glab api --placeholder a=b -X POST projects/1/issues/1/notes -f body=x",
        "glab api --method POST --form body=x projects/1/issues/1/notes",
        "glab api projects/1/issues/1/notes --form body=x",
        "gh issue new -t x",
        "gh repo new o/r",
    ],
)
def test_publishing_behind_option_values_and_aliases_asks_the_user(hooks, command):  # noqa: F811
    setup(hooks)
    out = pre(hooks, "terminal", command=command)
    assert out and out["action"] == "approve" and "needs the user" in out["message"], out


@pytest.mark.parametrize(
    "command",
    [
        "glab api projects/1/issues/1/notes",
        "gh pr view 5 -R o/r",
        "gh release list -R o/r",
    ],
)
def test_forge_reads_do_not_ask(hooks, command):  # noqa: F811
    setup(hooks)
    assert pre(hooks, "terminal", command=command) is None


def test_pr_new_is_gated_like_pr_create():
    new, create = (f"gh pr {verb} -t x -b y" for verb in ("new", "create"))
    assert gate.kinds(new) == gate.kinds(create) == ["pr"]
    assert gate._pr_args(new) == gate._pr_args(create)


@pytest.mark.parametrize("flag", ["-Bmain", "-B main", "--base=main", "--base main", "-dB main"])
@pytest.mark.parametrize("verb", ["create", "new"])
def test_pr_create_reads_the_base_in_every_spelling(verb, flag):
    assert gate._pr_args(f"gh pr {verb} {flag} --fill")["base"] == "main"


@pytest.mark.parametrize(
    "command",
    [
        'gh api -X="" -X DELETE repos/o/r',
        'gh api -f="" -X DELETE repos/o/r',
        "glab -R g/x api -X POST projects/1/issues/1/notes -f body=x",
        "glab api -R g/x -X POST projects/1/issues/1/notes -f body=x",
        "glab api --repo g/x -X POST projects/1/issues/1/notes -f body=x",
    ],
)
def test_empty_values_and_repo_flags_still_ask_the_user(hooks, command):  # noqa: F811
    setup(hooks)
    out = pre(hooks, "terminal", command=command)
    assert out and out["action"] == "approve" and "needs the user" in out["message"], out


def test_pr_create_attachment_is_neither_number_nor_body():
    got = gate._pr_args("gh pr create --attach ./a.png -b y -B dev")
    assert (got["base"], got["body"], got["number"]) == ("dev", "y", "")
