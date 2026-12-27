"""The gh and git wrapper (shim.sh, shim.py), installed in a throwaway HOME: real git, a local bare
remote and a fake gh."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import shim

PLUGIN = Path(__file__).resolve().parents[1]
GIT_IDENTITY = PLUGIN.parents[1] / "hermes_kubernetes/terminal/git_identity.py"

# split so that the commit gate does not read this file as carrying a marker
MARKER = "# short" + "cut: no ledger line, later\n"

FAKE_GH = """#!/usr/bin/python3
import json, os, subprocess, sys

args = sys.argv[1:]


def log(name):
    with open(os.environ[name], "a") as fh:
        fh.write(json.dumps(args) + "\\n")


log("CALLS")
body = sys.stdin.read() if os.environ.get("GH_STDIN") else ""
if os.environ.get("GH_BROKEN"):
    sys.exit("gh is broken")
if args[:2] == ["alias", "list"]:
    if os.environ.get("GH_ALIAS_BROKEN"):
        sys.exit("cannot list aliases")
    print(os.environ.get("GH_ALIASES", "m: pr merge\\nmm: pr merge $1 --squash"))
elif args[:2] == ["pr", "view"] and "--json" in args:
    head = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], capture_output=True, text=True)
    print(json.dumps({"headRefOid": head.stdout.strip(), "baseRefName": "main"}))
elif args[:2] == ["api", "graphql"] and any("contexts" in a for a in args):
    signed = [{"context": c, "state": "SUCCESS"} for c in ("t/review", "t/accept")]
    contexts = signed if os.environ.get("GREEN") else []
    print(json.dumps({"data": {"repository": {"c0": {"status": {"contexts": contexts}}}}}))
else:
    log("RAN")
    if os.environ.get("GH_FIELD"):
        with open(args[-1].partition("=@")[2]) as src, open(os.environ["GH_FIELD"], "w") as fh:
            fh.write(src.read())
    if body:
        with open(os.environ["GH_STDIN"], "w") as fh:
            fh.write(body)
