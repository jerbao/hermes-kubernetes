"""regula: gate.where with `~` and push to a new repo / new branch, with real git repos and a bare remote."""

import subprocess

import pytest

import gate
from test_gate import pre, setup
from test_gate_pr import Run, bash_pushes, commit, found, git, mkrepo, write
from test_hooks import hooks  # noqa: F401  (fixture)

LEDGER = ".nyra/PENDENCIAS.md"
SHORTCUT = {"a.py": "x = 1  # shortcut: x, y\n"}


@pytest.mark.parametrize(
    "command,want",
    [
        ("cd ~/code-repos/h/s && git hermes-commit -q -m x", "~/code-repos/h/s"),
        ("cd ~ && git commit -m x", "~"),
        ("pushd ~/r && git commit -m x", "~/r"),
        ("git -C ~/r commit -m x", "~/r"),
        ("git -C ~ commit -m x", "~"),
        ("cd ~/.. && git commit -m x", "~/.."),
        ("cd ~/../x && git commit -m x", "~/../x"),
        ("cd ~ && cd .. && git commit -m x", "~/.."),
        ("cd ~/a/../b && git commit -m x", "~/b"),
        ("cd sub && git commit -m x", "/cwd/sub"),
        ("git -C sub commit -m x", "/cwd/sub"),
        ("cd /abs && git commit -m x", "/abs"),
        ("git commit -m x", "/cwd"),
    ],
)
def test_where_tilde_is_not_joined_to_cwd(command, want):
    assert gate.where(command, "/cwd", "commit") == [want]


@pytest.mark.parametrize(
    "command, want",
    [
        ("cd $D/.. && git commit -m a", "/cwd/$D/.."),
        ("git -C $D/.. commit -m a", "/cwd/$D/.."),
        ("cd wor*/.. && git commit -m a", "/cwd/wor*/.."),
        ("git -C wor*/.. commit -m a", "/cwd/wor*/.."),
    ],
)
def test_where_does_not_collapse_what_the_shell_expands(command, want):
    assert gate.where(command, "/cwd", "commit") == [want]


def test_gate_resolves_tilde_of_cd_in_terminal(
    hooks, monkeypatch, tmp_path
):  # HOME == tmp_path (fixture)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo, {**SHORTCUT, ".nyra/.keep": ""})
    git(repo, "add", "-A")

    def runner(task_id, cwd):
        return lambda command, timeout: (lambda r: (r.returncode, r.stdout))(
            subprocess.run(command, shell=True, cwd=cwd or tmp_path, capture_output=True, text=True)
        )

    setup(hooks, cwd=str(tmp_path / "elsewhere"), warm=False)
    hooks._runner = runner
    monkeypatch.setattr(hooks, "_live", lambda task_id: True)
    got = pre(hooks, "terminal", command="cd ~/repo && git commit -m x")
    assert got and got["action"] == "block" and ".nyra/pending.md" in got["message"], got


def remote(tmp_path, root):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(root, "remote", "add", "origin", str(bare))


def push_data(root):
    return gate._remote(Run(root), found(root), "push", "git push")


def test_push_new_repo_without_commit_has_empty_diff(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    remote(tmp_path, root)
    data = push_data(root)
    assert data["diff"] == "" and "error" not in data


def test_push_new_repo_with_two_never_pushed_commits_diff_has_both(tmp_path):
    root = mkrepo(tmp_path, {"first.txt": "um\n"}, bare=False)
    remote(tmp_path, root)
    commit(root, {"second.txt": "dois\n"})
    diff = push_data(root)["diff"]
    assert "+um" in diff and "+dois" in diff


def test_push_new_repo_blocks_shortcut_without_ledger(tmp_path):
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"}, bare=False)
    remote(tmp_path, root)
    commit(root, SHORTCUT)
    msg = gate.check("push", "git push", Run(root), found(root))
    assert msg and LEDGER in msg and not msg.startswith(gate.INFRA)


def test_push_new_repo_without_shortcut_allows(tmp_path):
    root = mkrepo(tmp_path, bare=False)
    remote(tmp_path, root)
    commit(root, {"a.py": "x = 1\n"})
    assert gate.check("push", "git push", Run(root), found(root)) is None


def test_push_new_branch_without_upstream_diff_has_only_the_new_commit(tmp_path):
    root = mkrepo(tmp_path, {"old.txt": "historico\n"})
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"new.txt": "novo\n"})
    diff = push_data(root)["diff"]
    assert "+novo" in diff and "historico" not in diff


