"""Regressions of the review backlog: publication, cache, gate, context and the brainstorm server."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import context
import gate
import project
import pytest

from test_context import proj
from test_gate import pre, setup
from test_gate_pr import CODE, Run, commit, feature, found, git, statuses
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
        ("gh pr merge 5 2>&1", ""),
        ("gh pr merge 5 -R o/r --squash 2>/dev/null", "o/r"),
        ("gh pr merge 5 >/tmp/out 2>&1", ""),
        ("gh pr merge https://github.com/o/r/pull/5 2>&1", "o/r"),
        ("gh pr merge 5 2>&1 | tail -5", ""),
        ("gh pr merge 5 &>/tmp/out && echo done", ""),
        ("(gh pr merge 5) >/tmp/out", ""),
        ('gh pr merge 5 --body "$(cat notes)"', ""),
        ('gh pr merge 5 --body "a > b (c)"', ""),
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


# merges and queries the gate cannot read from the command

UNREAD = ["-F query=@m.graphql", "--input q.json", "--input -"]


@pytest.mark.parametrize("as_list", [False, True], ids=["string", "list"])
@pytest.mark.parametrize("source", UNREAD)
def test_execute_code_with_an_unread_graphql_query_is_blocked(hooks, source, as_list):  # noqa: F811
    setup(hooks)
    command = f"gh api graphql {source}"
    out = pre(hooks, "execute_code", code=f"run({command.split() if as_list else command!r})")
    assert out and out["action"] == "block" and "query is in a file or stdin" in out["message"], out


def test_unread_graphql_query_in_text_that_does_not_parse_is_blocked(hooks):  # noqa: F811
    setup(hooks)
    command = 'gh api graphql -F query=@q.gql\necho "'
    out = pre(hooks, "execute_code", code=f"import os\nos.system({command!r})")
    assert out and out["action"] == "block" and "query is in a file or stdin" in out["message"], out


def test_unread_graphql_query_behind_an_empty_expansion_is_blocked(hooks):  # noqa: F811
    setup(hooks)
    command = "gh api graph${x}ql -F query=@q.gql"
    out = pre(hooks, "execute_code", code=f"import os\nos.system({command!r})")
    assert out and out["action"] == "block" and "in a file or stdin" in out["message"], out


@pytest.mark.parametrize("extra", [[], ["-F", "body=@reply.txt"]], ids=["query", "body-file"])
def test_execute_code_with_an_inline_read_query_passes(hooks, extra):  # noqa: F811
    setup(hooks)
    argv = ["gh", "api", "graphql", "-f", "query={viewer{login}}", *extra]
    for command in (argv, shlex.join(argv)):
        assert pre(hooks, "execute_code", code=f"run({command!r})") is None, command


@pytest.mark.parametrize("source", UNREAD)
def test_terminal_with_an_unread_graphql_query_asks_the_user(hooks, source):  # noqa: F811
    setup(hooks)
    out = pre(hooks, "terminal", command=f"gh api graphql {source}")
    assert out and out["action"] == "approve", out


MERGE = "gh api -X PUT repos/o/r/pulls/7/merge"


@pytest.mark.parametrize(
    "command",
    [
        "gh api --hostname ghe.example -X PUT repos/o/r/pulls/7/merge",
        "gh api --hostname=ghe.example -X PUT repos/o/r/pulls/7/merge",
        "gh --hostname ghe.example api -X PUT repos/o/r/pulls/7/merge",
        "gh api -X PUT https://ghe.example/api/v3/repos/o/r/pulls/7/merge",
        f"GH_HOST=ghe.example {MERGE}",
        "GH_HOST=ghe.example gh pr merge 7 -R o/r",
    ],
)
def test_merge_on_another_host_is_refused(tmp_path, command):
    def run(*_):
        raise AssertionError("verdicts were read from the default host")

    with pytest.raises(ValueError, match="host other than github.com"):
        gate._pr_args(command)
    msg = gate.check("pr", command, run, found(tmp_path))
    assert msg and "host other than github.com" in msg, msg


@pytest.mark.parametrize(
    "command",
    [
        "gh api --hostname github.com -X PUT repos/o/r/pulls/7/merge",
        "gh api --hostname=api.github.com -X PUT repos/o/r/pulls/7/merge",
        "gh api -X PUT https://api.github.com/repos/o/r/pulls/7/merge",
        f"GH_HOST=github.com {MERGE}",
        "GH_HOST=github.com gh pr merge 7 -R o/r",
    ],
)
def test_merge_on_github_com_names_the_pr(command):
    got = gate._pr_args(command)
    assert (got["merge"], got["repo"], got["number"]) == (True, "o/r", "7")


def test_each_pr_create_in_execute_code_is_checked_on_its_own(hooks, monkeypatch):  # noqa: F811
    setup(hooks)
    monkeypatch.setattr(hooks.project, "load", lambda *a, **k: found("/repo"))
    seen = []

    def check(kind, command, *_):
        seen.append(hooks.gate._pr_args(command)["repo"])

    monkeypatch.setattr(hooks.gate, "check", check)
    code = (
        'run("gh pr create -R o/a -B main")\nrun(["gh", "pr", "create", "-R", "o/b", "-B", "main"])'
    )
    assert pre(hooks, "execute_code", code=code) is None
    assert sorted(seen) == ["o/a", "o/b"]


# second round: which repo and host a terminal merge names


@pytest.mark.parametrize(
    "command,repo,number",
    [
        ("gh pr merge 7", "", "7"),
        ("GH_REPO=o/other gh pr merge 7 -R o/r", "o/r", "7"),
        ("GH_REPO=ghe.x/o/other gh pr merge 7 -R o/r", "o/r", "7"),
        ("gh pr merge 7 -R github.com/o/r", "o/r", "7"),
        ("gh pr merge 7 -R https://github.com/o/r", "o/r", "7"),
        ("gh pr merge https://github.com/o/r/pull/6", "o/r", "6"),
        ("gh pr merge https://github.com/o/r/pull/6/files --squash", "o/r", "6"),
        ("gh pr merge -R o/other https://github.com/o/r/pull/6", "o/r", "6"),
        ("gh pr merge 6 -R o/r --body https://ghe.x/o/r/pull/9", "o/r", "6"),
        ("gh pr merge 5 -t fix#3 -R o/other", "o/other", "5"),
        ("gh pr merge 5 -t 'fix #3' -R o/r", "o/r", "5"),
        ("2>/dev/null gh pr merge 6", "", "6"),
        ("gh pr merge 2 >/tmp/out", "", "2"),
        ("(gh pr merge 5)>/tmp/out", "", "5"),
        ("(gh pr merge 5 2>&1)", "", "5"),
        ("out=$(gh pr merge 5 2>&1)", "", "5"),
        ('gh pr merge 5 --body="$MSG" -R o/r', "o/r", "5"),
        ('gh pr merge 5 --body "costs \\$5"', "", "5"),
        ("gh pr merge 5 --squash --delete-branch && git fetch", "", "5"),
        ("gh pr merge 5 --body 'costs $5'", "", "5"),
        ("gh pr merge 5 -t costs\\$5", "", "5"),
        ('gh pr merge 5 --body "$MSG"', "", "5"),
        ('gh pr merge 5 --body="$MSG"', "", "5"),
        ('gh pr merge 5 --body "`cat f`"', "", "5"),
        ('gh pr merge 5 --body "a {b,c} > d"', "", "5"),
        ('gh pr merge 5 --squash > "$LOG" 2>&1', "", "5"),
        ("bash -c 'gh pr merge 5 --squash'", "", "5"),
        ('echo "$X"; gh pr merge 5', "", "5"),
        ("gh pr merge 5 # ok", "", "5"),
        ("gh pr merge 5 # it's ok", "", "5"),
        ("gh pr merge 5 --squash 2>/dev/null", "", "5"),
        ('gh pr merge 5 -t "fix (#5)"', "", "5"),
        ('gh pr merge 5 -t "fix #5"', "", "5"),
        ("gh pr merge 5 \\\n --squash", "", "5"),
        ("gh pr merge 5 --squash", "", "5"),
        ('gh pr merge 5 --body "it\'s ok"', "", "5"),
        ("\\bash -c 'gh pr merge 5 --squash'", "", "5"),
        ('cat <<EOF\nits\nEOF\ngh pr merge 5 -t "a b"', "", "5"),
    ],
)
def test_terminal_merge_names_the_repo_gh_would_use(command, repo, number):
    got = gate._pr_args(command)
    assert (got["repo"], got["number"]) == (repo, number)


def test_url_that_is_not_a_pr_is_refused():
    with pytest.raises(ValueError, match="this PR URL cannot be read"):
        gate._pr_args("gh pr merge https://github.com/o/r/issues/6")


FAKE_GH = """import json, os, sys
with open(os.environ["GH_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""


def bash_gh(tmp_path, command, **extra):
    """The argv of every `gh` call bash makes for this command."""
    box = tmp_path / "bash"  # the gate fixtures keep their own gh and gh.log in tmp_path
    fake, log = box / "bin" / "gh", box / "gh.log"
    fake.parent.mkdir(parents=True)
    fake.write_text(f"#!{sys.executable}\n{FAKE_GH}")
    fake.chmod(0o755)
    env = {"PATH": f"{fake.parent}:/usr/bin:/bin", "GH_LOG": str(log), "HOME": str(box), **extra}
    subprocess.run(
        ["bash", "-c", command],
        cwd=box,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    return [json.loads(line) for line in log.read_text().splitlines()]


def reads(tmp_path, command, argv, repo, number):
    """bash hands `argv` to gh, and the gate takes the same repo and PR from the command."""
    assert bash_gh(tmp_path, command) == [argv]
    got = gate._pr_args(command)
    assert gate.unreadable(command) is None and gate._unexpanded(got) is None
    assert (got["merge"], got["repo"], got["number"]) == (True, repo, number)


MERGE_5 = ["pr", "merge", "5"]
MERGE_6 = ["pr", "merge", "6"]
TO_OTHER = [*MERGE_5, "-R", "o/other"]


@pytest.mark.parametrize(
    "command,argv,repo,number",
    [
        ("gh pr merge 5>/dev/null 6", MERGE_6, "", "6"),
        ("gh pr merge 5>&1 6", MERGE_6, "", "6"),
        ("gh pr merge 5</dev/null 6", MERGE_6, "", "6"),
        (
            "gh pr merge --squash 5>/dev/null 6 -R o/r",
            ["pr", "merge", "--squash", "6", "-R", "o/r"],
            "o/r",
            "6",
        ),
        (
            "gh pr merge 5>/dev/null https://github.com/o/r/pull/6",
            ["pr", "merge", "https://github.com/o/r/pull/6"],
            "o/r",
            "6",
        ),
        ("bash -c 'gh pr merge 5>/dev/null 6'", MERGE_6, "", "6"),
        ("gh pr merge >/dev/null 6", MERGE_6, "", "6"),
        ("gh pr merge &>/dev/null 6", MERGE_6, "", "6"),
        ("gh pr merge > >(cat) 6", MERGE_6, "", "6"),
        ("gh pr merge 5 >/dev/null -R o/other", TO_OTHER, "o/other", "5"),
        ("gh pr merge 5 < <(true) -R o/other", TO_OTHER, "o/other", "5"),
        ("gh pr merge 5 >$(echo /dev/null) -R o/other", TO_OTHER, "o/other", "5"),
        ("bash -c 'gh pr merge 5 < <(true) -R o/other'", TO_OTHER, "o/other", "5"),
        (
            "gh api -X PUT repos/o/r/pulls/5/merge >/dev/null -f sha=x",
            ["api", "-X", "PUT", "repos/o/r/pulls/5/merge", "-f", "sha=x"],
            "o/r",
            "5",
        ),
        ("gh pr merge -t > 5 7 > y 6 > z", ["pr", "merge", "-t", "7", "6"], "", "6"),
        ("gh pr merge 5 $'-Ro/other'", [*MERGE_5, "-Ro/other"], "o/other", "5"),
        ("gh pr merge 5 -t $'a'", [*MERGE_5, "-t", "a"], "", "5"),
        # the shell passes `-t 1 2`: a digit apart from its `>` is an argument
        ("gh pr merge -t > 5 1 > y 2 > z", ["pr", "merge", "-t", "1", "2"], "", "2"),
        (
            'gh pr merge 5 -t "$(echo "a #b")" -R o/other',
            [*MERGE_5, "-t", "a #b", "-R", "o/other"],
            "o/other",
            "5",
        ),
        (
            'gh pr merge 5 -t "${x:-"a #b"}" -R o/other',
            [*MERGE_5, "-t", "a #b", "-R", "o/other"],
            "o/other",
            "5",
        ),
        # a removed comment holding `)"` or `}"` may look like quoted text
        ('gh pr merge 5 # see (the "note)"', MERGE_5, "", "5"),
        ('gh pr merge 5 # see {the "note}"', MERGE_5, "", "5"),
    ],
)
def test_merge_names_the_pr_bash_hands_to_gh(tmp_path, command, argv, repo, number):
    reads(tmp_path, command, argv, repo, number)


LOOSE = "an unquoted or extra argument"


def unread(*_):
    raise AssertionError("verdicts were read for a merge the gate cannot tell")


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 $(true) -R o/other",
        "gh pr merge 5 6",
        "gh pr merge 5 -t $X",
        "gh pr merge 5 `cat args`",
        "gh pr merge 5 -t `cat f`",
        "X='-R o/other'; gh pr merge 5 $X",
        "gh pr merge 5 {-R,o/other}",
        "gh pr merge 5 -t {a,-Ro/other}",
        'gh pr merge 5 -t "$@"',
        'gh pr merge 5 -t "${a[@]}"',
        "echo -R o/other | xargs gh pr merge 5",
        "echo '$X'; gh pr merge 5 -t $X",
        'echo "$X"; gh pr merge 5 -t $X',
        "bash -c 'gh pr merge 5 -t $X'",
        'eval "gh pr merge 5 -t $X"',
        "gh pr merge 5 -t \\\\$X",
        "gh pr merge 5 -t \\\\\\\\$X",
        'X=Ro/other; gh pr merge 5 -d"$X"',
        'X=repo=o/other; gh pr merge 5 "--$X"',
        "\\bash -c 'gh pr merge 5 -t $X'",
        "\"bash\" -c 'gh pr merge 5 -t $X'",
        "b'a'sh -c 'gh pr merge 5 -t $X'",
        "ba\\\nsh -c 'gh pr merge 5 -t $X'",
        "/bin/\"sh\" -c 'gh pr merge 5 -t $X'",
        "\\eval 'gh pr merge 5 -t $X'",
    ],
)
def test_merge_with_a_loose_argument_is_refused(tmp_path, command):
    assert gate._unexpanded(gate._pr_args(command)) == LOOSE
    msg = gate.check("pr", command, unread, found(tmp_path))
    assert msg and msg.startswith(f"regula: PR blocked: {LOOSE} holds"), msg


@pytest.mark.parametrize("slashes", range(6))
@pytest.mark.parametrize(
    "form",
    ["{}", "bash -c '{}'", 'eval "{}"', 'bash -c "{}"', "eval {}"],
    ids=["direct", "bash-single", "eval-double", "bash-double", "eval-bare"],
)
def test_backslashes_before_a_variable_do_not_hide_the_repo_it_adds(tmp_path, form, slashes):
    command = form.format("gh pr merge 5 -t " + "\\" * slashes + "$X")
    [argv] = bash_gh(tmp_path, command, X="v -R o/other")
    if "-R" in argv:
        msg = gate.check("pr", command, unread, found(tmp_path))
        assert msg and msg.startswith("regula: PR blocked"), (argv, msg)
    else:
        got = gate._pr_args(command)
        assert gate.unreadable(command) is None and gate._unexpanded(got) is None, argv
        assert (got["merge"], got["repo"], got["number"]) == (True, "", "5")


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5;>x gh pr merge 6",
        "gh pr merge 5 ;2>x gh pr merge 6",
        "gh pr merge 5\n>x gh pr merge 6",
        "gh pr merge 5 && 2>/dev/null gh pr merge 6",
        "gh pr merge 5 # note\ngh pr merge 6",
    ],
)
def test_second_merge_behind_a_redirection_or_open_quote_is_seen(command):
    with pytest.raises(ValueError, match="more than one PR; run one per call"):
        gate._pr_args(command)