"""

SETUP = """
git init -q -b main . && git config user.name tester && git config user.email tester@example.invalid
git init -q --bare ../remote.git && git remote add origin ../remote.git
git config alias.p push
git config alias.hermes-commit '!f() { git commit --trailer "X: y" "$@"; }; f'
echo a > a.py && git add . && git commit -qm base && git push -q -u origin main
git remote set-head origin main
git switch -q -c f && echo b >> a.py && git commit -qam work && git push -q -u origin f
"""


class Box:
    def __init__(self, root: Path):
        self.home, self.real, self.work = root / "home", root / "real", root / "work"
        for folder in (self.home, self.real, self.work):
            folder.mkdir()
        self.calls, self.ran = root / "calls", root / "ran"
        (self.real / "git").symlink_to(shutil.which("git", path="/usr/bin:/bin"))
        (self.real / "gh").write_text(FAKE_GH)
        (self.real / "gh").chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.home}/.local/bin:{self.real}:/usr/bin:/bin",
            "REGULA_REAL_BIN": str(self.real),
            "CALLS": str(self.calls),
            "RAN": str(self.ran),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def sh(self, command: str, agent: bool = True, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", "-c", command],
            cwd=self.work,
            env={**self.env, **({"HERMES_AGENT": "true"} if agent else {}), **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def out(self, command: str) -> str:
        result = self.sh(command, agent=False)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def refs(self) -> str:
        return self.out("git rev-parse HEAD; git ls-remote origin")

    def install(self, home: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(PLUGIN / "shim.py"), "install", "t/review", "t/accept"],
            env={**self.env, "HOME": str(home or self.home), **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def passes(self, command: str, **kw) -> subprocess.CompletedProcess:
        result = self.sh(command, **kw)
        assert result.returncode == 0, result.stderr
        assert "regula:" not in result.stderr
        return result

    def refused(self, command: str, **kw) -> str:
        before = self.refs()
        self.ran.unlink(missing_ok=True)
        result = self.sh(command, **kw)
        assert result.returncode == 1, (result.returncode, result.stderr)
        assert "regula:" in result.stderr
        assert self.refs() == before, "HEAD or the remote moved"
        assert not self.ran.exists(), "the real gh ran"
        return result.stderr


@pytest.fixture
def box(tmp_path: Path) -> Box:
    b = Box(tmp_path)
    b.out(SETUP)
    result = b.install()
    assert result.returncode == 0, result.stderr
    return b


def test_clean_commit_and_push_pass(box: Box):
    assert box.out("command -v git gh").split() == [
        f"{box.home}/.local/bin/git",
        f"{box.home}/.local/bin/gh",
    ]
    before = box.refs()
    box.passes("git status")
    box.passes("echo c >> a.py && git commit -qam clean && git push -q")
    box.passes("git hermes-commit -q --allow-empty -m again && git p -q")
    assert box.refs() != before
    assert box.out("git rev-parse HEAD") == box.out("git ls-remote origin f").split()[0] + "\n"


@pytest.mark.parametrize(
    "command",
    [
        "git commit -qm x",
        "S='git commit -qm x'; $S",
        "echo 'git commit -qm x' | bash",
        """python3 -c "import subprocess as s; s.run(['git','com'+'mit','-qm','x'],check=True)" """,
        'cd /; git -C "$OLDPWD" commit -qm x',
        "git -c alias.ci=commit ci -qm x",
        "git hermes-commit -qm x",
        "git commit -qm x n.py",
    ],
    ids=[
        "direct",
        "variable",
        "piped-to-bash",
        "subprocess",
        "git-C-from-outside",
        "simple-alias",
        "shell-alias",
        "pathspec",
    ],
)
def test_commit_with_unbooked_marker_is_refused(box: Box, command: str):
    (box.work / "n.py").write_text(MARKER)
    box.out("git add n.py")
    assert "commit blocked: a shortcut needs a ledger line" in box.refused(command)


def test_commit_all_sees_the_unstaged_marker(box: Box):
    (box.work / "a.py").write_text(MARKER)
    box.refused("git commit -qam x")


@pytest.mark.parametrize("command", ["git push -q", "git p -q", "S=push; git $S -q"])
def test_push_with_unbooked_marker_is_refused(box: Box, command: str):
    (box.work / "n.py").write_text(MARKER)
    box.out("git add n.py && git commit -qm marked")
    box.refused(command)


def test_booked_marker_passes(box: Box):
    (box.work / "n.py").write_text(MARKER)
    (box.work / "docs").mkdir()
    (box.work / "docs/pending.md").write_text("- [ ] 2026-01-01 n.py:1: later\n")
    box.passes("git add . && git commit -qm booked && git push -q")


def test_message_text_is_not_read_as_a_command(box: Box):
    box.passes("""git commit -q --allow-empty -m "it's \\$HOME \\`date\\`; git push" """)
    assert box.out("git log -1 --format=%B").strip() == "it's $HOME `date`; git push"


def test_commit_message_on_stdin_reaches_git(box: Box):
    box.passes("echo from-stdin | git commit -q --allow-empty -F -")
    assert box.out("git log -1 --format=%B").strip() == "from-stdin"


def test_the_check_leaves_stdin_to_the_real_program(box: Box):
    # this fake drains stdin on every call, so a call made by the check would eat the body
    seen = box.home / "stdin"
    box.passes(
        "echo the-body | gh pr create --title t --body-file -", GREEN="1", GH_STDIN=str(seen)
    )
    assert seen.read_text() == "the-body\n"


PR_COMMANDS = [
    "gh pr create --title t --body b",
    "N=5; gh pr merge $N",
    "gh m 5",
    "gh -R o/r pr merge 5",
]


def test_pr_create_needs_no_verdict(box: Box):
    box.passes("gh pr create --title t --body b")
    assert box.ran.exists()


def test_pr_create_with_an_unbooked_pending_item_is_refused(box: Box):
    assert "pending item" in box.refused("gh pr create --title t --body 'TODO: x'")


@pytest.mark.parametrize("command", PR_COMMANDS[1:])
def test_pr_without_verdicts_is_refused(box: Box, command: str):
    assert "t/review" in box.refused(command)


@pytest.mark.parametrize("command", PR_COMMANDS)
def test_pr_with_verdicts_passes(box: Box, command: str):
    box.passes(command, GREEN="1")
    assert box.ran.exists()


def test_pr_text_is_passed_on_unchanged(box: Box):
    box.passes("""T='a $b `c` "d"'; gh pr create --title "$T" --body "$T" """, GREEN="1")
    text = 'a $b `c` "d"'
    escaped = text.replace('"', '\\"')
    assert f'"--title", "{escaped}", "--body", "{escaped}"' in box.ran.read_text()


def test_gh_repo_variable_selects_the_repo_checked(box: Box):
    box.passes("GH_REPO=o/r gh pr merge 5", GREEN="1")
    calls = box.calls.read_text()
    assert '"--repo", "o/r"' in calls
    assert '"o=o", "-f", "n=r"' in calls


@pytest.mark.parametrize(
    "command",
    [
        "gh api -X PUT repos/o/r/pulls/5/merge",
        "gh api --method=PUT repos/o/r/pulls/5/merge",
        "gh api repos/o/r/pulls -f title=t -f head=f -f base=main",
        "gh api graphql -f query='mutation{mergePullRequest(input:{}){clientMutationId}}'",
    ],
)
def test_gh_api_merge_or_create_is_refused(box: Box, command: str):
    # green verdicts: the refusal is about going through gh api at all
    assert "gh api" in box.refused(command, GREEN="1")


@pytest.mark.parametrize(
    "command",
    ["gh api repos/o/r/pulls/5", "gh api repos/o/r/pulls/5/comments -f body=x", "gh pr view 5"],
)
def test_gh_reads_and_comments_pass(box: Box, command: str):
    box.passes(command)
    assert box.ran.exists()


def test_nothing_is_checked_without_hermes_agent(box: Box):
    (box.work / "n.py").write_text(MARKER)
    box.passes("git add n.py && git commit -qm x && git push -q", agent=False)
    box.passes("gh pr merge 5", agent=False)
    box.passes("gh pr merge 5", agent=False, HERMES_AGENT="")
    assert box.ran.exists()


def test_missing_config_refuses(box: Box):
    (box.home / ".local/share/regula-shim/shim.json").unlink()
    assert "could not evaluate the gate" in box.refused("git commit -q --allow-empty -m x")
    assert "could not evaluate the gate" in box.refused("gh pr merge 5", GREEN="1")
    box.passes("git status")


def test_failing_gh_refuses(box: Box):
    assert "could not evaluate the gate" in box.refused("gh pr merge 5", GH_BROKEN="1")


def test_install_links_and_can_be_repeated(box: Box):
    target = box.home / ".local/share/regula-shim/shim.sh"
    assert box.install().returncode == 0
    for name in ("gh", "git"):
        link = box.home / ".local/bin" / name
        assert link.is_symlink() and link.resolve() == target.resolve()
    assert os.access(target, os.X_OK)
    (box.work / "n.py").write_text(MARKER)
    box.refused("git add n.py && git commit -qm x")


@pytest.mark.parametrize("name", ["gh", "git"])
def test_install_keeps_a_foreign_program(box: Box, tmp_path: Path, name: str):
    home = tmp_path / "other"
    foreign = home / ".local/bin" / name
    foreign.parent.mkdir(parents=True)
    foreign.write_text("mine\n")
    result = box.install(home)
    assert result.returncode == 1
    assert "is not this wrapper" in result.stderr
    assert foreign.read_text() == "mine\n"
    # refused before anything was installed
    assert list(foreign.parent.iterdir()) == [foreign]
    assert not (home / ".local/share/regula-shim").exists()


def test_removing_the_links_restores_the_real_programs(box: Box):
    (box.work / "n.py").write_text(MARKER)
    box.passes(
        "rm ~/.local/bin/gh ~/.local/bin/git; hash -r; "
        "git add n.py && git commit -qm x && gh pr merge 5"
    )
    assert box.ran.exists()
    assert box.out("command -v git gh").split() == [f"{box.real}/git", f"{box.real}/gh"]


def test_commit_through_an_alias_of_an_alias_is_refused(box: Box):
    box.out("git config alias.ci commit && git config alias.cc ci")
    (box.work / "n.py").write_text(MARKER)
    box.out("git add n.py")
    assert "commit blocked" in box.refused("git cc -qm x")


def test_alias_loop_ends_with_the_error_from_git(box: Box):
    box.out("git config alias.a b && git config alias.b a")
    result = box.sh("git a")
    assert result.returncode != 0
    assert "alias loop" in result.stderr
    assert "regula:" not in result.stderr


MERGE_MUTATION = "mutation{mergePullRequest(input:{}){clientMutationId}}"


@pytest.mark.parametrize(
    "query, refused",
    [
        ('mutation { x(a: "b\n) mergePullRequest }', True),
        ('mutation { x(a: "b) mergePullRequest }', True),
        ("# mergePullRequest\n{viewer{login}}", False),
    ],
    ids=["unclosed-quote", "unclosed-quote-same-line", "comment"],
)
def test_graphql_merge_after_an_unclosed_quote_is_refused(query: str, refused: bool):
    assert (shim._api(["graphql", "-f", f"query={query}"]) is not None) is refused


def test_graphql_query_of_many_escaped_quotes_is_checked_fast():
    query = '\\"' * 100000
    start = time.process_time()
    assert shim._api(["graphql", "-f", f"query={query}"]) is None
    assert time.process_time() - start < 5


def write_query(box: Box, command: str, query: str):
    # --input takes the whole JSON body, -F query=@ only the query
    (box.work / "q").write_text(json.dumps({"query": query}) if "--input" in command else query)


@pytest.mark.parametrize("command", ["gh api graphql -F query=@q", "gh api graphql --input q"])
def test_graphql_merge_read_from_a_file_is_refused(box: Box, command: str):
    write_query(box, command, MERGE_MUTATION)
    assert "not gh api" in box.refused(command, GREEN="1")


@pytest.mark.parametrize("command", ["gh api graphql -F query=@q", "gh api graphql --input q"])
def test_graphql_read_query_from_a_file_passes(box: Box, command: str):
    write_query(box, command, "query{viewer{login}}")
    box.passes(command)
    assert box.ran.exists()


@pytest.mark.parametrize("command", ["gh api graphql -F query=@-", "gh api graphql --input -"])
def test_graphql_query_from_stdin_is_refused(box: Box, command: str):
    assert "from stdin" in box.refused(f"echo '{MERGE_MUTATION}' | {command}", GREEN="1")


def test_install_keeps_a_foreign_dangling_link(box: Box, tmp_path: Path):
    home = tmp_path / "other"
    link = home / ".local/bin/git"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "nowhere")
    result = box.install(home)
    assert result.returncode == 1
    assert "is not this wrapper" in result.stderr
    assert link.readlink() == tmp_path / "nowhere"
    assert not (home / ".local/share/regula-shim").exists()


READ_QUERY = "query{viewer{login}}"


@pytest.mark.parametrize("option", ["--input ", "-F query=@"])
def test_graphql_query_from_a_pipe_is_refused(box: Box, option: str):
    error = box.refused(f"gh api graphql {option}<(echo '{READ_QUERY}')", GREEN="1")
    assert "only from an argument or a regular file, not from /dev/fd/" in error


def test_graphql_field_other_than_the_query_arrives_intact(box: Box):
    seen = box.home / "field"
    box.passes(
        f"gh api graphql -f query='{READ_QUERY}' -F b=@<(echo the-field)", GH_FIELD=str(seen)
    )
    assert seen.read_text() == "the-field\n"


@pytest.mark.parametrize(
    "command",
    [
        f"gh api graphql -f query='{READ_QUERY}' -f q=@me",
        "gh api graphql -F query=@'my query'",
        """gh api graphql -f query='mutation{addComment(input:{body:"mergePullRequest"}){x}}'""",
        f"gh api graphql -f query=$'# mergePullRequest\\n{READ_QUERY}'",
        "gh api repos/o/r/issues/5/comments -f body=mergePullRequest",
        "gh api -X GET repos/o/r/pulls -f state=open",
        "gh api repos/o/r/issues/5/comments -f body='see https://github.com/o/r/pulls'",
    ],
    ids=[
        "at-sign-raw-field",
        "file-name-with-space",
        "graphql-string",
        "graphql-comment",
        "rest-comment-mutation-name",
        "rest-get-with-field",
        "rest-comment-pulls-url",
    ],
)
def test_gh_api_read_or_comment_passes(box: Box, command: str):
    (box.work / "my query").write_text(READ_QUERY)
    box.passes(command)
    assert box.ran.exists()


@pytest.mark.parametrize(
    "command",
    [
        *(
            f"gh api graphql -f query='mutation{{{name}(input:{{}}){{clientMutationId}}}}'"
            for name in ("mergePullRequest", "createPullRequest", "enablePullRequestAutoMerge")
        ),
        "gh api -X PUT repos/o/r/pulls/5/merge",
        "gh api -X=PUT repos/o/r/pulls/5/merge",
        "gh api -iXPUT repos/o/r/pulls/5/merge",
    ],
)
def test_gh_api_pr_write_is_refused(box: Box, command: str):
    assert "not gh api" in box.refused(command, GREEN="1")


@pytest.mark.parametrize(
    "command",
    ["gh pr merge 5 -b $'\\ue000'", "echo c >> a.py && git commit -qam $'\\ue000'"],
    ids=["pr-merge", "commit"],
)
def test_private_use_character_is_refused(box: Box, command: str):
    error = box.refused(command, GREEN="1", LC_ALL="C.UTF-8")
    assert "private-use characters" in error


def test_alias_after_repo_option_is_checked_as_pr_merge(box: Box):
    assert "t/review" in box.refused("gh -R o/r m 5")


def test_alias_with_a_positional_parameter_is_checked_as_pr_merge(box: Box):
    assert "t/review" in box.refused("gh mm 5")
    box.calls.unlink()
    box.passes("gh mm 5", GREEN="1")
    assert '["pr", "view", "5"' in box.calls.read_text()


@pytest.mark.parametrize(
    ("command", "subject"),
    [
        ("git commit -q -m x", "x"),
        ("git commit -qm x", "x"),
        ("git hermes-commit -q -m x", "x"),
        ("git hermes-commit -qm x", "x"),
        # an `a` inside an attached value is not -a
        ("git commit -q -mbanana", "banana"),
        ("git commit -q -unormal -m x", "x"),
        ("git commit -q -uall -m x", "x"),
    ],
)
def test_commit_ignores_a_marker_left_out_of_the_stage(box: Box, command: str, subject: str):
    (box.work / "a.py").write_text(MARKER)
    (box.work / "clean.py").write_text("x = 1\n")
    box.out("git add clean.py")
    box.passes(command)
    assert box.out("git log -1 --format=%s").strip() == subject


@pytest.mark.parametrize(
    "command", ["git commit -qam x", "git commit -qm x n.py", "git commit -mt n.py"]
)
def test_commit_that_takes_the_working_tree_sees_the_marker(box: Box, command: str):
    (box.work / "n.py").write_text("x = 1\n")
    box.out("git add n.py && git commit -qm clean")
    (box.work / "n.py").write_text(MARKER)
    assert "commit blocked" in box.refused(command)


@pytest.mark.parametrize(
    "command",
    [
        "git --attr-source HEAD push -q",
        "git -C .git push -q",
        'cd / && git --git-dir="$OLDPWD/.git" push -q',
        'git clone -q ../remote.git ../other && cd ../other && git --git-dir="$OLDPWD/.git" push -q',
    ],
    ids=["attr-source", "inside-git-dir", "git-dir-from-outside", "git-dir-from-another-clone"],
)
def test_push_with_unbooked_marker_is_refused_through_git_options(box: Box, command: str):
    (box.work / "n.py").write_text(MARKER)
    box.out("git add n.py && git commit -qm marked")
    # a relative remote would not resolve from outside the clone, hiding a push that got through
    box.out('git remote set-url origin "$PWD/../remote.git"')
    assert "push blocked" in box.refused(command)


def test_install_can_be_repeated_under_a_symlinked_home(box: Box, tmp_path: Path):
    real, home = tmp_path / "real-home", tmp_path / "linked-home"
    real.mkdir()
    home.symlink_to(real)
    for _ in range(2):
        result = box.install(home)
        assert result.returncode == 0, result.stderr
    assert (home / ".local/bin/git").resolve() == real / ".local/share/regula-shim/shim.sh"


def test_install_keeps_the_agent_dir(box: Box):
    assert box.install(REGULA_AGENT_DIR=".zed").returncode == 0
    (box.work / "n.py").write_text(MARKER)
    (box.work / ".zed").mkdir()
    (box.work / ".zed/pending.md").write_text("- [ ] 2026-01-01 n.py:1: later\n")
    box.passes("git add . && git commit -qm booked && git push -q")


def test_commit_pathspec_from_file_sees_the_marker(box: Box):
    (box.work / "n.py").write_text("x = 1\n")
    box.out("git add n.py && git commit -qm clean")
    (box.work / "n.py").write_text(MARKER)
    (box.work / "list").write_text("n.py\n")
    assert "commit blocked" in box.refused("git commit -qm x --pathspec-from-file=list")


MERGE_BODY = json.dumps({"query": MERGE_MUTATION})


@pytest.mark.parametrize(
    ("files", "command", "why"),
    [
        ({}, "gh api -i=t repos/o/r/pulls/5/merge -X PUT", "not gh api"),
        # a file named `-` must not stand in for stdin
        (
            {"-": json.dumps({"query": READ_QUERY})},
            f"echo '{MERGE_BODY}' | gh api graphql --input -",
            "not from stdin",
        ),
        # a carriage return ends a GraphQL comment
        ({}, f"gh api graphql -f query=$'#\\r{MERGE_MUTATION}'", "not gh api"),
        ({"q": "\ufeff" + MERGE_BODY}, "gh api graphql --input q", "PR blocked"),
        (
            {},
            "gh api graphql -f query='mutation{revertPullRequest(input:{}){clientMutationId}}'",
            "not gh api",
        ),
    ],
    ids=["include-false", "stdin-with-a-dash-file", "cr-comment", "bom-body", "revert-mutation"],
)
def test_gh_api_disguised_pr_write_is_refused(box: Box, files: dict, command: str, why: str):
    for name, text in files.items():
        (box.work / name).write_text(text, encoding="utf-8")
    assert why in box.refused(command, GREEN="1")


def test_gh_pr_revert_is_refused_even_with_verdicts(box: Box):
    assert "gh pr revert opens a PR" in box.refused("gh pr revert 5", GREEN="1")


# `gh alias list` as gh prints it
@pytest.mark.parametrize(
    ("aliases", "command"),
    [
        ('"on": pr merge', "gh on 5"),
        ("m1: pr merge\nq1: m1 --squash", "gh q1 5"),
        ("issue zz: pr merge", "gh issue zz 5"),
        ("pr zz: pr merge", "gh pr zz 5"),
        ("zc: 'pr merge --subject \"a: b\"'", "gh zc 5"),
    ],
    ids=["quoted-key", "alias-of-alias", "under-issue", "under-pr", "quoted-value"],
)
def test_gh_alias_of_a_merge_is_checked(box: Box, aliases: str, command: str):
    assert "t/review" in box.refused(command, GH_ALIASES=aliases)


def test_unlisted_gh_aliases_refuse(box: Box):
    error = box.refused("gh m 5", GREEN="1", GH_ALIAS_BROKEN="1")
    assert "cannot read the gh alias m" in error


# a relative remote would not resolve from outside the clone, hiding a push that got through
ABSOLUTE_REMOTE = 'git remote set-url origin "$PWD/../remote.git"'
MARKED = f"git add n.py && git commit -qm marked && {ABSOLUTE_REMOTE}"
MARKED_WORKTREE = (
    f"{ABSOLUTE_REMOTE} && git worktree add -q ../wt -b g && cp n.py ../wt/ && cd ../wt"
    " && git add n.py && git commit -qm marked"
)
OTHER_CLONE = "git clone -q ../remote.git ../other && cd ../other && "
BARE = "git clone -q --bare . ../b.git"
MIRROR = "git clone -q --mirror . ../b.git"
PUSH_B = 'git -C ../b.git push -q "$PWD/../remote.git" '
# a git folder that sits beside its files, as dotfiles repos do
DOTFILES = (
    "git init -q -b main --bare ../dot.git && mkdir ../h && cd ../h && cp ../work/{} rc.py"
    " && export GIT_DIR=../dot.git && git config user.name t && git config user.email t@e"
    " && git --work-tree=. add rc.py && git --work-tree=. commit -qm x"
)
DOTFILES_PUSH = (
    "cd ../h && git --git-dir=../dot.git --work-tree=. push -q ../remote.git HEAD:refs/heads/z"
)


# the marked commit leaves every branch and stays only in the tag
MARKED_TAG = f"{MARKED} && git tag t1 && git reset -q --hard HEAD~"
MARKED_ANNOTATED_TAG = f"{MARKED} && git tag -a t1 -m n && git reset -q --hard HEAD~"
# these mark a.py on top of pushed history, where the ledger is counted per file
MARK_A = "cat n.py >> a.py && git commit -qam marked"
OPEN_LINE = "- [ ] 2026-01-01 a.py:1: later"
BOOK_A = (
    f"mkdir -p docs && echo '{OPEN_LINE}' >> docs/pending.md && git add docs && git commit -qm book"
)
RESOLVE_A = (
    "mkdir -p docs && echo '- [x] 2026-01-01 a.py:1: done' >> docs/pending.md"
    " && git add docs && git commit -qm done"
)
PUSH_F = PUSH_B + "f:refs/heads/z"
SHELL_ALIAS = f"{ABSOLUTE_REMOTE} && {MARK_A} && git config alias.zz "
FEWER = "has fewer open lines than shortcuts"
MANY = "may run its arguments; use git commit, git push or git hermes-commit directly"
UNREAD = "could not read the command"
MARKED_CONFIG = f"{ABSOLUTE_REMOTE} && {MARK_A} && git config "


def forwarder(body: str) -> str:
    return shlex.quote("!f() { " + body + ' "$@"; }; f')


# writes a commit-msg hook that runs the message file
HOOK = "mkdir ../h; printf '#!/bin/sh\\nsh \"$1\"\\n' > ../h/commit-msg; chmod +x ../h/commit-msg; "


@pytest.mark.parametrize(
    ("setup", "command", "why"),
    [
        (MARKED_WORKTREE, "git -C .git/worktrees/wt push -q origin g", "ledger"),
        (
            MARKED_WORKTREE,
            'cd / && git --git-dir="$OLDPWD/.git/worktrees/wt" push -q origin g',
            "ledger",
        ),
        (
            MARKED_WORKTREE,
            OTHER_CLONE + 'git --git-dir="$OLDPWD/.git/worktrees/wt" push -q origin g',
            "ledger",
        ),
        (
            MARKED,
            'git clone -q --bare . ../b.git && cd / && git --git-dir="$OLDPWD/../b.git" '
            'push -q "$OLDPWD/../remote.git" f',
            "ledger",
        ),
        # the marked branch sorts last, so reading only the first branch is not enough
        (
            f"{MARKED} && git branch -m z && git switch -q -c other HEAD~ && {MIRROR}",
            PUSH_B + "--mirror",
            "ledger",
        ),
        (DOTFILES.format("n.py"), DOTFILES_PUSH, "ledger"),
        ("true", "cd / && git push", "this gate reads a clone; run it inside one"),
        (MARKED, OTHER_CLONE + 'GIT_DIR="$OLDPWD/.git" git push -q origin f', "ledger"),
        (MARKED, "git -c alias.zz.command=push zz -q", "ledger"),
        (MARKED, "git --shallow-file '' push -q", "ledger"),
        (
            MARKED + " && git config alias.zz '!f() { git ${1} -q; }; f'",
            "git zz push",
            MANY,
        ),
        (
            MARKED + " && git config alias.zz '!git \"$1\" -q; :'",
            "git zz push",
            MANY,
        ),
        (f"{MARKED_TAG} && {BARE}", PUSH_B + "t1", "ledger"),
        (f"{MARKED_ANNOTATED_TAG} && {BARE}", PUSH_B + "t1", "ledger"),
        (
            SHELL_ALIAS + """'!sh -c "$@"'""",
            "git zz 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!"$@"'""",
            "git zz sh -c 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!$SHELL -c "$@"'""",
            "SHELL=/bin/bash git zz 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!"$@"'""",
            "printf 'git $1' > ../run; chmod +x ../run; git zz ../run push '$1'",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!trap "$@" EXIT; set -- push; :'""",
            "git zz 'git $1; : push' push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!f() { eval git commit --allow-empty "$@"; }; f'""",
            "git zz -qm 'x; git $1' push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!git commit -q --allow-empty -m x; $SHELL -c'""",
            "SHELL=/bin/bash git zz 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!git commit -q --allow-empty -m x; sh -c'""",
            "git zz 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!git commit -q --allow-empty -m "$("$@")"'""",
            "git zz bash -c 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + """'!git commit -q --allow-empty -m "$1"'""",
            "git zz push",
            MANY,
        ),
        (
            f"{ABSOLUTE_REMOTE} && {BOOK_A} && {MARK_A} && git push -q && {MARK_A} && {BARE}",
            PUSH_F,
            FEWER,
        ),
        (f"{ABSOLUTE_REMOTE} && {RESOLVE_A} && {MARK_A} && {BARE}", PUSH_F, FEWER),
        # the ledger of one tip must not count for another
        (
            f"{ABSOLUTE_REMOTE} && {MARK_A} && git switch -q -c other HEAD~ && {BOOK_A} && {BARE}",
            PUSH_F,
            "needs a ledger line and",
        ),
        # the clean tip is newer, so git lists it before the marked one
        (
            f"{ABSOLUTE_REMOTE} && {MARK_A} && git switch -q -c other HEAD~ && echo z >> a.py"
            f" && GIT_COMMITTER_DATE=2030-01-01T00:00:00Z git commit -qam clean && {BARE}",
            PUSH_F,
            "needs a ledger line and",
        ),
        (SHELL_ALIAS + forwarder("git -c\neval push"), "git zz '; git $2 #' push", MANY),
        (
            SHELL_ALIAS + forwarder("git -c core.editor=sh commit --allow-empty -e"),
            "git zz -m 'git $1 push' -m push",
            MANY,
        ),
        (
            SHELL_ALIAS + forwarder("git commit") + "$'\\n'",
            "git zz sh -c 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + forwarder("git commit-x") + " && git config alias.commit-x '!sh -c'",
            "git zz 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + forwarder("git -c x.y=' commit' q") + " && git config alias.q '!sh -c'",
            "git zz 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + forwarder("git -c core.hooksPath=../h commit --allow-empty"),
            HOOK + "git zz -m 'git $1 push' -m push",
            MANY,
        ),
        (SHELL_ALIAS + "$'!git commit\\n'", "git zz sh -c 'git $1' x push", MANY),
        (
            MARKED_CONFIG + "alias.zz.command $'!git commit\\n'",
            "git zz sh -c 'git $1' x push",
            MANY,
        ),
        (
            SHELL_ALIAS + "$'!git commit\\r' && git config $'alias.commit\\r.command' '!sh -c'",
            "git zz 'git $1' x push",
            MANY,
        ),
        (SHELL_ALIAS + "'!git -C . commit'", "git zz --allow-empty -m 'costs $1' -m push", MANY),
        (f"{MARKED} && git config alias.zz '!git push'", "git zz -o 'x $1' push", "push blocked"),
        (SHELL_ALIAS + "$'!cat <<E\\r\\nx\\r\\nE\\r\\ngit push;\\r\\nE\\n:'", "git zz", "ledger"),
        (SHELL_ALIAS + "$'!echo a\\r# ; git push'", "git zz", UNREAD),
        (SHELL_ALIAS + shlex.quote("!echo a\r\\\n# ; git push"), "git zz", UNREAD),
        (SHELL_ALIAS + shlex.quote("!cat <<$'\\x45'\nx\nE\ngit push\nx45\n:"), "git zz", UNREAD),
        (SHELL_ALIAS + shlex.quote("!cat << \\\n E\nE\ngit push\n\n:"), "git zz", UNREAD),
        (SHELL_ALIAS + shlex.quote("!X=1\r2 git push"), "git zz", UNREAD),
        (SHELL_ALIAS + shlex.quote("!git -c a.b=x\ry push"), "git zz", UNREAD),
        (
            SHELL_ALIAS
            + shlex.quote("!echo \"$(cat <<'E'\nx\nE)\"\ngit push\necho \"$(cat <<'E'\ny\nE\n)\""),
            "git zz",
            "ledger",
        ),
        (SHELL_ALIAS + shlex.quote("!cat <<- $'\\x45'\nx\nE\ngit push\nx45\n:"), "git zz", UNREAD),
        (SHELL_ALIAS + shlex.quote("!cat <<- \\\n E\nE\ngit push\n\n:"), "git zz", UNREAD),
    ],
    ids=[
        "worktree-by-C",
        "worktree-by-git-dir",
        "worktree-from-another-clone",
        "bare-clone",
        "mirror-marked-in-another-branch",
        "dotfiles",
        "outside-a-clone",
        "git-dir-variable",
        "alias-subsection",
        "shallow-file",
        "shell-alias-braced-argument",
        "shell-alias-quoted-argument",
        "bare-marked-only-in-a-tag",
        "bare-marked-only-in-an-annotated-tag",
        "shell-alias-sh-c-argument",
        "shell-alias-runs-its-arguments",
        "shell-alias-shell-variable",
        "shell-alias-script-file",
        "shell-alias-trap",
        "shell-alias-eval-commit",
        "shell-alias-commit-then-shell-variable",
        "shell-alias-commit-then-sh",
        "shell-alias-substitution",
        "shell-alias-positional-message",
        "bare-old-line-new-marker",
        "bare-only-a-resolved-line",
        "bare-line-only-in-another-branch",
        "bare-marked-tip-listed-second",
        "shell-alias-newline-after-c",
        "shell-alias-editor",
        "shell-alias-function-newline-at-end",
        "shell-alias-commit-prefixed-alias",
        "shell-alias-quoted-config-value",
        "shell-alias-hooks-path",
        "plain-commit-newline-at-end",
        "subsection-commit-newline-at-end",
        "plain-commit-cr-at-end",
        "commit-with-C",
        "plain-push-reads-the-ledger",
        "shell-alias-crlf-heredoc",
        "shell-alias-hash-after-cr",
        "shell-alias-hash-after-continued-cr",
        "shell-alias-ansi-heredoc-delimiter",
        "shell-alias-continued-heredoc-delimiter",
        "shell-alias-assignment-with-cr",
        "shell-alias-config-value-with-cr",
        "shell-alias-heredoc-closed-by-paren",
        "shell-alias-dash-ansi-delimiter",
        "shell-alias-dash-continued-delimiter",
    ],
)
def test_marked_push_in_disguise_is_refused(box: Box, setup: str, command: str, why: str):
    (box.work / "n.py").write_text(MARKER)
    box.out(setup)
    assert why in box.refused(command)


def test_push_of_a_clean_clone_from_a_marked_one_passes(box: Box):
    box.out(f"git clone -q . ../clean && cd ../clean && {ABSOLUTE_REMOTE}")
    (box.work / "n.py").write_text(MARKER)
    box.out(MARKED)
    box.passes("git --git-dir=../clean/.git push -q origin f:refs/heads/z")
    assert "refs/heads/z" in box.out("git ls-remote origin")


CLEAN = f"{ABSOLUTE_REMOTE} && echo z >> a.py && git commit -qam clean"
BOOKED = (
    f"{ABSOLUTE_REMOTE} && mkdir docs && echo '- [ ] 2026-01-01 n.py:1: later' > docs/pending.md"
    " && git add docs n.py && git commit -qm booked"
)


@pytest.mark.parametrize(
    ("setup", "command"),
    [
        (f"{CLEAN} && {BARE}", PUSH_B + "HEAD:refs/heads/z"),
        (f"{CLEAN} && {MIRROR}", PUSH_B + "--mirror"),
        (DOTFILES.format("a.py"), DOTFILES_PUSH),
        (f"{BOOKED} && {BARE}", PUSH_B + "HEAD:refs/heads/z"),
        (f"{CLEAN} && git tag t1 && git tag -a t2 -m n && {BARE}", PUSH_B + "t1 t2"),
        (f"{ABSOLUTE_REMOTE} && {BOOK_A} && {MARK_A} && {BOOK_A} && {MARK_A} && {BARE}", PUSH_F),
        # a plain clone knows what is new, so one line per file is enough there
        (f"{ABSOLUTE_REMOTE} && {BOOK_A} && {MARK_A} && {MARK_A}", "git push -q"),
    ],
    ids=[
        "bare",
        "mirror",
        "dotfiles",
        "bare-booked",
        "bare-tags",
        "bare-two-markers-two-lines",
        "plain-two-markers-one-line",
    ],
)
def test_clean_push_without_a_plain_clone_passes(box: Box, setup: str, command: str):
    (box.work / "n.py").write_text(MARKER)
    box.out(setup)
    before = box.out("git ls-remote origin")
    box.passes(command)
    assert box.out("git ls-remote origin") != before


def test_push_from_a_bare_clone_without_refs_passes(box: Box):
    box.out(f"{ABSOLUTE_REMOTE} && git init -q --bare ../b.git")
    box.passes(PUSH_B + "--mirror --dry-run")


# a folder with the files of the clone and no .git
PLAIN = "mkdir ../plain && cp a.py ../plain/"
LINKED = "git worktree add -q ../wt -b g"


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "clean"])
@pytest.mark.parametrize(
    ("setup", "target", "command"),
    [
        (
            PLAIN,
            "../plain/a.py",
            'GIT_DIR="$PWD/.git" GIT_WORK_TREE="$PWD/../plain" git commit -qam x',
        ),
        (
            PLAIN,
            "../plain/a.py",
            'git --git-dir="$PWD/.git" --work-tree="$PWD/../plain" commit -qam x',
        ),
        (PLAIN, "../plain/a.py", 'cd ../plain && GIT_DIR="$OLDPWD/.git" git commit -qam x'),
        ("mkdir d", "a.py", "cd d && git commit -qam x"),
        (LINKED, "../wt/a.py", "cd ../wt && git commit -qam x"),
        (
            f"{PLAIN} && cp -r .git ../dot.git",
            "../plain/a.py",
            'git --git-dir="$PWD/../dot.git" --work-tree="$PWD/../plain" commit -qam x',
        ),
    ],
    ids=["env", "options", "git-dir-only", "subfolder", "linked-worktree", "git-dir-elsewhere"],
)
def test_commit_checks_the_files_it_takes(
    box: Box, setup: str, target: str, command: str, marked: bool
):
    box.out(f"{ABSOLUTE_REMOTE} && {setup}")
    with (box.work / target).open("a") as fh:
        fh.write(MARKER if marked else "x = 1\n")
    if marked:
        assert "commit blocked" in box.refused(command)
    else:
        box.passes(command)
        git_dirs = [d for d in (".git", "../dot.git") if (box.work / d).is_dir()]
        logs = "".join(box.out(f"git --git-dir={d} log --all --format=%s") for d in git_dirs)
        assert "x" in logs.splitlines()


def configured(name: str = "Nyra") -> str:
    """Shell text that installs hermes-commit with the real installer, in the Box HOME."""
    identity = shlex.join([sys.executable, str(GIT_IDENTITY), "--coauthor-name", name])
    return (
        # the alias of SETUP is local and would hide the installed one
        "git config --unset alias.hermes-commit && git config --global user.name t"
        f" && git config --global user.email t@e && {identity} --coauthor-email 1+a@b.c"
    )


PLAIN_ALIAS = "git config alias.hc '!git commit'"
# `$1` here is text: these aliases do not run their arguments
DOLLAR = "-q --allow-empty -m 'run x.sh, costs $1' -m push"


@pytest.mark.parametrize(
    ("setup", "command"),
    [
        (configured(), f"git hermes-commit {DOLLAR}"),
        (configured("Ny'ra (bot)"), f"git hermes-commit {DOLLAR}"),
        (configured(" Nyra "), f"git hermes-commit {DOLLAR}"),
        (PLAIN_ALIAS, f"git hc {DOLLAR}"),
        ("git config alias.hc.command '!git commit'", f"git hc {DOLLAR}"),
        # without `$1` in its text or arguments any alias may take these words
        (
            "git config alias.hc '!git -C . commit'",
            "git hc -q --allow-empty -m 'run x.sh, costs 1' -m push",
        ),
    ],
    ids=["configured", "quoted-name", "spaced-name", "plain", "subsection", "no-positional"],
)
def test_shell_alias_forwarding_its_arguments_passes(box: Box, setup: str, command: str):
    box.out(setup)
    box.passes(command)
    assert box.out("git log -1 --format=%s").strip().startswith("run x.sh, costs ")


@pytest.mark.parametrize(
    "change",
    [
        "git config --global hermes.coauthorName Other",
        """git config --global alias.hermes-commit "$(git config alias.hermes-commit)"$'\\n'""",
        """git config --global alias.hermes-commit "$(git config alias.hermes-commit)"$'\\r'""",
    ],
    ids=["another-name", "newline-at-end", "cr-at-end"],
)
def test_changed_hermes_commit_alias_is_refused(box: Box, change: str):
    box.out(f"{configured()} && {change}")
    assert MANY in box.refused(f"git hermes-commit {DOLLAR}")


@pytest.mark.parametrize(
    ("setup", "command"),
    [(configured(), "git hermes-commit"), (PLAIN_ALIAS, "git hc")],
    ids=["configured", "plain"],
)
def test_marked_commit_through_a_forwarding_alias_is_refused(box: Box, setup: str, command: str):
    box.out(setup)
    (box.work / "a.py").write_text(MARKER)
    assert "commit blocked" in box.refused(f"{command} -qam 'costs $1'")


# an alias that commits and pushes, run with its files taken from ../plain
COMMIT_PUSH = (
    f"{ABSOLUTE_REMOTE} && git config alias.cp"
    " '!git commit -qm x && git push -q origin HEAD:refs/heads/z'"
)
STAGE_PLAIN = (
    "mkdir -p ../plain && cp a.py ../plain && echo z >> ../plain/a.py"
    " && git --work-tree=../plain add a.py"
)
ELSEWHERE_ENV = 'GIT_DIR="$PWD/.git" GIT_WORK_TREE="$PWD/../plain" git cp'
ELSEWHERE_OPTIONS = 'git --git-dir="$PWD/.git" --work-tree="$PWD/../plain" cp'
IGNORE_OWN = "echo .nyra/ >> .git/info/exclude"


@pytest.mark.parametrize("command", [ELSEWHERE_ENV, ELSEWHERE_OPTIONS], ids=["env", "options"])
@pytest.mark.parametrize(
    ("ledger", "passes"),
    [
        (
            f"{IGNORE_OWN} && {MARK_A} && mkdir -p ../plain/.nyra"
            f" && echo '{OPEN_LINE}' > ../plain/.nyra/pending.md",
            False,
        ),
        (
            f"mkdir .nyra && echo '{OPEN_LINE}' > .nyra/pending.md && {IGNORE_OWN} && {MARK_A}",
            True,
        ),
        (f"{BOOK_A} && {MARK_A}", True),
    ],
    ids=["only-in-the-other-folder", "ignored-only-in-the-clone", "tracked-absent-there"],
)
def test_push_after_commit_elsewhere_reads_the_ledger_of_the_clone(
    box: Box, ledger: str, passes: bool, command: str
):
    (box.work / "n.py").write_text(MARKER)
    box.out(f"{COMMIT_PUSH} && {ledger} && {STAGE_PLAIN}")
    if passes:
        box.passes(command)
        assert "refs/heads/z" in box.out("git ls-remote origin")
    else:
        assert "push blocked" in box.refused(command)


@pytest.mark.parametrize("command", [ELSEWHERE_ENV, ELSEWHERE_OPTIONS], ids=["env", "options"])
def test_marked_commit_elsewhere_through_an_alias_is_refused(box: Box, command: str):
    (box.work / "n.py").write_text(MARKER)
    box.out(
        f"{COMMIT_PUSH} && mkdir ../plain && cat a.py n.py > ../plain/a.py"
        " && git --work-tree=../plain add a.py"
    )
    assert "commit blocked" in box.refused(command)


def test_install_keeps_saved_values_until_new_ones_come(box: Box):
    saved = box.home / ".local/share/regula-shim/shim.json"
    for env, want in [
        ({"REGULA_AGENT_DIR": ".zed", "REGULA_OWNERS": "acme"}, [".zed", "acme"]),
        ({}, [".zed", "acme"]),
        ({"REGULA_AGENT_DIR": ".other", "REGULA_OWNERS": "globex"}, [".other", "globex"]),
    ]:
        assert box.install(**env).returncode == 0
        conf = json.loads(saved.read_text())
        assert [conf["REGULA_AGENT_DIR"], conf["REGULA_OWNERS"]] == want


@pytest.mark.parametrize(
    "command",
    [
        "gh api -X PUT repos/o/r/pulls/5/%6Derge",
        "gh api -X GET repos/o/r/pulls/5/merge -X PUT",
        # nothing after `--` is a flag, so this GET does not override the PUT
        "gh api -X PUT -- repos/o/r/pulls/5/merge -X GET",
    ],
    ids=["percent-encoded", "last-method-wins", "flag-after-double-dash"],
)
def test_gh_api_merge_spelled_differently_is_refused(box: Box, command: str):
    assert "not gh api" in box.refused(command, GREEN="1")


@pytest.mark.parametrize(
    ("aliases", "why"),
    [
        ('zz: "pr merge"', "t/review"),
        ("zz: |-\n    pr merge", "cannot read the gh alias zz"),
    ],
    ids=["double-quoted", "block"],
)
def test_gh_alias_in_another_yaml_form_is_not_skipped(box: Box, aliases: str, why: str):
    assert why in box.refused("gh zz 5", GH_ALIASES=aliases)


def test_pr_merge_outside_a_clone_is_refused(box: Box):
    assert "run it inside one" in box.refused("cd / && gh pr merge 5", GREEN="1")


def test_repo_option_wins_over_gh_repo_variable(box: Box):
    box.passes("GH_REPO=a/b gh -R o/r pr merge 5", GREEN="1")
    assert '"o=o", "-f", "n=r"' in box.calls.read_text()


def test_option_value_named_like_a_builtin_does_not_hide_the_push(box: Box):
    # shim.sh lets builtins straight through, so it must skip the value of --attr-source
    (box.work / "n.py").write_text(MARKER)
    box.out("git add n.py && git commit -qm marked && git branch status")
    assert "push blocked" in box.refused("git --attr-source status push -q")


# ---- a repository of another owner, simulated by git itself ----

FOREIGN = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}  # Box.env already sets GIT_CONFIG_NOSYSTEM
# a commit and a branch still to send, so an accepted push moves the remote
TO_SEND = f"{ABSOLUTE_REMOTE} && echo c >> a.py && git commit -qam c && git branch feat && mkdir d"
# the same in a bare clone, whose own origin would be the working clone
BARE_TO_SEND = (
    f'{TO_SEND} && {BARE} && git -C ../b.git remote set-url origin "$PWD/../remote.git"'
    " && git -C ../b.git config push.default current"
)


def assert_foreign(box: Box, command: str, root: Path) -> str:
    error = box.refused(command, **FOREIGN)
    assert "belongs to another user" in error
    allow = f"git config --global --add safe.directory {shlex.quote(str(root.resolve()))}"
    assert f"{allow}\n" in error
    return allow


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin feat",
        'R="$PWD" && cd / && git -C "$R" push',
        "cd d && git push",
        "git -c safe.directory='*' push origin feat",
    ],
    ids=["push", "push-branch", "C-from-outside", "subfolder", "safe-directory-option"],
)
def test_push_in_a_foreign_repo_names_the_owner(box: Box, command: str):
    box.out(TO_SEND)
    assert_foreign(box, command, box.work)
    before = box.refs()
    box.passes(command)  # control: only the owner stood in the way
    assert box.refs() != before


@pytest.mark.parametrize("folder", ["../b.git", "../b.git/refs"], ids=["at-root", "in-refs"])
@pytest.mark.parametrize(
    "push",
    ["git push", "git push origin feat", "git -c safe.directory='*' push origin feat"],
    ids=["push", "push-branch", "safe-directory-option"],
)
def test_push_in_a_foreign_bare_names_its_root(box: Box, folder: str, push: str):
    box.out(BARE_TO_SEND)
    command = f"cd {folder} && {push}"
    assert_foreign(box, command, box.work.parent / "b.git")
    before = box.refs()
    box.passes(command)
    assert box.refs() != before


def test_refusal_runs_nothing_the_foreign_bare_names(box: Box):
    box.out(BARE_TO_SEND)
    root = box.work.parent
    markers = {name: root / name for name in ("fsmonitor", "hook", "alias")}
    (root / "hk").mkdir()
    (root / "hk/pre-push").write_text(f"#!/bin/sh\ntouch {markers['hook']}\n")
    (root / "hk/pre-push").chmod(0o755)
    for key, value in (
        ("core.fsmonitor", f"touch {markers['fsmonitor']}; false"),
        ("core.hooksPath", str(root / "hk")),
        ("alias.zz", f"!touch {markers['alias']}"),
    ):
        box.out(f"git -C ../b.git config {key} {shlex.quote(value)}")
    for command in ("git push", "git -c safe.directory='*' push origin feat"):
        assert_foreign(box, f"cd ../b.git && {command}", root / "b.git")
    assert not [m for m in markers.values() if m.exists()]
    # control: once the owner is accepted, git runs all three
    box.out("cd ../b.git && git --git-dir=. --work-tree=../work status --porcelain")
    box.passes("cd ../b.git && git push")
    box.out("git -C ../b.git zz")
    assert all(m.exists() for m in markers.values())


def nest_bare(box: Box, outer: str, name: str) -> Path:
    """A bare clone with a branch to send, inside the work tree `work` or the bare `b.git`."""
    box.out(BARE_TO_SEND)
    # receive-pack checks the owner too, and the remote is the user's own
    remote = shlex.quote(str((box.work.parent / "remote.git").resolve()))
    box.out(f"git config --global --add safe.directory {remote}")
    bare = box.work.parent / outer / name
    path = shlex.quote(str(bare))
    box.out(
        f'git clone -q --bare . {path} && git -C {path} remote set-url origin "$PWD/../remote.git"'
    )
    return bare


def assert_sends_feat(box: Box, command: str):
    assert not box.out("git ls-remote origin refs/heads/feat")
    box.passes(command, **FOREIGN)
    sent = box.out("git ls-remote origin refs/heads/feat").split()
    assert sent[:1] == box.out("git rev-parse feat").split()


# GIT_TEST_ASSUME_DIFFERENT_OWNER makes every folder foreign; safe.directory in the Box HOME is
# what makes one of them the user's own
@pytest.mark.parametrize(
    "command",
    [
        "cd {outer} && git --git-dir=mine.git push origin feat",
        'cd {outer} && git --git-dir="$PWD/mine.git" push origin feat',
        "cd {outer} && GIT_DIR=mine.git git push origin feat",
        "git -C {outer} --git-dir=mine.git push origin feat",
    ],
    ids=["relative", "absolute", "GIT_DIR", "C-and-git-dir"],
)
@pytest.mark.parametrize("outer", ["work", "b.git"], ids=["in-foreign-repo", "in-foreign-bare"])
def test_push_of_an_own_bare_nested_in_a_foreign_one_passes(box: Box, outer: str, command: str):
    mine = nest_bare(box, outer, "mine.git")
    box.out(f"git config --global --add safe.directory {shlex.quote(str(mine.resolve()))}")
    assert_sends_feat(box, command.format(outer=f"../{outer}"))


def test_push_of_a_foreign_bare_nested_in_a_foreign_repo_names_the_bare(box: Box):
    theirs = nest_bare(box, "work", "theirs.git")
    command = "git --git-dir=theirs.git push origin feat"
    box.out(assert_foreign(box, command, theirs))
    assert_sends_feat(box, command)


def test_push_in_a_foreign_bare_ending_in_a_space_names_it_whole(box: Box):
    bare = nest_bare(box, ".", "space.git ")
    command = "cd '../space.git ' && git push origin feat"
    box.out(assert_foreign(box, command, bare))
    assert_sends_feat(box, command)


def test_push_in_a_plain_folder_keeps_its_own_refusal(box: Box):
    error = box.refused("mkdir ../plain && cd ../plain && git push", **FOREIGN)
    assert "this gate reads a clone; run it inside one" in error
    assert "another user" not in error


def mixed_folder(box: Box) -> Path:
    """A clone beside `work` with `feat` still to send; `work` and the remote are the user's own."""
    box.out(TO_SEND)
    box.out("cp -a . ../mixed")
    for own in (box.work, box.work.parent / "remote.git"):
        box.out(f"git config --global --add safe.directory {shlex.quote(str(own.resolve()))}")
    return box.work.parent / "mixed"


