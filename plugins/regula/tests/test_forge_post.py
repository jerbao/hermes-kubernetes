"""regula: _publication asks the user before posting or editing text on a forge (issue, PR/MR, comment, review)."""

import pytest

from test_gate import pre, setup
from test_hooks import hooks  # noqa: F401  (fixture)

MSG = "Posting or editing text on a forge needs the user: "

WRITES = [
    "gh issue create --title t --body b",
    "gh issue create --body-file b.md --title t",
    "gh issue comment 1 --body x",
    "gh issue comment 1 -F note.md",
    "gh issue edit 1 --add-label x --body y",
    "gh pr comment 1 --body-file c.md",
    "gh pr review 1 --approve --body ok",
    "gh pr edit 1 --title novo",
    "gh -R a/b issue comment 1 -b x",
    "gh issue comment 1 -b x -R a/b",
    "gh --repo a/b pr review 1 -c -b x",
    "glab issue create -t t -d d",
    "glab issue note 1 -m x",
    "glab issue update 1 -d y",
    "glab mr note 1 -m x",
    "glab mr update 1 --title novo",
    "glab -R a/b mr note 1 -m x",
    "gh api repos/a/b/issues -f title=t",
    "gh api repos/a/b/issues/1/comments -f body=x",
    "gh api repos/a/b/issues -X POST --input i.json",
    "gh api repos/a/b/pulls -f title=x -f head=y -f base=main",
    "gh api repos/a/b/pulls/1/reviews -X POST -f event=COMMENT",
    "gh api repos/a/b/issues/comments/9 -X PATCH -f body=x",
    "gh api -X POST repos/a/b/pulls/1/comments/9/replies -f body=x",
    "gh api repos/a/b/discussions/1/comments --method POST -f body=x",
    "gh api repos/a/b/issues/1/events -X POST",
    "gh api repos/a/b/issues/1/comments --field=body=x",
    "gh api --method=POST repos/a/b/issues -f title=t",
    "glab api projects/1/issues/2/notes -X POST -f body=x",
    "glab api projects/1/merge_requests/2/notes -F body=x",
    'gh api graphql -f query=\'mutation{addComment(input:{subjectId:"i",body:"b"}){clientMutationId}}\'',
    'gh api graphql -f query=\'mutation{createIssue(input:{repositoryId:"i",title:"t"}){clientMutationId}}\'',
    'gh api graphql -f query=\'mutation{updateIssueComment(input:{id:"i",body:"b"}){clientMutationId}}\'',
    "gh api graphql -f query='mutation{addPullRequestReview(input:{pullRequestId:\"i\"}){clientMutationId}}'",
    "gh api graphql -f query='mutation{createDiscussion(input:{repositoryId:\"i\"}){clientMutationId}}'",
    "gh api graphql -f query='mutation{updatePullRequest(input:{pullRequestId:\"i\"}){clientMutationId}}'",
    "env GH_TOKEN=x gh issue comment 1 -b x",
    "sudo -u nyra gh pr comment 1 -b x",
    "timeout 30 glab mr note 1 -m x",
    "/usr/bin/gh issue create -t t",
    "bash -c 'gh issue comment 1 -b x'",
    "sudo bash -lc 'glab mr note 1 -m x'",
    "eval 'gh pr review 1 -a'",
]

NO_ASK = [
    "gh issue view 1",
    "gh issue list --search 'comment'",
    "gh pr view 1 --comments",
    "gh pr diff 1",
    "gh pr create --title t --body b",
    "gh pr merge 1",
    "glab issue list",
    "glab issue view 1",
    "glab mr view 1",
    "glab mr create -t t",
    "gh api repos/a/b/issues",
    "gh api repos/a/b/issues/1/comments",
    "gh api repos/a/b/pulls -X GET",
    "gh api repos/a/b/pulls/1/reviews",
    "gh api -X DELETE repos/a/b/issues/1/labels/x",
    "gh api repos/a/b/issues/1/labels -X POST -f labels[]=x",
    'gh api graphql -f query=\'{repository(owner:"a",name:"b"){issues(first:1){nodes{title}}}}\'',
    "gh api graphql -f query='mutation{addStar(input:{starrableId:\"i\"}){clientMutationId}}'",
    "glab api projects/1/issues/2/notes",
    "rg 'gh issue comment 1'",
    "git commit -m 'gh issue comment 1 -b x'",
    "echo hi && gh issue view 1",
]