@pytest.mark.parametrize(
    "command,kinds",
    [
        ("echo hi # note\ngit push", ["push"]),
        ("2>/dev/null git push", ["push"]),
        ("true;>x git push", ["push"]),
        ("cat <<EOF\nit's\nEOF\ngit push", ["push"]),
        ("git commit -m 'fix #3' && git push", ["commit", "push"]),
        ('echo "gh pr merge"', []),
        ("ls > git push", []),
        ("echo 5 > x; git status", []),
        ("# it's\ncd .; gh pr merge 6", ["pr"]),
        ("gh \\\n pr merge 6 # don't", ["pr"]),
        ("cd .; git push # don't wait", ["push"]),
        ('true;git commit -m "a b" # it\'s', ["commit"]),
        ("ls # a && git push", []),
        ("echo a#b; git push", ["push"]),
        ("echo 'a # b'; git push", ["push"]),
        ('echo "a # b"; git push', ["push"]),
        ("echo ${#x}; git push", ["push"]),
        ("echo $#; git push", ["push"]),
        ("echo \\# a; git push", ["push"]),
        ("true;# it's\ngit push", ["push"]),
        ("gh pr merge 6;\\", ["pr"]),
        ("true && gh pr merge 6 ;\\", ["pr"]),
        ("bash -c 'gh pr merge 6;\\'", ["pr"]),
        ("git push;\\", ["push"]),
        ("git commit -m x;\\", ["commit"]),
        ("echo \\\\\n# x\ngh pr merge 6", ["pr"]),
        ("echo \\\\\ngh pr merge 6", ["pr"]),
        ("echo \\\\\ngit push", ["push"]),
        ("git \\\n push", ["push"]),
        ("echo a\u00a0# b; git push", ["push"]),
        ("echo a\v# b; git push", ["push"]),
    ],
)
def test_comments_redirections_and_open_quotes_do_not_hide_a_command(command, kinds):
    assert gate.kinds(command) == kinds