# safe.directory for `mixed/.git` alone is how the simulation writes an own .git in a folder of
# another owner
@pytest.mark.parametrize(
    "command",
    [
        "git --git-dir=../mixed/.git push origin feat",
        "mkdir ../plain && cd ../plain && git --git-dir=../mixed/.git push origin feat",
        "cd ../mixed && git --git-dir=.git push origin feat",
        "GIT_DIR=../mixed/.git git push origin feat",
        "cd ../mixed && GIT_DIR=.git git push origin feat",
        "mkdir ../plain && cd ../plain && "
        "git --git-dir=../mixed/.git --work-tree=../mixed push origin feat",
        "cd ../mixed && git -c safe.directory='*' push origin feat",
        "git -c safe.directory='*' -C ../mixed push origin feat",
    ],
    ids=[
        "from-own-clone",
        "from-plain-folder",
        "inside",
        "GIT_DIR",
        "GIT_DIR-inside",
        "work-tree",
        "star-inside",
        "star-C",
    ],
)
def test_push_of_an_own_git_dir_in_a_foreign_folder_passes(box: Box, command: str):
    mixed = mixed_folder(box)
    assert_foreign(box, "cd ../mixed && git push origin feat", mixed)
    gitdir = shlex.quote(str(mixed.resolve() / ".git"))
    box.out(f"git config --global --add safe.directory {gitdir}")
    assert_sends_feat(box, command)