MCP_ASKS = [
    "mcp__forgex__create_issue",
    "mcp__forgex__add_issue_comment",
    "mcp__forgex__create_note",
    "mcp__forgex__update_issue",
    "mcp__forgex__edit_comment",
    "mcp__forgex__post_comment",
    "mcp__forgex__reply_to_thread",
    "mcp__forgex__reply_thread",
    "mcp__forgex__create_discussion",
    "mcp__forgex__submit_review",
    "mcp__forgex__write_comment",
    "mcp__forgex__publish_review",
    "mcp__forgex__update_pull_request",
    "mcp__forgex__update_merge_request",
    "mcp__forgex__create_merge_request_note",
    "mcp__forgex__add_issue_comments",
    "mcp__a__b__create_issue",
    "mcp__forgex__Create_Issue",
]

MCP_NO_ASK = [
    "mcp__forgex__get_issue",
    "mcp__forgex__list_issues",
    "mcp__forgex__search_issues",
    "mcp__forgex__list_comments",
    "mcp__forgex__create_pull_request",
    "mcp__forgex__create_merge_request",
    "mcp__forgex__create_branch",
    "mcp__forgex__create_or_update_file",
    "mcp__forgex__merge_pull_request",
    "mcp__forgex__get_pull_request",
    "mcp__forgex__update_label",
    "mcp__create_issue__list_things",
    "mcp__forgex__delete_issue",
]


@pytest.mark.parametrize("cmd", WRITES)
def test_posting_text_asks_the_user(hooks, cmd):
    setup(hooks)
    out = pre(hooks, "terminal", command=cmd)
    assert out["action"] == "approve" and out["rule_key"].startswith("regula:publish:")
    assert out["message"].startswith(MSG)


@pytest.mark.parametrize("cmd", NO_ASK)
def test_reads_and_what_stays_with_other_gates_do_not_ask(hooks, cmd):
    setup(hooks)
    assert hooks._publication("terminal", {"command": cmd}) is None


@pytest.mark.parametrize("sep", [" && ", "; ", " | ", "\n"])
def test_chained_command_brings_only_the_snippet_that_posts(hooks, sep):
    out = hooks._publication("terminal", {"command": f"cd /r{sep}gh issue comment 1 -b x"})
    assert out == MSG + "gh issue comment 1 -b x"


def test_repo_keeps_the_repo_message(hooks):
    assert (
        hooks._publication("terminal", {"command": "gh repo create x"})
        == "Creating, publishing or deleting a repository needs the user: gh repo create x"
    )


@pytest.mark.parametrize("tool", MCP_ASKS)
def test_mcp_that_writes_text_asks_the_user(hooks, tool):
    assert hooks._publication(tool, {}) == MSG + tool


@pytest.mark.parametrize("tool", MCP_NO_ASK)
def test_mcp_read_or_review_does_not_ask(hooks, tool):
    assert hooks._publication(tool, {}) is None


def test_mcp_asks_through_the_hook(hooks):
    setup(hooks)
    out = pre(hooks, "mcp__forgex__add_issue_comment", body="x")
    assert out["action"] == "approve" and out["message"] == MSG + "mcp__forgex__add_issue_comment"


@pytest.mark.parametrize(
    "tool,args",
    [("terminal", {"command": "gh issue comment 1 -b x"}), ("mcp__forgex__create_issue", {})],
)
def test_modo_off_continua_pedindo(hooks, tmp_path, monkeypatch, tool, args):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "regula").mkdir()
    (tmp_path / "regula" / "OFF").write_text("")
    setup(hooks)
    assert hooks.mode() == "off"
    out = pre(hooks, tool, **args)
    assert out["action"] == "approve" and out["message"].startswith(MSG)
    assert pre(hooks, "mcp__forgex__get_issue") is None