def test_many_merge_lines_are_read_within_the_hook_limit():
    start = time.monotonic()
    with pytest.raises(ValueError, match="more than one PR; run one per call"):
        gate._pr_args("gh pr merge 5\n" * 1000)
    assert time.monotonic() - start < 10


HERE = "cat <<EOF\nit's\nEOF\n"
TITLED = [*MERGE_5, "-t", "x -R o/good -t y"]


@pytest.mark.parametrize(
    "command,argv",
    [
        (HERE + 'gh pr merge 5 -t "x -R o/good -t y"', TITLED),
        ('gh pr merge 5 -t "x -R o/good -t y";\\', TITLED),
        (HERE + "gh pr merge 5", MERGE_5),
    ],
)
def test_apostrophe_or_backslash_outside_a_merge_keeps_its_arguments(tmp_path, command, argv):
    reads(tmp_path, command, argv, "", "5")


def test_second_merge_after_an_apostrophe_in_a_heredoc_is_refused(tmp_path):
    command = "gh pr merge 5\n" + HERE + "gh pr merge 6"
    assert bash_gh(tmp_path, command) == [MERGE_5, MERGE_6]
    with pytest.raises(ValueError, match="more than one PR; run one per call"):
        gate._pr_args(command)
    msg = gate.check("pr", command, unread, found(tmp_path))
    assert msg and "more than one `gh pr create/merge`" in msg, msg