@pytest.mark.parametrize(
    "command",
    [
        "git --git-dir=../mixed/.git push origin feat",
        "mkdir -p ../plain && cd ../plain && git --git-dir=../mixed/.git push origin feat",
        "GIT_DIR=../mixed/.git git push origin feat",
    ],
    ids=["from-own-clone", "from-plain-folder", "GIT_DIR"],
)
def test_push_of_a_foreign_git_dir_names_the_folder_git_refuses(box: Box, command: str):
    theirs = mixed_folder(box)
    box.out(assert_foreign(box, command, theirs))
    assert_sends_feat(box, command)


def spaced_clone(box: Box) -> Path:
    """An own clone whose folder ends in a space, with a commit still to send."""
    box.out(TO_SEND)
    box.out("cp -a . '../sp '")
    return box.work.parent / "sp "


def test_push_and_commit_in_an_own_clone_ending_in_a_space_pass(box: Box):
    spaced_clone(box)
    box.passes("cd '../sp ' && git push origin feat")
    sent = box.out("git ls-remote origin refs/heads/feat").split()
    assert sent[:1] == box.out("git rev-parse feat").split()
    head = box.out("git -C '../sp ' rev-parse HEAD")
    box.passes("cd '../sp ' && echo d >> a.py && git commit -qam d")
    assert box.out("git -C '../sp ' rev-parse HEAD") != head


