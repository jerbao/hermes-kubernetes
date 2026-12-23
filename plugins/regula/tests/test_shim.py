"""The gh and git wrapper (shim.sh, shim.py), installed in a throwaway HOME: real git, a local bare
remote and a fake gh."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]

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
    print("m: pr merge\\nmm: pr merge $1 --squash")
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


@pytest.mark.parametrize("command", PR_COMMANDS)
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


@pytest.mark.parametrize("command", ["gh api graphql -F query=@q", "gh api graphql --input q"])
def test_graphql_merge_read_from_a_file_is_refused(box: Box, command: str):
    (box.work / "q").write_text(MERGE_MUTATION)
    assert "gh api" in box.refused(command, GREEN="1")


@pytest.mark.parametrize("command", ["gh api graphql -F query=@q", "gh api graphql --input q"])
def test_graphql_read_query_from_a_file_passes(box: Box, command: str):
    (box.work / "q").write_text("query{viewer{login}}")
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
    "command",
    [
        "git commit -q -m x",
        "git commit -qm x",
        "git hermes-commit -q -m x",
        "git hermes-commit -qm x",
    ],
)
def test_commit_ignores_a_marker_left_out_of_the_stage(box: Box, command: str):
    (box.work / "a.py").write_text(MARKER)
    (box.work / "clean.py").write_text("x = 1\n")
    box.out("git add clean.py")
    box.passes(command)
    assert box.out("git log -1 --format=%s").strip() == "x"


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