@pytest.mark.parametrize(
    "command,kinds",
    [
        (HERE + "git push", ["push"]),
        (HERE + 'gh pr create --title "a b" --body-file f', ["pr"]),
        (HERE + 'gh pr create --title "x --head other -t y" --body-file f', ["pr"]),
    ],
)
def test_unpaired_quotes_do_not_hide_a_push_or_a_pr_create(command, kinds):
    assert gate.kinds(command) == kinds
    if kinds == ["pr"]:
        assert gate._pr_args(command)["merge"] is False


def test_redirection_glued_to_the_only_number_is_a_descriptor_not_a_pr(tmp_path):
    reads(tmp_path, "gh pr merge 5>/dev/null", ["pr", "merge"], "", "")


def test_the_redirection_check_does_not_apply_to_pr_create():
    got = gate._pr_args("gh pr create -t x --body $(cat f) --base main")
    assert got["merge"] is False


def test_url_in_a_pr_create_body_does_not_name_a_host():
    got = gate._pr_args("gh pr create -t x --body https://ghe.x/o/r/pull/9")
    assert (got["merge"], got["repo"], got["number"]) == (False, "", "")


@pytest.mark.parametrize(
    "command",
    [
        "GH_REPO=o/other gh pr merge 7",
        "env GH_REPO=o/other gh pr merge 7",
        "export GH_REPO=o/other; gh pr merge 7",
        "GH_REPO=o/other; gh pr merge 7",
        "GH_REPO=o/other bash -c 'gh pr merge 7'",
        "GH_REPO=ghe.x/o/r gh pr merge 7",
        "GH_REPO=o/r; gh pr merge 5",
        "export GH_REPO=o/r; unset GH_REPO; gh pr merge 5",
        "(export GH_REPO=o/r); gh pr merge 5",
        "bash -c 'export GH_REPO=o/r'; gh pr merge 5",
    ],
)
def test_terminal_gh_repo_without_a_repo_flag_is_refused(command):
    with pytest.raises(ValueError, match="sets GH_REPO"):
        gate._pr_args(command)