def test_commit_with_unbooked_marker_in_a_clone_ending_in_a_space_is_refused(box: Box):
    clone = spaced_clone(box)
    with (clone / "a.py").open("a") as file:
        file.write(MARKER)
    head = box.out("git -C '../sp ' rev-parse HEAD")
    error = box.refused("cd '../sp ' && git commit -qam marked")
    assert "could not evaluate" not in error
    assert "a shortcut needs a ledger line" in error
    assert box.out("git -C '../sp ' rev-parse HEAD") == head


@pytest.mark.parametrize("folder", ["../b.git", "../b.git/refs"], ids=["at-root", "in-refs"])
def test_pr_create_in_a_foreign_bare_names_its_root(box: Box, folder: str):
    box.out(BARE_TO_SEND)
    command = f"cd {folder} && gh pr create --title t --body b"
    assert_foreign(box, command, box.work.parent / "b.git")
    assert "Traceback" not in box.refused(command, **FOREIGN)


BARE_LAYOUTS = {
    "corebare": "git config core.bare true",
    "dotbare": "mv .git .bare && echo 'gitdir: ./.bare' > .git && git config core.bare true",
}


@pytest.mark.parametrize(
    "command", ["git push", "gh pr create --title t --body b"], ids=["push", "pr"]
)
@pytest.mark.parametrize("kind", BARE_LAYOUTS)
def test_foreign_bare_layout_names_the_repository(box: Box, kind: str, command: str):
    box.out(f"{TO_SEND} && {BARE_LAYOUTS[kind]}")
    box.out(assert_foreign(box, command, box.work))
    allowed = box.sh("git rev-parse --git-dir", **FOREIGN)
    assert allowed.returncode == 0, allowed.stderr