def test_push_new_branch_blocks_shortcut_of_the_new_commit(tmp_path):
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, SHORTCUT)
    msg = gate.check("push", "git push", Run(root), found(root))
    assert msg and LEDGER in msg


def test_push_with_upstream_diff_is_only_what_is_left_to_send(tmp_path):
    root = mkrepo(tmp_path, {"old.txt": "historico\n"})
    commit(root, {"sent.txt": "enviado\n"})
    git(root, "push", "-q")
    commit(root, {"pend.txt": "pendente\n"})
    diff = push_data(root)["diff"]
    assert "+pendente" in diff and "enviado" not in diff and "historico" not in diff


def test_push_with_upstream_without_new_commit_empty_diff(tmp_path):
    root = mkrepo(tmp_path)
    assert push_data(root)["diff"] == ""


def without_origin_head(tmp_path, head="main"):
    root = mkrepo(tmp_path, {"a.py": "x = 1\n"}, bare=False)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", head, str(bare)], check=True)
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "origin", "main")
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"b.py": "y = 2\n"})
    git(root, "push", "-q", "origin", "feat")
    assert (
        subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "-q", "refs/remotes/origin/HEAD"]
        ).returncode
        != 0
    )
    return root


def test_pr_clone_of_empty_repo_finds_the_base_on_the_remote(tmp_path):
    root = without_origin_head(tmp_path)
    assert gate.check("pr", "gh pr create --fill", Run(root), found(root)) is None
    # --fill reads origin/<base>..HEAD, so a refusal shows the base was found
    commit(root, {"c.py": "z = 3\n"}, "TODO: x")
    msg = gate.check("pr", "gh pr create --fill", Run(root), found(root))
    assert msg and "the body names a pending item" in msg, msg


def test_pr_explicit_base_does_not_query_the_remote(tmp_path):
    root = without_origin_head(tmp_path, head="nada")
    assert gate.check("pr", "gh pr create --base main --fill", Run(root), found(root)) is None
    # --fill reads origin/<base>..HEAD, so a refusal shows the base was found
    commit(root, {"c.py": "z = 3\n"}, "TODO: x")
    msg = gate.check("pr", "gh pr create --base main --fill", Run(root), found(root))
    assert msg and "the body names a pending item" in msg, msg


def test_push_without_upstream_considers_only_origin_and_blocks_commit_only_another_remote_has(
    tmp_path,
):
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(other)], check=True)
    git(root, "remote", "add", "other", str(other))
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, SHORTCUT)
    git(root, "push", "-q", "other", "feat")
    msg = gate.check("push", "git push origin feat", Run(root), found(root))
    assert msg and LEDGER in msg


def test_pr_remote_without_head_gives_clear_error(tmp_path):
    root = without_origin_head(tmp_path, head="nada")
    msg = gate.check("pr", "gh pr create --fill", Run(root), found(root))
    assert (
        msg and msg.startswith(gate.INFRA) and "default branch of origin" in msg and "--base" in msg
    )


@pytest.mark.parametrize(
    "command",
    ["$(true)cd work; git push", "bash <<'E'\ncd 'work'\ngit push\n'\nE"],
    ids=["glued-cd", "script-with-stray-quote"],
)
def test_where_finds_the_folder_of_a_cd_the_shell_runs(tmp_path, command):
    assert bash_pushes(tmp_path, command) == ["work"]
    got = gate.where(command, "/w", "push")
    assert "/w/work" in got
    if command.startswith("$"):
        assert got == ["/w/work"]