@pytest.mark.parametrize(
    "command",
    [
        "export GH_REPO=o/other; unset GH_REPO; gh pr merge 5 -R o/r",
        "(export GH_REPO=o/other); gh pr merge 5 -R o/r",
        "bash -c 'export GH_REPO=o/other'; gh pr merge 5 -R o/r",
    ],
)
def test_terminal_gh_repo_beside_a_repo_flag_does_not_matter(command):
    got = gate._pr_args(command)
    assert (got["repo"], got["number"]) == ("o/r", "5")


@pytest.mark.parametrize(
    "command",
    [
        "echo GH_HOST=x; gh pr merge 7",
        "GH_HOST=ghe.x gh auth status; gh pr merge 7 -R o/r",
        "gh pr merge 7 -R ghe.x/o/r",
        "gh pr merge 7 -R https://ghe.x/o/r",
        "gh pr merge https://ghe.x/o/r/pull/6",
        "gh pr merge https://github.com@ghe.x/o/r/pull/6",
        f"GH_HOST=ghe.x bash -c '{MERGE}'",
        "GH_HOST=ghe.x bash -c 'gh pr merge 7 -R o/r'",
        f"env GH_HOST=ghe.x sh -c '{MERGE}'",
        f"GH_HOST=ghe.x eval '{MERGE}'",
    ],
)
def test_terminal_merge_on_a_host_set_outside_is_refused(command):
    with pytest.raises(ValueError, match="host other than github.com"):
        gate._pr_args(command)