def superproject(folder: Path) -> Path:
    """A clean, pushed ``X``; its submodule ``sub`` holds a commit with an unbooked marker."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "0"}
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]

    def git(cwd, *args):
        command = ["git", "-C", str(cwd), *identity, "-c", "protocol.file.allow=always"]
        subprocess.run([*command, *map(str, args)], check=True, capture_output=True, env=env)

    for name in ("x.git", "m.git"):
        git(folder, "init", "-q", "--bare", "-b", "main", name)
    seed, top = folder / "seed", folder / "X"
    git(folder, "init", "-q", "-b", "main", seed)
    (seed / "a.py").write_text("a\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "b")
    git(seed, "push", "-q", folder / "m.git", "main")
    git(folder, "init", "-q", "-b", "main", top)
    (top / "b.py").write_text("b\n")
    git(top, "submodule", "add", "-q", folder / "m.git", "sub")
    git(top, "add", "-A")
    git(top, "commit", "-qm", "x")
    git(top, "remote", "add", "origin", folder / "x.git")
    git(top, "push", "-q", "-u", "origin", "main")
    git(top, "remote", "set-head", "origin", "main")
    (top / "sub/a.py").write_text("a\n" + MARKER)
    git(top / "sub", "commit", "-qam", "marked")
    return top


@pytest.mark.parametrize("allowed", [False, True], ids=["X-refused", "X-allowed"])
@pytest.mark.parametrize(
    "command",
    [
        "cd {home} && git --git-dir={module} {push}",
        "cd {home} && GIT_DIR={module} git {push}",
        "cd {top} && git --git-dir={module} {push}",
        "cd {top} && GIT_DIR={module} git {push}",
    ],
    ids=["git-dir-outside", "GIT_DIR-outside", "git-dir-from-X", "GIT_DIR-from-X"],
)
def test_push_of_a_foreign_module_git_dir_is_refused(
    box: Box, tmp_path: Path, command: str, allowed: bool
):
    top = superproject(tmp_path).resolve()
    module = top / ".git/modules/sub"
    safe = [tmp_path / "m.git", tmp_path / "x.git", *([top] if allowed else [])]
    for folder in safe:
        box.out(f"git config --global --add safe.directory {shlex.quote(str(folder.resolve()))}")
    command = command.format(
        home=box.home, top=top, module=module, push="push origin HEAD:refs/heads/z"
    )
    error = box.refused(command, **FOREIGN)
    assert "belongs to another user" in error
    assert f"git config --global --add safe.directory {module}\n" in error
    assert f"git config --global --add safe.directory {top}\n" not in error
    remote = f"git --git-dir={tmp_path / 'm.git'} for-each-ref refs/heads/z"
    assert box.out(remote) == ""
    box.passes(command, agent=False, **FOREIGN)  # control: git itself sends it
    assert box.out(remote) != ""
