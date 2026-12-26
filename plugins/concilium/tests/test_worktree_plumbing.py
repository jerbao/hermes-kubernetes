"""The internal worktree commits work on a terminal whose `git` refuses `git commit`."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from test_mesh import _git_repo

from agent_mesh import worktree

# the system git, past any wrapper already on PATH
GIT = shutil.which("git", path=os.defpath)


def _git(cwd, *args):
    return subprocess.run(
        [GIT, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = _git_repo(tmp_path / "repo")
    (path / "app.py").write_text("print('wip')\n")
    (path / "notes.txt").write_text("untracked\n")
    return path


@pytest.fixture
def refuse_commit(host, tmp_path, monkeypatch):
    """Call it to put first on PATH a `git` that refuses `commit` and passes the rest to the real one."""

    def install():
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(
            "#!/bin/sh\n"
            "skip=\n"
            'for a in "$@"; do\n'
            '  if [ -n "$skip" ]; then skip=; continue; fi\n'
            "  case $a in\n"
            "    -C|-c) skip=1 ;;\n"
            "    -*) ;;\n"
            "    commit) echo 'commit refused' >&2; exit 1 ;;\n"
            "    *) break ;;\n"
            "  esac\n"
            "done\n"
            f'exec {shlex.quote(GIT)} "$@"\n'
        )
        (bin_dir / "git").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        for command in ("git commit -m x", "git -C . -c a.b=c commit --no-verify -m x"):
            refused = host.terminal(command, task_id=None)
            assert refused["exit_code"] == 1 and "commit refused" in refused["output"], refused

    return install


def _create(host, repo, tmp_path):
    return worktree.create(
        host, task_id=None, repo=str(repo), root=str(tmp_path / "wts"), team="t", agent_id="lima"
    )


def _last_commit(repo, ref):
    return _git(repo, "log", "-1", "--format=%an <%ae>|%s", ref)


def test_create_and_remove_work_when_git_commit_is_refused(host, repo, tmp_path, refuse_commit):
    refuse_commit()
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    assert (path / "app.py").read_text() == "print('wip')\n"
    assert (path / "notes.txt").read_text() == "untracked\n"
    author = "agent-mesh <agent-mesh@localhost>"
    assert _last_commit(repo, wt["base"]) == f"{author}|{worktree.SNAPSHOT_SUBJECT}"

    (path / "work.txt").write_text("agent work\n")
    result = worktree.remove(host, task_id=None, worktree=wt, agent_id="lima")
    assert result["ok"] and result["branch_kept"], result
    assert not (path / ".git").exists()
    assert _git(repo, "show", f"{result['branch']}:work.txt") == "agent work"
    assert _last_commit(repo, result["branch"]) == f"{author}|mesh: unintegrated work of lima"


def test_remove_keeps_both_parents_of_an_open_merge(host, repo, tmp_path, refuse_commit):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _git(path, "checkout", "-q", "-b", "side")
    (path / "side.txt").write_text("side\n")
    _git(path, "add", "side.txt")
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "side")
    side = _git(path, "rev-parse", "HEAD")
    _git(path, "checkout", "-q", wt["branch"])
    _git(
        path,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "merge",
        "-q",
        "--no-ff",
        "--no-commit",
        "side",
    )
    assert _git(path, "rev-parse", "MERGE_HEAD") == side

    refuse_commit()
    result = worktree.remove(host, task_id=None, worktree=wt, agent_id="lima")
    assert result["ok"] and result["branch_kept"], result
    parents = _git(repo, "log", "-1", "--format=%P", result["branch"]).split()
    assert parents == [wt["base"], side]
    assert _git(repo, "show", f"{result['branch']}:side.txt") == "side"


def test_create_reports_an_error_when_commit_tree_fails(host, repo, tmp_path, monkeypatch):
    # not the last command of the && list, so `set -e` alone would carry on and report a worktree
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" commit-tree "*) echo \'commit-tree refused\' >&2; exit 1 ;; esac\n'
        f'exec {shlex.quote(GIT)} "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    result = _create(host, repo, tmp_path)
    assert set(result) == {"error"} and "commit-tree refused" in result["error"], result


def test_create_reports_an_error_when_the_internal_commit_fails(host, repo, tmp_path):
    # refuses only the ref update to the snapshot commit, so `worktree add` itself still works
    fired = tmp_path / "fired"
    hook = repo / ".git" / "hooks" / "reference-transaction"
    hook.write_text(
        "#!/bin/sh\n"
        '[ "$1" = prepared ] || exit 0\n'
        "while read -r old new ref; do\n"
        f'  if [ "$({shlex.quote(GIT)} log -1 --format=%s "$new" 2>/dev/null)" = '
        f"{shlex.quote(worktree.SNAPSHOT_SUBJECT)} ]; then\n"
        f"    echo x >> {shlex.quote(str(fired))}; exit 1\n"
        "  fi\n"
        "done\n"
    )
    hook.chmod(0o755)
    result = _create(host, repo, tmp_path)
    assert fired.exists(), "the hook did not refuse the snapshot commit"
    assert set(result) == {"error"}, result


def _remove(host, wt):
    return worktree.remove(host, task_id=None, worktree=wt, agent_id="lima")


def test_remove_saves_the_files_of_an_orphan_branch_without_commits(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _git(path, "checkout", "-q", "--orphan", "fresh")
    (path / "work.txt").write_text("agent work\n")

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:work.txt") == "agent work"


def test_remove_does_not_drop_a_commit_made_while_it_commits(host, repo, tmp_path, monkeypatch):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    (path / "work.txt").write_text("agent work\n")
    # moves HEAD once, after remove has built its commit and before it updates the ref
    fired = tmp_path / "fired"
    real = f"{shlex.quote(GIT)} -C {shlex.quote(str(path))} -c user.name=t -c user.email=t@t"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" commit-tree "*)\n'
        f"  if [ ! -e {shlex.quote(str(fired))} ]; then\n"
        f'    out=$({shlex.quote(GIT)} "$@") || exit 1\n'
        f"    c=$({real} commit-tree 'HEAD^{{tree}}' -p HEAD -m raced) || exit 1\n"
        f'    {real} update-ref HEAD "$c" || exit 1\n'
        f'    echo "$c" > {shlex.quote(str(fired))}\n'
        '    echo "$out"; exit 0\n'
        "  fi ;;\n"
        "esac\n"
        f'exec {shlex.quote(GIT)} "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    result = _remove(host, wt)
    assert fired.exists(), "the fake git did not move HEAD"
    raced = fired.read_text().strip()
    assert not result["ok"], result
    assert _git(path, "rev-parse", "HEAD") == raced

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "log", "-1", "--format=%P", result["branch"]) == raced
    assert _git(repo, "show", f"{result['branch']}:work.txt") == "agent work"


def test_remove_keeps_the_autostash_of_an_open_merge(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    who = ("-c", "user.name=t", "-c", "user.email=t@t")
    _git(path, "checkout", "-q", "-b", "side")
    (path / "side.txt").write_text("side\n")
    _git(path, "add", "side.txt")
    _git(path, *who, "commit", "-qm", "side")
    _git(path, "checkout", "-q", wt["branch"])
    (path / "app.py").write_text("local edit\n")
    _git(path, *who, "merge", "-q", "--autostash", "--no-ff", "--no-commit", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")

    result = _remove(host, wt)
    assert not result["ok"], result
    assert (path / "app.py").read_text() == "local edit\n"

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:app.py") == "local edit"


def test_remove_refuses_a_merge_head_line_that_is_not_an_object_id(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    (path / "work.txt").write_text("agent work\n")
    canary = tmp_path / "canary"
    canary.write_text("canary-do-not-commit\n")
    merge_head = _git(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
    Path(merge_head).write_text(f"{wt['base']} -F {canary}\n")

    result = _remove(host, wt)
    assert not result["ok"] and "corrupt MERGE_HEAD" in result["output"], result
    # every object, so a commit left dangling counts too; bytes, because trees are binary
    objects = subprocess.run(
        [GIT, "cat-file", "--batch-all-objects", "--batch"],
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout
    assert b"canary-do-not-commit" not in objects
    assert (path / "work.txt").read_text() == "agent work\n"


WHO = ("-c", "user.name=t", "-c", "user.email=t@t")


def _commit_file(path, name, text):
    (path / name).write_text(text)
    _git(path, "add", name)
    _git(path, *WHO, "commit", "-qm", name)


def _side_branch(path, wt, name, text):
    _git(path, "checkout", "-q", "-b", "side")
    _commit_file(path, name, text)
    _git(path, "checkout", "-q", wt["branch"])


def _stops(path, *args, **env):
    """Run a git command that is expected to stop or conflict."""
    return subprocess.run(
        [GIT, *WHO, *args],
        cwd=path,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
    )


def test_remove_keeps_the_autostash_of_a_conflicted_squash_merge(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "other.txt", "side\n")
    _commit_file(path, "other.txt", "mine\n")
    (path / "app.py").write_text("local edit\n")
    _stops(path, "merge", "--squash", "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")
    assert not Path(_git(path, "rev-parse", "--absolute-git-dir"), "MERGE_HEAD").exists()

    result = _remove(host, wt)
    assert not result["ok"], result
    assert (path / "app.py").read_text() == "local edit\n"

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:app.py") == "local edit"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 0 file")
def test_remove_refuses_an_unreadable_merge_head(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "side.txt", "side\n")
    _git(path, *WHO, "merge", "-q", "--no-ff", "--no-commit", "side")
    merge_head = Path(_git(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
    merge_head.chmod(0)

    result = _remove(host, wt)
    assert not result["ok"] and "unreadable MERGE_HEAD" in result["output"], result
    assert (path / "side.txt").read_text() == "side\n"
    assert _git(repo, "rev-parse", wt["branch"]) == wt["base"]


@pytest.mark.parametrize("stop", ["break", "edit", "apply"])
def test_remove_refuses_a_stopped_rebase_with_an_autostash(host, repo, tmp_path, stop):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    if stop == "apply":
        _side_branch(path, wt, "other.txt", "side\n")
        _commit_file(path, "other.txt", "mine\n")
        (path / "app.py").write_text("local edit\n")
        _stops(path, "rebase", "--apply", "--autostash", "side")
        state = "rebase-apply"
    else:
        _commit_file(path, "own.txt", "own\n")
        (path / "app.py").write_text("local edit\n")
        editor = {"break": "sed -i '1i break'", "edit": "sed -i '1s/^pick/edit/'"}
        _stops(
            path,
            "rebase",
            "-i",
            "--autostash",
            "HEAD~1",
            GIT_SEQUENCE_EDITOR=editor[stop],
        )
        state = "rebase-merge"
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir"))
    autostash = git_dir / state / "autostash"
    stashed = autostash.read_text()
    tip = _git(repo, "rev-parse", wt["branch"])

    result = _remove(host, wt)
    assert not result["ok"], result
    assert "rebase with an autostash is open" in result["output"], result
    assert (path / ".git").exists()
    assert autostash.read_text() == stashed
    assert _git(repo, "rev-parse", wt["branch"]) == tip


@pytest.mark.parametrize("kind", ["tag", "branch"])
def test_remove_ignores_a_ref_called_merge_autostash(host, repo, tmp_path, kind):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    (repo / "app.py").write_text("FOREIGN\n")
    foreign = _git(repo, *WHO, "stash", "create")
    _git(repo, kind, "MERGE_AUTOSTASH", foreign)
    (path / "work.txt").write_text("agent work\n")

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:work.txt") == "agent work"
    assert _git(repo, "show", f"{result['branch']}:app.py") == "print('wip')"


def _merge_with_autostash(host, repo, tmp_path, flags=("--no-ff", "--no-commit")):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "other.txt", "side\n")
    # git keeps the autostash of a squash merge only when the merge stops on a conflict
    if "--squash" in flags:
        _commit_file(path, "other.txt", "mine\n")
    (path / "app.py").write_text("local edit\n")
    _stops(path, "merge", *flags, "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")
    return wt, path


@pytest.mark.parametrize(
    "flags", [("--no-ff", "--no-commit"), ("--squash",)], ids=["merge", "squash"]
)
@pytest.mark.parametrize(
    "damage",
    [
        "empty",
        pytest.param(
            "unreadable",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 0 file"),
        ),
    ],
)
def test_remove_refuses_a_damaged_merge_autostash(host, repo, tmp_path, flags, damage):
    wt, path = _merge_with_autostash(host, repo, tmp_path, flags)
    git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir"))
    autostash = git_dir / "MERGE_AUTOSTASH"
    if damage == "empty":
        autostash.write_text("")
    else:
        autostash.chmod(0)

    for _ in range(2):
        result = _remove(host, wt)
        assert not result["ok"] and "unreadable MERGE_AUTOSTASH" in result["output"], result
        assert (path / ".git").exists() and autostash.exists()


@pytest.mark.parametrize(
    "command,then",
    [
        ("stash apply", "exit 1"),
        ("stash apply", "kill -9 $PPID"),
        ("merge --quit", "kill -9 $PPID"),
    ],
    ids=["apply-fails", "killed-at-apply", "killed-at-quit"],
)
@pytest.mark.parametrize(
    "flags", [("--no-ff", "--no-commit"), ("--squash",)], ids=["merge", "squash"]
)
def test_remove_keeps_the_autostash_when_a_try_dies(
    host, repo, tmp_path, monkeypatch, flags, command, then
):
    wt, _ = _merge_with_autostash(host, repo, tmp_path, flags)
    fired = tmp_path / "fired"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        f'case " $* " in *" {command} "*)\n'
        f"  [ -e {shlex.quote(str(fired))} ] || {{ : > {shlex.quote(str(fired))}; {then}; exit 1; }} ;;\n"
        "esac\n"
        f'exec {shlex.quote(GIT)} "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    result = _remove(host, wt)
    assert fired.exists(), f"the removal never ran git {command}"
    assert not result["ok"], result
    for _ in range(2):
        result = _remove(host, wt)
        if result["ok"]:
            break
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:app.py") == "local edit"


def test_remove_keeps_refusing_an_autostash_that_conflicts_on_a_binary_file(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _commit_file(path, "b.bin", "\0base\n")
    _side_branch(path, wt, "b.bin", "\0side\n")
    (path / "b.bin").write_text("\0local\n")
    (path / "b.bin").chmod(0o755)
    _stops(path, "merge", "--no-ff", "--no-commit", "--autostash", "side")
    autostash = _git(path, "rev-parse", "MERGE_AUTOSTASH")

    for _ in range(3):
        result = _remove(host, wt)
        assert not result["ok"], result
        assert (path / ".git").exists()
    # still reachable: either the open merge or the stash list holds it
    assert autostash in _holders(repo, path)


def _holders(repo, path):
    held = _stops(path, "rev-parse", "-q", "--verify", "MERGE_AUTOSTASH").stdout.split()
    return held + _git(repo, "stash", "list", "--format=%H").split()


def _put(path, name, content):
    """bytes: a regular file; str: a symlink to it; None: no file."""
    file = path / name
    file.unlink(missing_ok=True)
    if isinstance(content, str):
        file.symlink_to(content)
    elif content is not None:
        file.write_bytes(content)


def _conflicted_autostash(host, repo, tmp_path, base, side, local):
    """An open merge whose autostash (`local`) conflicts with what the merge brought (`side`).
    Each argument maps a file name to its content, as `_put` takes it."""
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])

    def commit(files, message):
        for name, content in files.items():
            _put(path, name, content)
        _git(path, "add", "-A")
        _git(path, *WHO, "commit", "-qm", message)

    commit(base, "base")
    _git(path, "checkout", "-q", "-b", "side")
    commit(side, "side")
    _git(path, "checkout", "-q", wt["branch"])
    for name, content in local.items():
        _put(path, name, content)
    _stops(path, "merge", "--no-ff", "--no-commit", "--autostash", "side")
    return wt, path, _git(path, "rev-parse", "MERGE_AUTOSTASH")


# base, side, autostash, hand resolution
CONFLICTS = {
    "binary": (b"\0base\n", b"\0side\n", b"\0local\n", b"\0merged\n"),
    "deletion": (b"base\n", b"side\n", None, b"merged\n"),
    "symlink": ("base", "side", "local", "merged"),
}


@pytest.mark.parametrize("kind", ["deletion", "symlink"])
def test_remove_refusing_a_deletion_or_symlink_conflict_says_how_to_unblock(
    host, repo, tmp_path, kind
):
    base, side, local, _ = CONFLICTS[kind]
    wt, path, autostash = _conflicted_autostash(
        host, repo, tmp_path, {"f": base}, {"f": side}, {"f": local}
    )

    for _ in range(3):
        result = _remove(host, wt)
        assert not result["ok"], result
        assert (
            "resolve it in the worktree, git add, git commit, then remove again"
            in (result["output"])
        ), result
        assert (path / ".git").exists()
        assert autostash in _holders(repo, path)
    stashed = _git(repo, "ls-tree", autostash, "--", "f")
    if local is None:
        assert not stashed
    else:
        assert stashed.startswith("120000 ")
        assert _git(repo, "show", f"{autostash}:f") == local


@pytest.mark.parametrize("kind", list(CONFLICTS))
def test_remove_succeeds_after_the_conflict_is_resolved_and_committed(host, repo, tmp_path, kind):
    base, side, local, merged = CONFLICTS[kind]
    wt, path, _ = _conflicted_autostash(
        host, repo, tmp_path, {"f": base}, {"f": side}, {"f": local}
    )
    result = _remove(host, wt)
    assert not result["ok"], result

    _put(path, "f", merged)
    _git(path, "add", "-A")
    _git(path, *WHO, "commit", "-qm", "resolved")

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    entry = _git(repo, "ls-tree", result["branch"], "--", "f")
    assert entry.startswith("120000 " if kind == "symlink" else "100644 "), entry
    expected = merged if isinstance(merged, str) else merged.decode().strip()
    assert _git(repo, "show", f"{result['branch']}:f") == expected


def test_remove_never_succeeds_without_the_edit_on_text_plus_binary_conflicts(host, repo, tmp_path):
    wt, path, autostash = _conflicted_autostash(
        host,
        repo,
        tmp_path,
        {"f": b"base\n", "b": b"\0base\n"},
        {"f": b"side\n", "b": b"\0side\n"},
        {"f": b"local\n", "b": b"\0local\n"},
    )

    for _ in range(4):
        result = _remove(host, wt)
        if result["ok"]:
            assert "local" in _git(repo, "show", f"{result['branch']}:f")
            assert _git(repo, "show", f"{result['branch']}:b") == "\0local"
            break
        assert (path / ".git").exists()
        assert autostash in _holders(repo, path)


@pytest.mark.parametrize("named", ["name", "uri"])
def test_remove_keeps_the_autostash_of_a_reftable_repository(host, tmp_path, named):
    repo = tmp_path / "reftable"
    repo.mkdir()
    _git(repo, "init", "-q", "--ref-format=reftable")
    _commit_file(repo, "app.py", "base\n")
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "side.txt", "side\n")
    (path / "app.py").write_text("local edit\n")
    _git(path, *WHO, "merge", "-q", "--no-ff", "--no-commit", "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")
    if named == "uri":
        _git(repo, "config", "extensions.refstorage", f"reftable://{repo}/.git")
        if _stops(path, "rev-parse", "HEAD").returncode:
            pytest.skip("this git takes no URI in extensions.refstorage")

    for _ in range(3):
        result = _remove(host, wt)
        if result["ok"]:
            break
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:app.py") == "local edit"


def test_remove_saves_a_merge_that_left_the_files_of_head_only_once(
    host, repo, tmp_path, monkeypatch
):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "side.txt", "side\n")
    side = _git(path, "rev-parse", "side")
    _git(path, *WHO, "merge", "-q", "-s", "ours", "--no-ff", "--no-commit", "side")
    assert not _git(path, "status", "--porcelain")
    # the first try dies after its commit, with the merge still open
    fired = tmp_path / "fired"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" merge --quit "*)\n'
        f"  [ -e {shlex.quote(str(fired))} ] || {{ : > {shlex.quote(str(fired))}; kill -9 $PPID; exit 1; }} ;;\n"
        "esac\n"
        f'exec {shlex.quote(GIT)} "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    result = _remove(host, wt)
    assert fired.exists() and not result["ok"], result
    saved = _git(repo, "rev-parse", wt["branch"])
    assert _git(repo, "log", "-1", "--format=%P", saved).split() == [wt["base"], side]
    assert _git(path, "rev-parse", "MERGE_HEAD") == side

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "rev-parse", result["branch"]) == saved


@pytest.mark.parametrize("ref_format", ["files", "reftable"])
def test_remove_adds_nothing_to_the_stash_of_the_origin_checkout(host, tmp_path, ref_format):
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q", f"--ref-format={ref_format}")
    _commit_file(repo, "app.py", "base\n")
    (repo / "app.py").write_text("the user's stash\n")
    _git(repo, *WHO, "stash", "push", "-q")
    stashes = _git(repo, "stash", "list", "--format=%H")
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "side.txt", "side\n")
    (path / "app.py").write_text("local edit\n")
    _git(path, *WHO, "merge", "-q", "--no-ff", "--no-commit", "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")

    for _ in range(3):
        result = _remove(host, wt)
        assert _git(repo, "stash", "list", "--format=%H") == stashes
        if result["ok"]:
            break
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:app.py") == "local edit"


def test_remove_never_succeeds_with_the_edit_unreferenced_under_a_merge_driver(host, tmp_path):
    repo = tmp_path / "driver"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "merge.ours.driver", "true")
    _commit_file(repo, ".gitattributes", "f merge=ours\n")
    _commit_file(repo, "f", "base\n")
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "f", "side\n")
    (path / "f").write_text("local\n")
    _git(path, *WHO, "merge", "-q", "--no-ff", "--no-commit", "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")

    for _ in range(4):
        result = _remove(host, wt)
        if result["ok"]:
            break
    assert result["ok"], result
    refs = _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/stash").split()
    assert any(_git(repo, "show", f"{ref}:f") == "local" for ref in refs), (result, refs)


def test_remove_keeps_the_branch_a_merge_autostash_symref_points_to(host, tmp_path):
    repo = tmp_path / "reftable"
    repo.mkdir()
    _git(repo, "init", "-q", "--ref-format=reftable")
    _commit_file(repo, "app.py", "base\n")
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    (path / "app.py").write_text("local edit\n")
    _git(path, *WHO, "stash", "push", "-q")
    stashed = _git(path, "rev-parse", "stash@{0}")
    assert len(_git(repo, "log", "-1", "--format=%P", stashed).split()) == 2
    _git(repo, "branch", "X", stashed)
    _git(path, "symbolic-ref", "MERGE_AUTOSTASH", "refs/heads/X")

    # the first try may refuse, to save the applied edit on the next one
    for _ in range(3):
        result = _remove(host, wt)
        assert _git(repo, "for-each-ref", "--format=%(objectname)", "refs/heads/X") == stashed
        if result["ok"]:
            break
    assert result["ok"] and result["branch_kept"], result
    assert _git(repo, "show", f"{result['branch']}:app.py") == "local edit"


def test_remove_keeps_octopus_parents_that_only_merge_head_reaches(host, repo, tmp_path):
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    sides = []
    for name in ("s1", "s2"):
        _git(path, "checkout", "-q", "-b", name, wt["base"])
        _commit_file(path, name, name)
        sides.append(_git(path, "rev-parse", "HEAD"))
    _git(path, "checkout", "-q", wt["branch"])
    _git(path, *WHO, "merge", "-q", "-s", "ours", "--no-ff", "--no-commit", "s1", "s2")
    _git(path, "branch", "-q", "-D", "s1", "s2")

    result = _remove(host, wt)
    assert result["ok"] and result["branch_kept"], result
    parents = _git(repo, "log", "-1", "--format=%P", result["branch"]).split()
    assert parents == [wt["base"], *sides]


def _driver_repo(tmp_path, names):
    """A repository whose merge driver for `f` keeps one side and reports success."""
    repo = tmp_path / "driver"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "merge.ours.driver", "true")
    _commit_file(repo, ".gitattributes", "f merge=ours\n")
    for name in names:
        _commit_file(repo, name, "base\n")
    return repo


def _merge_editing(host, repo, tmp_path, side, local):
    """An open merge of a branch that rewrote `side`, with `local` edited and autostashed."""
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _git(path, "checkout", "-q", "-b", "side")
    for name in side:
        _commit_file(path, name, "side\n")
    _git(path, "checkout", "-q", wt["branch"])
    for name in local:
        (path / name).write_text("local\n")
    _git(path, *WHO, "merge", "-q", "--no-ff", "--no-commit", "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")
    return wt, path


def _refs(repo):
    return _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/stash").split()


def _in_one_ref(repo, names):
    return any(
        all(_git(repo, "show", f"{ref}:{name}") == "local" for name in names) for ref in _refs(repo)
    )


@pytest.mark.parametrize("names", [("f",), ("f", "c")], ids=["clean", "text-conflict"])
def test_remove_refuses_while_the_stash_of_the_origin_is_locked(host, tmp_path, names):
    repo = _driver_repo(tmp_path, names)
    wt, path = _merge_editing(host, repo, tmp_path, side=names, local=names)
    lock = repo / ".git" / "refs" / "stash.lock"
    lock.touch()

    for _ in range(4):
        result = _remove(host, wt)
        assert not result["ok"], result
        assert (path / ".git").exists()

    lock.unlink()
    for _ in range(3):
        result = _remove(host, wt)
        if result["ok"]:
            break
    assert result["ok"], result
    # the conflicted file may reach another ref than the one the driver dropped
    for name in names:
        assert _in_one_ref(repo, [name]), (name, result, _refs(repo))


def test_remove_keeps_the_edit_when_the_list_of_changed_names_is_cut_short(
    host, tmp_path, monkeypatch
):
    repo = _driver_repo(tmp_path, ("a", "f"))
    wt, _ = _merge_editing(host, repo, tmp_path, side=("f",), local=("a", "f"))
    fired = tmp_path / "fired"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/sh\n"
        'case " $* " in *" diff --name-only "*)\n'
        f"  : > {shlex.quote(str(fired))}; printf 'a\\0'; exit 128 ;;\n"
        "esac\n"
        f'exec {shlex.quote(GIT)} "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    for _ in range(4):
        result = _remove(host, wt)
        if result["ok"]:
            break
    assert fired.exists(), "the removal never listed the changed names"
    assert result["ok"], result
    assert _in_one_ref(repo, ["a", "f"]), (result, _refs(repo))


def test_remove_keeps_a_staged_submodule_pointer_that_diff_is_told_to_ignore(host, repo, tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    _git(sub, "init", "-q")
    _commit_file(sub, "z", "1\n")
    old = _git(sub, "rev-parse", "HEAD")
    _commit_file(sub, "z", "2\n")
    new = _git(sub, "rev-parse", "HEAD")
    # in the base already: a pointer the agent adds is refused as a nested repository
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{old},sub")
    (repo / "sub").mkdir()
    _git(repo, *WHO, "commit", "-qm", "sub")
    wt = _create(host, repo, tmp_path)
    assert "error" not in wt, wt
    path = Path(wt["path"])
    _side_branch(path, wt, "side.txt", "side\n")
    _git(path, "update-index", "--cacheinfo", f"160000,{new},sub")
    (path / "app.py").write_text("local edit\n")
    _git(path, *WHO, "merge", "-q", "--no-ff", "--no-commit", "--autostash", "side")
    assert _git(path, "rev-parse", "MERGE_AUTOSTASH")
    _git(repo, "config", "diff.ignoreSubmodules", "all")

    for _ in range(3):
        result = _remove(host, wt)
        if result["ok"]:
            break
    assert result["ok"], result
    refs = _refs(repo)
    assert any(new in _git(repo, "ls-tree", ref, "sub") for ref in refs), (result, refs)