@pytest.mark.parametrize(
    "command,repo",
    [
        (f"GH_HOST= {MERGE}", "o/r"),
        ("gh api -X PUT https://api.github.com:443/repos/o/r/pulls/7/merge", "o/r"),
    ],
)
def test_host_text_that_does_not_reach_the_merge_is_not_refused(command, repo):
    got = gate._pr_args(command)
    assert (got["repo"], got["number"]) == (repo, "7")


@pytest.mark.parametrize("joint", [" && ", "; "])
@pytest.mark.parametrize(
    "first,second",
    [
        ("gh pr merge 7 -R o/r", "gh pr merge 8 -R o/other"),
        ("gh pr merge 8 -R o/other", "gh pr merge 7 -R o/r"),
        ("gh pr merge 7", MERGE),
        (MERGE, "gh pr merge 7"),
    ],
)
def test_two_pr_calls_in_one_command_are_refused(first, second, joint):
    with pytest.raises(ValueError, match="more than one PR"):
        gate._pr_args(first + joint + second)


# second round: merges inside execute_code


@pytest.mark.parametrize("name", ["GH_REPO", "GH_HOST"])
@pytest.mark.parametrize(
    "code",
    [
        'os.environ["{}"] = "x"\nrun(["gh", "pr", "merge", "5", "-R", "o/r"])',
        'run("gh pr merge 5", shell=True, env={{**os.environ, "{}": "x"}})',
        'run(["gh", "pr", "create", "-B", "main"], env={{"{}": x}})',
        'run("{}=x gh pr create -B main -t t -b b", shell=True)',
    ],
)
def test_execute_code_that_sets_the_gh_target_beside_a_pr_is_blocked(hooks, code, name):  # noqa: F811
    setup(hooks)
    out = pre(hooks, "execute_code", code=code.format(name))
    assert out and out["action"] == "block" and "sets GH_HOST or GH_REPO" in out["message"], out


def test_execute_code_pr_create_with_variable_text_reaches_the_check(hooks, monkeypatch):  # noqa: F811
    setup(hooks)
    monkeypatch.setattr(hooks.project, "load", lambda *a, **k: found("/repo"))
    seen = []

    def check(kind, command, *_):
        got = hooks.gate._pr_args(command)
        seen.append((got["repo"], got["number"]))

    monkeypatch.setattr(hooks.gate, "check", check)
    code = 'run(["gh", "pr", "create", "-B", "main", "-t", title, "-b", body])'
    assert pre(hooks, "execute_code", code=code) is None
    assert seen == [("", "")]


@pytest.fixture
def two_repos(tmp_path, hooks, monkeypatch):  # noqa: F811
    """PR 5 of the local repo is approved; PR 5 of o/other has no verdict."""
    root, good = feature(tmp_path, CODE)
    statuses(root, good, reviewer="success", acceptor="success")
    git(root, "checkout", "-q", "-b", "bad", "main")
    bad = commit(root, {"internal/y.go": "package y\n"})
    git(root, "push", "-q", "origin", "bad")
    git(root, "checkout", "-q", "feat")
    fixture = tmp_path / "gh.json"
    data = json.loads(fixture.read_text())
    mine, other = ({"headRefOid": sha, "baseRefName": "main"} for sha in (good, bad))
    data["pr"] = {"5": mine, "o/r#5": mine, "6": other, "o/other#5": other}
    fixture.write_text(json.dumps(data))
    hooks.state.cwd = str(root)
    hooks._runner = lambda task, cwd: Run(root)
    monkeypatch.setattr(hooks.project, "load", lambda *a, **k: found(root))
    return hooks


@pytest.mark.parametrize(
    "good,bad",
    [
        ("5 -R o/r", "5 -R o/other"),
        ("https://github.com/o/r/pull/5 -R o/other", "https://github.com/o/other/pull/5 -R o/r"),
    ],
    ids=["flag", "url"],
)
def test_terminal_merge_reads_the_verdicts_of_the_repo_it_names(two_repos, good, bad):
    assert pre(two_repos, "terminal", command=f"gh pr merge {good}") is None
    out = pre(two_repos, "terminal", command=f"gh pr merge {bad}")
    assert out and "regula/review" in out["message"], out


def test_redirected_number_does_not_borrow_the_verdicts_of_another_pr(two_repos):
    assert pre(two_repos, "terminal", command="gh pr merge 5") is None
    unapproved = pre(two_repos, "terminal", command="gh pr merge 6")
    assert unapproved and "lacks regula/review" in unapproved["message"], unapproved
    assert pre(two_repos, "terminal", command="gh pr merge 5>/dev/null 6") == unapproved


def test_argument_behind_a_process_substitution_does_not_borrow_the_verdicts(two_repos):
    assert pre(two_repos, "terminal", command="gh pr merge 5") is None
    unapproved = pre(two_repos, "terminal", command="gh pr merge 5 -R o/other")
    assert unapproved and "lacks regula/review" in unapproved["message"], unapproved
    command = "gh pr merge 5 < <(true) -R o/other"
    assert pre(two_repos, "terminal", command=command) == unapproved


def test_argument_fed_by_xargs_does_not_borrow_the_verdicts(two_repos):
    assert pre(two_repos, "terminal", command="gh pr merge 5") is None
    out = pre(two_repos, "terminal", command="echo -R o/other | xargs gh pr merge 5")
    assert out and out["action"] == "block", out
    assert f"PR blocked: {LOOSE} holds" in out["message"], out


def test_apostrophe_in_a_comment_does_not_hide_or_refuse_a_merge(two_repos):
    assert pre(two_repos, "terminal", command="gh pr merge 5 # it's ok") is None
    out = pre(two_repos, "terminal", command="# it's\ncd .; gh pr merge 6")
    assert out and out["action"] == "block", out
    assert "regula/review" in out["message"], out


@pytest.mark.parametrize(
    "command", ["gh pr merge 6;\\", "echo \\\\\n# x\ngh pr merge 6"], ids=["end", "pair"]
)
def test_backslashes_do_not_hide_a_merge_from_the_hook(two_repos, tmp_path, command):
    assert bash_gh(tmp_path, command) == [MERGE_6]
    unapproved = pre(two_repos, "terminal", command="gh pr merge 6")
    assert unapproved and "lacks regula/review" in unapproved["message"], unapproved
    assert pre(two_repos, "terminal", command=command) == unapproved


def test_quoted_repo_flag_after_an_apostrophe_does_not_borrow_verdicts(two_repos, tmp_path):
    # swap the fixture: here PR 5 of the current repo is the unapproved one
    fixture = tmp_path / "gh.json"
    data = json.loads(fixture.read_text())
    prs = data["pr"]
    prs["5"], prs["o/other#5"] = prs["o/other#5"], prs["5"]
    fixture.write_text(json.dumps(data))
    assert pre(two_repos, "terminal", command="gh pr merge 5 -R o/other") is None
    unapproved = pre(two_repos, "terminal", command="gh pr merge 5")
    assert unapproved and "lacks regula/review" in unapproved["message"], unapproved
    command = HERE + 'gh pr merge 5 -t "x -R o/other -t y"'
    assert bash_gh(tmp_path, command) == [[*MERGE_5, "-t", "x -R o/other -t y"]]
    assert pre(two_repos, "terminal", command=command) == unapproved


def test_execute_code_pr_create_with_variable_text_is_not_refused(two_repos):
    code = 'run(["gh", "pr", "create", "-B", "main", "-t", title, "-b", body])'
    assert pre(two_repos, "execute_code", code=code) is None


def test_execute_code_pr_create_that_only_mentions_the_gh_variables_passes(two_repos):
    body = "Set GH_HOST or GH_REPO to pick another target"
    code = f'run(["gh", "pr", "create", "-B", "main", "-t", "t", "-b", "{body}"])'
    assert pre(two_repos, "execute_code", code=code) is None


@pytest.mark.parametrize(
    "option",
    [
        '"--body-file", path',
        '"-R", repo',
        '"--base", base',
        '"--head", head',
        "flag",
    ],
)
def test_execute_code_pr_create_with_a_variable_target_or_option_is_blocked(two_repos, option):
    code = f'run(["gh", "pr", "create", "-t", "t", "-b", "b", {option}])'
    out = pre(two_repos, "execute_code", code=code)
    assert out and out["action"] == "block" and "with a variable" in out["message"], out


def test_terminal_gh_repo_is_not_taken_as_the_repo(two_repos):
    assert pre(two_repos, "terminal", command="gh pr merge 5") is None
    out = pre(two_repos, "terminal", command="GH_REPO=o/other gh pr merge 5")
    assert out and out["action"] == "block" and "sets GH_REPO" in out["message"], out


# third round: no merge in code passes, literal or not


@pytest.fixture
def approving(hooks, monkeypatch):  # noqa: F811
    """Every verdict is green, so only the gate's own reading of the code can block."""
    setup(hooks)
    monkeypatch.setattr(hooks.project, "load", lambda *a, **k: found("/repo"))
    monkeypatch.setattr(hooks.gate, "check", lambda *a, **k: None)
    return hooks


@pytest.mark.parametrize(
    "code",
    [
        'run(["gh", "pr", "merge", "5"])',
        'run(["gh", "pr", "merge", "5", "-R", "o/r"])',
        'run("gh pr merge 5 " "-R o/r", shell=True)',
        'run("gh pr merge 5 " + "-R o/r", shell=True)',
        'run("gh pr merge 1 -R o/a")\nrun(["gh", "pr", "merge", "2", "-R", "o/b"])',
        'run(["gh", "api", "-X", "PUT", "repos/o/r/pulls/7/merge"])',
        'run(f"gh pr merge 5 -R {repo}", shell=True)',
        'run(f"gh pr merge {n} -R o/r", shell=True)',
        'run("gh pr merge 5 -R " + repo, shell=True)',
        'run(["gh", "pr", "merge", "5", "-R", repo])',
        'run(["gh", "pr", "merge", n, "-R", "o/r"])',
        'run(["gh", "pr", "merge", "5"] + extra)',
        'for c in ["git fetch", "gh pr merge 6"]:\n    run(c, shell=True)',
        'run(["bash", "-e", "-c", "gh pr merge 6"])',
        'run(PRE + "gh pr merge 6", shell=True)',
        'run(PRE + ["gh", "pr", "merge", "6"])',
        'run([*PRE, "gh", "pr", "merge", "6"])',
        'run("; ".join(["cd /x", "gh pr merge 6"]), shell=True)',
        'cmd = ["gh", "pr", "merge", "5"]\ncmd += ["-R", "o/other"]\nrun(cmd)',
        'cmd = ["gh", "pr", "merge", "5"]\ncmd.extend(["-R", "o/other"])\nrun(cmd)',
        'cmd = ["gh", "pr", "merge", "5", "-R", "o/r"]\ncmd += ["-R", "o/other"]\nrun(cmd)',
        'cmd = ["gh", "pr", "merge", "5", "-R", "o/r"]\ncmd[3] = "6"\nrun(cmd)',
        'run("gh pr merge 5 {}".format(x), shell=True)',
        'run("gh pr merge 5 %s" % x, shell=True)',
        'run("gh pr merge 5 -R o/r".replace("5", n), shell=True)',
        'run(f"gh pr merge 5 -R o/r --{flag}", shell=True)',
    ],
)
def test_execute_code_merge_is_refused(approving, code):
    out = pre(approving, "execute_code", code=code)
    assert out and out["action"] == "block", out
    assert "run the merge in the terminal" in out["message"], out


# the trailing ")" keeps the source invalid on a Python that knows `lazy import`
@pytest.mark.parametrize(
    "code",
    [
        'lazy import os\nos.system("gh pr merge 6")\n)',
        'lazy import subprocess\nsubprocess.run(["gh", "pr", "merge", "6"])\n)',
    ],
    ids=["string", "list"],
)
def test_execute_code_that_does_not_parse_here_blocks_a_pr_command(approving, code):
    out = pre(approving, "execute_code", code=code)
    assert out and out["action"] == "block", out
    assert "run the command in the terminal" in out["message"], out


def test_execute_code_that_does_not_parse_without_a_gated_command_passes(approving):
    assert pre(approving, "execute_code", code="lazy import os\nprint(os.sep)\n)") is None


@pytest.mark.parametrize(
    "code,kind",
    [
        ('for c in ["git add -A", "git commit -m x"]:\n    run(c, shell=True)', "commit"),
        ('for c in ["git fetch", "git push"]:\n    run(c, shell=True)', "push"),
        ('run(PRE + "git push", shell=True)', "push"),
        ('run(PRE + ["git", "push"])', "push"),
        ('run(["bash", "-e", "-c", "git commit -m x"])', "commit"),
        ('run(["git", "commit", "-m", msg])', "commit"),
        ('run(("git commit" + "{}").format(" -m x"), shell=True)', "commit"),
    ],
)
def test_commit_and_push_are_still_seen_in_code(code, kind):
    assert kind in gate.code_kinds(code)


def test_a_long_concatenation_before_a_merge_does_not_raise():
    code = "x = " + " + ".join(['"a"'] * 3000) + '\nrun("gh pr merge 5 -R o/r", shell=True)'
    assert gate.code_kinds(code) == ["pr"]


def test_a_large_data_list_is_not_read_as_a_command():
    assert gate.code_commands(f"x = {list(range(20000))}") == []


def test_env_unset_does_not_hide_the_merge():
    assert gate.kinds("env -u X gh pr merge 5") == ["pr"]
