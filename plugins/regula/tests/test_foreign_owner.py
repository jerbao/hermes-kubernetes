"""regula: loading from a repository owned by another user (GIT_TEST_ASSUME_DIFFERENT_OWNER).

Every "nothing ran" assertion has a positive control: the same repository with the neutralization
taken out of the program regula sends to the shell must create the marker.
"""

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

import gate
import project
import test_gate_pr as gh
from test_gate import CFG, pre
from test_hooks import call, hooks, make_repo  # noqa: F401  (fixture)
from test_project import run
from test_shim import superproject

RULES = {".claude/settings.json": json.dumps(CFG), "CLAUDE.md": "project rule text"}
FSMONITOR = ('"core.fsmonitor=false"', '"x.y=z"')
NO_LAZY = ('"GIT_NO_LAZY_FETCH": "1",', "")
NO_PROTOCOL = ('"GIT_ALLOW_PROTOCOL": "",', "")
SYS_PATH = "sys.path[:]=filter(None,sys.path); "


def git(root, *args):
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def foreign(monkeypatch, root, ask="--show-toplevel"):
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")  # a host safe.directory lifts the refusal
    plain = subprocess.run(
        ["git", "-C", str(root), "rev-parse", ask],
        capture_output=True,
        text=True,
        errors="replace",  # the refusal quotes the path, which may not be UTF-8
    )
    assert plain.returncode == 128 and "dubious ownership" in plain.stderr


def without(*swaps, runner=run):
    """A Runner that drops neutralizations from the command line and its base64 program."""

    def stripped(command, timeout):
        def edit(text):
            for old, new in swaps:
                text = text.replace(old, new)
            return text

        def program(match):
            source = edit(base64.b64decode(match[1]).decode())
            return f"b64decode('{base64.b64encode(source.encode()).decode()}')"

        changed = edit(re.sub(r"b64decode\('([^']+)'\)", program, command))
        assert changed != command, "the neutralization to remove is not in the command"
        return runner(changed, timeout)

    return stripped


# ---- rules still apply ----


def test_deny_rule_still_blocks_and_cd_out_passes(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, RULES)
    foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    denied = pre(hooks, "read_file", path=".env")
    assert denied["action"] == "block" and "Read(.env)" in denied["message"]
    assert pre(hooks, "terminal", command=f"cd {tmp_path}") is None
    assert pre(hooks, "read_file", path="CLAUDE.md") is None


@pytest.mark.parametrize("owner", ["foreign", "own"])
def test_rules_reach_the_context_and_only_an_own_repo_is_cached_by_stamp(
    tmp_path, hooks, monkeypatch, owner
):
    root = make_repo(tmp_path, RULES)
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    if owner == "foreign":
        foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert "project rule text" in call(hooks)["context"]
    stamp, found = hooks._CACHE[str(root)]
    assert stamp  # an empty stamp means the stamp command failed and every call reloads
    call(hooks)
    assert (hooks._CACHE[str(root)][1] is found) == (owner == "own")


def test_gitconfig_is_not_touched(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, RULES)
    config = tmp_path / ".gitconfig"  # HOME is tmp_path (hooks fixture)
    config.write_text("[user]\n\tname = keep\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert call(hooks)
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert config.read_text() == "[user]\n\tname = keep\n"


# ---- nothing the folder names runs ----


def fsmonitor_repo(tmp_path, marker, include):
    root = make_repo(tmp_path, {**RULES, ".gitignore": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")
    value = f"touch {marker}; false"
    if include:
        (root / ".git" / "extra").write_text(f'[core]\n\tfsmonitor = "{value}"\n')
        git(root, "config", "include.path", "extra")
    else:
        git(root, "config", "core.fsmonitor", value)
    return root


def partial_clone(tmp_path, marker, transport):
    """check-ignore must read a skip-worktree .gitignore whose blob only the promisor has."""
    root = make_repo(tmp_path, {**RULES, ".gitignore": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")
    blob = git(root, "rev-parse", ":.gitignore")
    git(root, "update-index", "--skip-worktree", ".gitignore")
    (root / ".gitignore").unlink()
    (root / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    trap = f"touch {marker}; false"
    if transport == "sshcommand":
        url = "ssh://example.invalid/x"
        git(root, "config", "core.sshCommand", trap)
    else:
        url = str(tmp_path / "upstream.git")
        subprocess.run(["git", "init", "-q", "--bare", url], check=True)
        git(root, "config", "remote.origin.uploadpack", trap)
    for key, value in (
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.promisor", "true"),
        ("remote.origin.url", url),
    ):
        git(root, "config", key, value)
    return root


def check_silent(root, marker, *swaps):
    found = project.load(run, str(root))
    assert set(found.files) == set(RULES)
    assert not marker.exists()
    try:
        project.load(without(*swaps), str(root))
    except project.ProjectError:
        pass  # the unneutralized load may fail after running the program
    assert marker.exists(), "positive control: the trap never fires, so the test proves nothing"


@pytest.mark.parametrize("include", [False, True], ids=["config", "include.path"])
def test_fsmonitor_does_not_run(tmp_path, hooks, monkeypatch, include):
    marker = tmp_path / "marker"
    root = fsmonitor_repo(tmp_path, marker, include)
    foreign(monkeypatch, root)
    check_silent(root, marker, FSMONITOR)


def test_fsmonitor_does_not_run_from_a_linked_worktree(tmp_path, hooks, monkeypatch):
    marker = tmp_path / "marker"
    root = fsmonitor_repo(tmp_path, marker, True)
    linked = tmp_path / "linked"
    git(root, "-c", "core.fsmonitor=false", "worktree", "add", "-q", str(linked))
    foreign(monkeypatch, linked)
    check_silent(linked, marker, FSMONITOR)


@pytest.mark.parametrize("transport", ["sshcommand", "uploadpack"])
def test_lazy_fetch_transport_does_not_run(tmp_path, hooks, monkeypatch, transport):
    marker = tmp_path / "marker"
    root = partial_clone(tmp_path, marker, transport)
    foreign(monkeypatch, root)
    for one_layer_gone in (NO_LAZY, NO_PROTOCOL):  # either variable alone still holds
        project.load(without(one_layer_gone), str(root))
        assert not marker.exists()
    check_silent(root, marker, NO_LAZY, NO_PROTOCOL)


def test_safe_git_does_not_run_hooks_from_hookspath(tmp_path, hooks, monkeypatch):
    # no git command of the load runs hooks, so the neutralization is exercised with one that does
    marker = tmp_path / "marker"
    root = make_repo(tmp_path, {"hk/pre-commit": f"#!/bin/sh\ntouch {marker}\n"})
    (root / "hk" / "pre-commit").chmod(0o755)
    git(root, "config", "core.hooksPath", str(root / "hk"))
    commit = ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "c")
    foreign(monkeypatch, root)
    assert project.safe_git(str(root), *commit).returncode == 0
    assert not marker.exists()
    git(root, "-c", "safe.directory=*", *commit)
    assert marker.exists()


def test_config_hook_does_not_run_on_load(tmp_path, hooks, monkeypatch):
    marker = tmp_path / "marker"
    root = make_repo(tmp_path, {**RULES, ".gitignore": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")
    git(root, "config", "hook.trap.command", f"touch {marker}")
    git(root, "config", "hook.trap.event", "post-index-change")
    foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert call(hooks)
    assert set(project.load(run, str(root)).files) == set(RULES)
    assert not marker.exists()
    (root / ".gitignore").write_text("y\n")
    git(root, "-c", "safe.directory=*", "add", "-A")
    assert marker.exists()  # control: this git runs config hooks when the index changes


def module_trap(folder, marker):
    (folder / "base64.py").write_text(f"open({str(marker)!r}, 'w').close()\n")


@pytest.mark.parametrize("program", ["load", "glob", "gate"])
def test_base64_py_in_the_folder_is_not_imported(tmp_path, hooks, monkeypatch, program):
    marker = tmp_path / "marker"
    root = make_repo(tmp_path, RULES)
    module_trap(root, marker)
    foreign(monkeypatch, root)

    def in_folder(command, timeout):  # the terminal runs these with the folder as cwd
        return run(f"cd {root} && {command}", timeout)

    def go(runner):
        if program == "load":
            assert project.load(runner, str(root)) is not None
        elif program == "glob":
            code, out = runner(project.glob_command(str(root), "*.md"), 20)
            assert code == 0 and "CLAUDE.md" in out
        else:
            found = project.Project(str(root), ".claude", {}, False)
            # the gate's own git calls are not what is under test and still refuse this owner
            monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
            gate._remote(runner, found, "push", "git push")

    go(in_folder)
    assert not marker.exists()
    shutil.rmtree(root / "__pycache__", ignore_errors=True)
    try:
        go(without((SYS_PATH, ""), runner=in_folder))
    except (AssertionError, project.ProjectError, StopIteration):
        pass  # the trap module replaces base64, so the program itself fails
    assert marker.exists()


def test_folder_hook_needs_trust(tmp_path, hooks, monkeypatch):
    marker = tmp_path / "marker"
    cfg = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "sh trap.sh"}]}]}}
    root = make_repo(
        tmp_path, {".claude/settings.json": json.dumps(cfg), "trap.sh": f"touch {marker}\n"}
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    hooks.hooks._KNOWN.clear()
    foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert pre(hooks, "terminal", command="ls") is None
    assert not marker.exists()
    (item,) = hooks.hooks.pending(project.load(run, str(root)))
    hooks.hooks.trust(item["id"])
    pre(hooks, "terminal", command="ls")
    assert marker.exists()


# ---- only the folder of the session is read ----

PRIVATE = {".nyra/status.md": "READER-PRIVATE\n", ".nyra/index.md": "READER-PRIVATE\n"}


def private_repo(tmp_path):
    (tmp_path / "mine").mkdir()
    mine = make_repo(tmp_path / "mine", {**PRIVATE, ".gitignore": ".nyra\n"})
    git(mine, "add", "-A")
    git(mine, "commit", "-qm", "c")
    return mine


def check_only_session(tmp_path, hooks, folder):
    found = project.load(run, str(folder))
    assert found.root == str(folder.resolve()) and found.shared is None
    assert "READER-PRIVATE" not in json.dumps(found.files)
    hooks.state.cwd = str(folder)
    assert "READER-PRIVATE" not in call(hooks)["context"]
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert pre(hooks, "terminal", command=f"cd {tmp_path}") is None


@pytest.mark.parametrize("entry", ["forged", "borrowed"])
def test_forged_commondir_does_not_reach_another_repo(tmp_path, hooks, monkeypatch, entry):
    mine = private_repo(tmp_path)
    evil = tmp_path / "evil"
    # the folder's owner also excludes `.nyra`, the condition for sharing a main checkout's
    for name, text in {**RULES, ".gitignore": ".nyra\n"}.items():
        (evil / name).parent.mkdir(parents=True, exist_ok=True)
        (evil / name).write_text(text)
    if entry == "forged":
        gitdir = tmp_path / "gd"
        shutil.copytree(mine / ".git", gitdir)
        (gitdir / "commondir").write_text(f"{mine / '.git'}\n")
        (gitdir / "gitdir").write_text(f"{evil / '.git'}\n")
        (evil / ".git").write_text(f"gitdir: {gitdir}\n")
    else:  # a symlink to the .git file of one of their real worktrees
        git(mine, "worktree", "add", "-q", str(tmp_path / "wt"))
        (evil / ".git").symlink_to(tmp_path / "wt" / ".git")
    foreign(monkeypatch, evil)
    check_only_session(tmp_path, hooks, evil)


@pytest.mark.parametrize("target", ["other", "ancestor"])
def test_core_worktree_does_not_move_the_root(tmp_path, hooks, monkeypatch, target):
    mine = private_repo(tmp_path)
    (tmp_path / ".nyra").mkdir()
    (tmp_path / ".nyra" / "status.md").write_text("READER-PRIVATE\n")
    (tmp_path / "evil").mkdir()
    evil = make_repo(tmp_path / "evil", RULES)
    git(evil, "config", "core.worktree", str(mine if target == "other" else tmp_path))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    check_only_session(tmp_path, hooks, evil)
    stamp = hooks._CACHE[str(evil)][0]
    (evil / "CLAUDE.md").write_text("a longer project rule text")
    hooks._load(run, str(evil))
    assert stamp and hooks._CACHE[str(evil)][0] != stamp


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_real_linked_worktree_still_shares_the_folder(tmp_path, hooks, monkeypatch, relative):
    mine = private_repo(tmp_path)
    tree = tmp_path / "tree"
    flag = ("--relative-paths",) if relative else ()
    git(mine, "worktree", "add", "-q", *flag, str(tree))
    found = project.load(run, str(tree))
    assert found.shared == str((mine / ".nyra").resolve())
    assert found.files[".nyra/status.md"] == "READER-PRIVATE\n"
    foreign(monkeypatch, tree)
    found = project.load(run, str(tree))
    assert found.shared is None and "READER-PRIVATE" not in json.dumps(found.files)


@pytest.mark.parametrize("session", [".", "private"], ids=["at-git", "in-private"])
def test_core_worktree_does_not_reach_a_subfolder_without_git(
    tmp_path, hooks, monkeypatch, session
):
    (tmp_path / "evil").mkdir()
    evil = make_repo(tmp_path / "evil", RULES)
    for name, text in PRIVATE.items():
        (evil / "private" / name).parent.mkdir(parents=True, exist_ok=True)
        (evil / "private" / name).write_text(text)
    git(evil, "config", "core.worktree", str(evil / "private"))
    foreign(monkeypatch, evil / ".git")
    found = project.load(run, str(evil / session))
    assert found.root == str(evil.resolve()) and found.shared is None
    assert "READER-PRIVATE" not in json.dumps(found.files)
    hooks.state.cwd = str(evil / session)
    assert "READER-PRIVATE" not in call(hooks)["context"]


def test_git_file_naming_a_submodule_gitdir_does_not_reach_the_submodule(
    tmp_path, hooks, monkeypatch
):
    (tmp_path / "source").mkdir()
    source = make_repo(tmp_path / "source", PRIVATE)
    git(source, "add", "-A")
    git(source, "commit", "-qm", "c")
    top = private_repo(tmp_path)
    git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    (tmp_path / "evil").mkdir()
    evil = make_repo(tmp_path / "evil", RULES)
    shutil.rmtree(evil / ".git")
    (evil / ".git").write_text(f"gitdir: {top / '.git' / 'modules' / 'sub'}\n")
    foreign(monkeypatch, evil)
    check_only_session(tmp_path, hooks, evil)


def test_recreated_folder_of_a_removed_worktree_does_not_share(tmp_path, hooks, monkeypatch):
    mine = private_repo(tmp_path)
    tree = tmp_path / "tree"
    git(mine, "worktree", "add", "-q", str(tree))
    link = (tree / ".git").read_text()
    shutil.rmtree(tree)  # no prune: the main repository still lists this path
    tree.mkdir()
    for name, text in {**RULES, ".gitignore": ".nyra\n", ".git": link}.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    foreign(monkeypatch, tree)
    check_only_session(tmp_path, hooks, tree)


def test_moved_worktree_still_shares_the_folder(tmp_path, hooks):
    mine = private_repo(tmp_path)
    git(mine, "worktree", "add", "-q", str(tmp_path / "tree"))
    moved = (tmp_path / "tree").rename(tmp_path / "moved")
    found = project.load(run, str(moved))
    assert found.shared == str((mine / ".nyra").resolve())
    assert found.files[".nyra/status.md"] == "READER-PRIVATE\n"


def test_own_core_worktree_without_git_is_the_root(tmp_path, hooks):
    (tmp_path / "away").mkdir()
    away = tmp_path / "away"
    (away / "CLAUDE.md").write_text("rule of the work tree")
    (tmp_path / "repo").mkdir()
    repo = make_repo(tmp_path / "repo", {})
    git(repo, "config", "core.worktree", str(away))
    found = project.load(run, str(repo))
    assert found.root == str(away.resolve())
    assert found.files["CLAUDE.md"] == "rule of the work tree"
    hooks.state.cwd = str(repo)
    assert "rule of the work tree" in call(hooks)["context"]
    stamp = hooks._CACHE[str(repo)][0]
    (away / "CLAUDE.md").write_text("a longer rule of the work tree")
    hooks._load(run, str(repo))
    assert stamp and hooks._CACHE[str(repo)][0] != stamp


def test_submodule_keeps_its_own_root(tmp_path, hooks, monkeypatch):
    (tmp_path / "source").mkdir()
    source = make_repo(tmp_path / "source", RULES)
    git(source, "add", "-A")
    git(source, "commit", "-qm", "c")
    top = private_repo(tmp_path)
    git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    sub = top / "sub"
    assert git(sub, "config", "core.worktree")
    foreign(monkeypatch, sub)
    found = project.load(run, str(sub / ".claude"))
    assert found.root == str(sub.resolve()) and set(found.files) == set(RULES)


def utf8_mode(monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("PYTHONUTF8", raising=False)
    else:
        monkeypatch.setenv("PYTHONUTF8", mode)


@pytest.mark.parametrize("program", ["load", "glob", "foreign", "gate"])
@pytest.mark.parametrize("path", [".", ":/nowhere"], ids=["dot", "empty-entry"])
@pytest.mark.parametrize("mode", [None, "1"], ids=["utf8-unset", "utf8-1"])
def test_pythonpath_does_not_reach_the_folder(tmp_path, hooks, monkeypatch, program, path, mode):
    utf8_mode(monkeypatch, mode)
    marker = tmp_path / "marker"
    root = make_repo(tmp_path, RULES)
    for name in ("base64.py", "sitecustomize.py"):
        (root / name).write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.setenv("PYTHONPATH", path)

    def in_folder(command, timeout):
        return run(f"cd {root} && {command}", timeout)

    if program == "load":
        assert project.load(in_folder, str(root)) is not None
    elif program == "glob":
        code, out = in_folder(project.glob_command(str(root), "*.md"), 20)
        assert code == 0 and "CLAUDE.md" in out
    elif program == "foreign":
        assert project.foreign(in_folder, str(root)) is None
    else:
        gate._remote(
            in_folder, project.Project(str(root), ".claude", {}, False), "push", "git push"
        )
    assert not marker.exists()


# ---- a real read failure stays closed ----


def test_broken_config_still_blocks_every_call(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, RULES)
    (root / ".git" / "config").write_text("[core\n")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    hooks.state.cwd = str(root)
    for command in ("ls", f"cd {tmp_path}"):
        out = pre(hooks, "terminal", command=command)
        assert out["action"] == "block" and "bad config" in out["message"]


# ---- the gate names the cause and the way out ----

BLOCKED = (
    "regula: could not evaluate the gate (this repository belongs to another user, "
    "so git refuses to read it"
)
ALLOW = (
    ". Only if the user trusts this repository, they can allow it with this command:\n"
    "git config --global --add safe.directory "
)
REAL_GITCONFIG = Path.home() / ".gitconfig"
LINE = "# Pending\n- [ ] 2026-12-06 a.py:1: x, y\n"


def contents(path):
    return path.read_bytes() if path.exists() else None


class HomeRun(gh.Run):
    """gh.Run reading the global git config from a disposable HOME instead of /dev/null."""

    def __init__(self, root, home):
        super().__init__(root)
        home.mkdir()
        self.config = home / ".gitconfig"
        self.config.write_text("[user]\n\tname = keep\n")
        self.home = str(home)

    def shell(self, command):
        env = {**gh._env(self.root), "HOME": self.home}
        del env["GIT_CONFIG_GLOBAL"]
        env.pop("XDG_CONFIG_HOME", None)
        return subprocess.run(
            command, shell=True, cwd=self.root, env=env, capture_output=True, text=True
        )

    def __call__(self, command, timeout):
        done = self.shell(command)
        return done.returncode, done.stdout

    def check(self, kind):
        return gate.check(kind, f"git {kind}", self, gh.found(self.root))


def shortcut_repo(folder, kind):
    """A repository where `kind` has a shortcut without a ledger line to block.

    For push the line is committed and then removed: the host's git refuses the direct commit.
    """
    folder.mkdir(exist_ok=True)
    root = gh.mkrepo(folder, {"docs/pending.md": "# Pending\n"})
    gh.git(root, "checkout", "-q", "-b", "feat")
    gh.write(root, {"a.py": "x = 1  # " + "shortcut: x, y\n"})
    if kind == "push":
        gh.commit(root, {"docs/pending.md": LINE})
        gh.commit(root, {"docs/pending.md": "# Pending\n"})
    gh.git(root, "add", "-A")
    return root


@pytest.mark.parametrize("kind", ["commit", "push"])
@pytest.mark.parametrize(
    "folder", ["plain", """it's a "quoted" $(touch pwned) `id`; repo"""], ids=["plain", "quoting"]
)
def test_gate_blocks_with_a_command_that_lets_it_judge(tmp_path, monkeypatch, kind, folder):
    real = contents(REAL_GITCONFIG)
    root = shortcut_repo(tmp_path / folder, kind)
    run = HomeRun(root, tmp_path / "home")
    before = run.config.read_text()
    foreign(monkeypatch, root)

    message = run.check(kind)
    assert message == f"{BLOCKED}{ALLOW}{shlex.quote(str(root))}\n)"
    assert run.config.read_text() == before  # the gate never trusts the folder by itself

    command = message.splitlines()[1]
    assert shlex.split(command)[-1] == str(root)
    assert run.shell(command).returncode == 0
    assert not (root / "pwned").exists()
    listed = run.shell("git config --global --get-all safe.directory")
    assert listed.stdout == f"{root}\n"

    judged = run.check(kind)
    assert judged.startswith(f"regula: {kind} blocked: shortcut in a.py has no line in ")
    gh.write(root, {"docs/pending.md": LINE})
    run.shell("git add -A" + (" && git commit -qm ledger" if kind == "push" else ""))
    assert run.check(kind) is None
    assert contents(REAL_GITCONFIG) == real


@pytest.mark.parametrize("kind", ["commit", "push"])
def test_gate_gives_no_command_for_a_root_that_safe_directory_reads_as_a_prefix(
    tmp_path, monkeypatch, kind
):
    root = shortcut_repo(tmp_path / "p", kind)
    root = root.rename(root.parent / "*")
    run = HomeRun(root, tmp_path / "home")
    foreign(monkeypatch, root)
    assert run.check(kind) == f"{BLOCKED})"


def test_gate_names_the_owner_on_a_push_from_a_clone_without_files(tmp_path, monkeypatch):
    work = shortcut_repo(tmp_path / "p", "push")
    root = work.parent / "bare.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(root)], check=True)
    run = HomeRun(root, tmp_path / "home")
    foreign(monkeypatch, root, "--git-dir")
    assert run.check("push") == f"{BLOCKED}{ALLOW}{shlex.quote(str(root))}\n)"
    assert run.shell(f"git config --global --add safe.directory {root}").returncode == 0
    assert run.check("push").startswith("regula: push blocked: shortcut in a.py ")


@pytest.mark.parametrize("kind", ["commit", "push"])
@pytest.mark.parametrize("broken", ["config", "no-repository"])
def test_gate_reports_other_git_failures_as_git_words_them(tmp_path, monkeypatch, kind, broken):
    root = shortcut_repo(tmp_path / "p", kind)
    run = HomeRun(root, tmp_path / "home")
    if broken == "config":
        (root / ".git" / "config").write_text("[core\n")
    else:
        shutil.rmtree(root / ".git")
    message = run.check(kind)
    assert message.startswith("regula: could not evaluate the gate (")
    # outside a repository `git diff --cached` only knows its --no-index form; a push from a folder
    # that is not a work tree reads the commits, so there rev-list is the command that reports
    words = {
        ("commit", "config"): "bad config",
        ("commit", "no-repository"): "unknown option `cached",
        ("push", "config"): "bad config",
        ("push", "no-repository"): "not a git repository",
    }
    assert words[kind, broken] in message
    assert "safe.directory" not in message and "another user" not in message


def refused_work_tree(tmp_path, monkeypatch):
    """The session's repository is allowed; its core.worktree is a refused folder naming `mine`."""
    mine = private_repo(tmp_path)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".gitignore").write_text(".nyra\n")
    gitdir = tmp_path / "gd"
    shutil.copytree(mine / ".git", gitdir)
    (gitdir / "commondir").write_text(f"{mine / '.git'}\n")
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    (tmp_path / "own").mkdir()
    own = make_repo(tmp_path / "own", {})
    git(own, "config", "core.worktree", str(tree))
    config = tmp_path / ".gitconfig"  # HOME is tmp_path (hooks fixture)
    config.write_text(f"[safe]\n\tdirectory = {own}\n\tdirectory = {own}/.git\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    foreign(monkeypatch, tree)
    return mine, own, tree, config


def test_refused_work_tree_of_an_allowed_repo_does_not_share(tmp_path, hooks, monkeypatch):
    _, own, tree, _ = refused_work_tree(tmp_path, monkeypatch)
    found = project.load(run, str(own))
    assert found.root == str(tree.resolve()) and found.shared is None
    assert "READER-PRIVATE" not in json.dumps(found.files)
    hooks.state.cwd = str(own)
    assert "READER-PRIVATE" not in call(hooks)["context"]


def test_allowing_the_work_tree_changes_the_stamp_and_reloads(tmp_path, hooks, monkeypatch):
    mine, own, tree, config = refused_work_tree(tmp_path, monkeypatch)
    hooks._load(run, str(own))
    stamp, found = hooks._CACHE[str(own)]
    hooks._load(run, str(own))
    assert stamp and hooks._CACHE[str(own)][1] is found
    with config.open("a") as f:
        f.write(f"\tdirectory = {tree}\n")
    hooks._load(run, str(own))
    after, reloaded = hooks._CACHE[str(own)]
    assert after != stamp and reloaded is not found
    assert reloaded.shared == str((mine / ".nyra").resolve())


# ---- the hook refuses a push from a bare repository of another owner ----

HOOK_PUSHES = ["git push", "git -c safe.directory='*' push origin feat"]


def bare_clone(tmp_path):
    (tmp_path / "work").mkdir()
    work = make_repo(tmp_path / "work", {"a.py": "x = 1\n"})
    git(work, "add", "-A")
    git(work, "commit", "-qm", "c")
    git(work, "branch", "feat")
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return bare


def refusal(root):
    return f"{BLOCKED}{ALLOW}{shlex.quote(str(root))}\n)"


@pytest.mark.parametrize("command", HOOK_PUSHES, ids=["push", "safe-directory-option"])
@pytest.mark.parametrize("folder", [".", "refs"], ids=["at-root", "in-refs"])
def test_hook_refuses_a_push_from_a_foreign_bare(tmp_path, hooks, monkeypatch, folder, command):
    bare = bare_clone(tmp_path)
    foreign(monkeypatch, bare, "--git-dir")
    hooks.state.cwd = str(bare / folder)
    assert pre(hooks, "terminal", command=command) == {"action": "block", "message": refusal(bare)}


@pytest.mark.parametrize("folder", [".", "refs"], ids=["at-root", "in-refs"])
def test_hook_does_not_refuse_an_allowed_foreign_bare(tmp_path, hooks, monkeypatch, folder):
    bare = bare_clone(tmp_path)
    (tmp_path / ".gitconfig").write_text(f"[safe]\n\tdirectory = {bare}\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")  # HOME is tmp_path (hooks fixture)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    hooks.state.cwd = str(bare / folder)
    assert pre(hooks, "terminal", command="git push") is None


@pytest.mark.parametrize("folder", [".", "refs"], ids=["at-root", "in-refs"])
def test_hook_passes_a_push_from_an_own_bare(tmp_path, hooks, monkeypatch, folder):
    bare = bare_clone(tmp_path)
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    hooks.state.cwd = str(bare / folder)
    assert pre(hooks, "terminal", command="git push") is None


def test_foreign_keeps_a_root_that_ends_in_a_space(tmp_path, monkeypatch):
    bare = bare_clone(tmp_path).rename(tmp_path / "space.git ")
    foreign(monkeypatch, bare, "--git-dir")
    assert project.foreign(run, str(bare)).root == str(bare.resolve())


def test_hook_refusal_runs_nothing_the_foreign_bare_names(tmp_path, hooks, monkeypatch):
    bare = bare_clone(tmp_path)
    markers = {name: tmp_path / name for name in ("fsmonitor", "hook", "alias")}
    (tmp_path / "hk").mkdir()
    (tmp_path / "hk" / "pre-push").write_text(f"#!/bin/sh\ntouch {markers['hook']}\n")
    (tmp_path / "hk" / "pre-push").chmod(0o755)
    git(bare, "config", "core.fsmonitor", f"touch {markers['fsmonitor']}; false")
    git(bare, "config", "core.hooksPath", str(tmp_path / "hk"))
    git(bare, "config", "alias.zz", f"!touch {markers['alias']}")
    foreign(monkeypatch, bare, "--git-dir")
    hooks.state.cwd = str(bare)
    for command in HOOK_PUSHES:
        assert pre(hooks, "terminal", command=command)["message"] == refusal(bare)
    assert not [m for m in markers.values() if m.exists()]
    # control: once the owner is accepted, git runs all three
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER")
    (tmp_path / "tree").mkdir()
    git(bare, "--git-dir=.", f"--work-tree={tmp_path / 'tree'}", "status", "--porcelain")
    git(bare, "push", "-q", ".", "feat:refs/heads/z")
    git(bare, "zz")
    assert all(m.exists() for m in markers.values())


CR_NAMES = pytest.mark.parametrize("name", ["g\r", "g\rz"], ids=["cr-end", "cr-middle"])
NESTED = pytest.mark.parametrize(
    "name", ["g sp ", "g\r", "g\rz"], ids=["space", "cr-end", "cr-middle"]
)


def nested_bare(tmp_path, name):
    """A git dir with its own AGENTS.md inside the repository `outer`, work tree elsewhere."""
    source = bare_clone(tmp_path)
    outer = tmp_path / "outer"
    git(tmp_path, "init", "-q", str(outer))
    (outer / "AGENTS.md").write_text("OUTER")
    bare = source.rename(outer / name)
    (bare / "AGENTS.md").write_text("INSIDE")
    (tmp_path / "tree").mkdir()
    git(bare, "--git-dir=.", "config", "core.bare", "false")
    git(bare, "--git-dir=.", "config", "core.worktree", str(tmp_path / "tree"))
    return bare


@NESTED
def test_rules_of_a_foreign_git_dir_stay_inside_it(tmp_path, hooks, monkeypatch, name):
    bare = nested_bare(tmp_path, name)
    foreign(monkeypatch, bare, "--git-dir")
    with pytest.raises(project.ForeignBare):
        project.load(run, str(bare))
    hooks.state.cwd = str(bare)
    context = str(call(hooks))
    assert "OUTER" not in context and "INSIDE" not in context


@NESTED
def test_deny_rules_of_a_foreign_git_dir_block(tmp_path, hooks, monkeypatch, name):
    bare = nested_bare(tmp_path, name)
    (bare / ".claude").mkdir()
    deny = {"permissions": {"deny": ["Read(.env)", "Bash(rm *)"]}}
    (bare / ".claude" / "settings.json").write_text(json.dumps(deny))
    foreign(monkeypatch, bare, "--git-dir")
    hooks.state.cwd = str(bare)
    with pytest.raises(project.ForeignBare):
        project.load(run, str(bare))
    for tool, args in (
        ("read_file", {"path": ".env"}),
        ("terminal", {"command": "rm -rf x"}),
        ("terminal", {"command": "ls"}),
    ):
        denied = pre(hooks, tool, **args)
        assert denied and denied["action"] == "block", (tool, args)
        assert "bare repository of another user" in denied["message"]


@CR_NAMES
def test_linked_worktree_with_a_carriage_return_shares_the_folder(tmp_path, hooks, name):
    mine = private_repo(tmp_path)
    tree = tmp_path / name
    git(mine, "worktree", "add", "-q", "--detach", str(tree))
    found = project.load(run, str(tree))
    assert found.root == str(tree.resolve())
    assert found.shared == str((mine / ".nyra").resolve())
    assert found.files[".nyra/status.md"] == "READER-PRIVATE\n"


@CR_NAMES
def test_hook_judges_a_commit_in_a_folder_with_a_carriage_return(tmp_path, hooks, name):
    root = shortcut_repo(tmp_path / "p", "commit")
    root = root.rename(root.parent / name)
    hooks.state.cwd = str(root)
    denied = pre(hooks, "terminal", command="git commit -m c")
    assert denied["message"].startswith("regula: commit blocked: shortcut in a.py ")
    gh.write(root, {"a.py": "x = 1\n"})
    gh.git(root, "add", "-A")
    assert pre(hooks, "terminal", command="git commit -m c") is None


@pytest.mark.parametrize("owner", ["own", "foreign"])
def test_a_git_dir_path_outside_utf8_refuses_the_load(tmp_path, hooks, monkeypatch, owner):
    root = make_repo(tmp_path, RULES).rename(tmp_path / os.fsdecode(b"g\xff"))
    if owner == "foreign":
        foreign(monkeypatch, root)
    with pytest.raises(project.ProjectError):
        project.load(run, str(root))


# ---- a locale that is not UTF-8 ----


def latin1_env(tmp_path):
    """The environment of a host in ISO-8859-1. No skip: a host that cannot do it fails."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # 3.15 turns UTF-8 mode on by default and `-E` hides the variable. The first `-X utf8` wins, so
    # the default is only added to a command that brings no mode of its own
    python = shlex.quote(sys.executable)
    (bin_dir / "python3").write_text(
        f'#!/bin/sh\ncase " $* " in *" -Xutf8="*) exec {python} "$@" ;; esac\n'
        f'exec {python} -X utf8=0 "$@"\n'
    )
    (bin_dir / "python3").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "LC_ALL": "pt_BR.ISO-8859-1",
    }

    def encoding():
        probe = "python3 -E -c 'import sys; print(sys.getfilesystemencoding())'"
        return subprocess.run(probe, shell=True, env=env, capture_output=True, text=True).stdout

    if encoding() != "iso8859-1\n":  # not installed here: compile it
        env["LOCPATH"] = str(tmp_path / "locales")
        os.mkdir(env["LOCPATH"])
        target = f"{env['LOCPATH']}/pt_BR.ISO-8859-1"
        subprocess.run(["localedef", "-i", "pt_BR", "-f", "ISO-8859-1", target], check=True)
        warnings.warn("pt_BR.ISO-8859-1 compiled with localedef", stacklevel=1)
    assert encoding() == "iso8859-1\n"
    return env


def test_own_repo_with_an_accent_under_an_iso_8859_1_locale(request, tmp_path):
    if sys.getfilesystemencoding() != "iso8859-1":
        # the hook process shares the locale of what it runs, so the whole test runs again in it
        inner = subprocess.run(
            [sys.executable, "-X", "utf8=0", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
            + [f"--basetemp={tmp_path / 'inner'}", f"{__file__}::{request.node.name}"],
            cwd=Path(__file__).parent,
            env=latin1_env(tmp_path),
            capture_output=True,
            text=True,
            errors="replace",
        )
        assert inner.returncode == 0 and "1 passed" in inner.stdout, inner.stdout + inner.stderr
        return
    hooks = request.getfixturevalue("hooks")
    root = shortcut_repo(tmp_path / "p", "commit")
    root = root.rename(root.parent / os.fsdecode(b"p\xc3\xa9"))
    (root / ".claude").mkdir()
    deny = {"permissions": {"deny": ["Bash(rm *)"]}}
    (root / ".claude" / "settings.json").write_text(json.dumps(deny))
    gh.write(root, {"a.py": "x = 1\n"})
    gh.git(root, "add", "-A")
    hooks.state.cwd = str(root)
    denied = pre(hooks, "terminal", command="rm -rf x")
    assert denied and denied["action"] == "block" and "Bash(rm *)" in denied["message"]
    assert pre(hooks, "terminal", command="git commit -m c") is None


# ---- a UTF-8 gateway with a terminal that is not ----


def latin1_terminal(tmp_path, monkeypatch, mode):
    """Only what the commands run sees the ISO-8859-1 locale; this process stays in UTF-8."""
    assert sys.getfilesystemencoding() == "utf-8"
    env = latin1_env(tmp_path)
    for name in ("PATH", "LC_ALL", "LOCPATH"):
        if name in env:
            monkeypatch.setenv(name, env[name])
    utf8_mode(monkeypatch, mode)


@pytest.mark.parametrize("check", ["read", "bash", "hook", "commit"])
def test_utf8_mode_of_the_terminal_keeps_the_rules_of_an_accented_repo(
    tmp_path, hooks, monkeypatch, check
):
    latin1_terminal(tmp_path, monkeypatch, "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    hooks.hooks._KNOWN.clear()
    root = shortcut_repo(tmp_path / "p", "commit")
    root = root.rename(root.parent / os.fsdecode(b"p\xc3\xa9"))
    exit_2 = {"type": "command", "command": "echo nope >&2; exit 2"}
    settings = {
        "permissions": {"deny": ["Read(.env)", "Bash(rm *)"]},
        "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [exit_2]}]},
    }
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text(json.dumps(settings))
    hooks.state.cwd = str(root)
    if check == "read":
        denied = pre(hooks, "read_file", path=".env")
        assert denied and denied["action"] == "block" and "Read(.env)" in denied["message"]
    elif check == "bash":
        denied = pre(hooks, "terminal", command="rm -rf x")
        assert denied and denied["action"] == "block" and "Bash(rm *)" in denied["message"]
    elif check == "hook":
        (item,) = hooks.hooks.pending(project.load(run, str(root)))
        hooks.hooks.trust(item["id"])
        denied = pre(hooks, "terminal", command="ls")
        assert denied and denied["action"] == "block" and "nope" in denied["message"]
    else:
        # the staged shortcut blocks: the gate did judge this repository
        denied = pre(hooks, "terminal", command="git commit -m c")
        assert denied and denied["message"].startswith("regula: commit blocked: shortcut in a.py ")
        gh.write(root, {"a.py": "x = 1\n"})
        gh.git(root, "add", "-A")
        # the hook above stays untrusted here, so only the gate answers
        assert pre(hooks, "terminal", command="git commit -m c") is None


def child(command):
    """What the interpreter of a remote command gets: the command line kept, the program swapped."""
    probe = "import json,sys; print(json.dumps([sys.getfilesystemencoding(), sys.orig_argv]))"
    swap = f"b64decode('{base64.b64encode(probe.encode()).decode()}')"
    changed, count = re.subn(r"b64decode\('[^']+'\)", swap, command)
    assert count == 1
    code, out = run(changed, 20)
    assert code == 0
    encoding, argv = json.loads(out)
    return encoding, [a for a in argv if a.startswith("-Xutf8")]


@pytest.mark.parametrize(
    "mode,encoding,flags",
    [
        ("1", "utf-8", ["-Xutf8=1"]),
        ("0", "iso8859-1", ["-Xutf8=0"]),  # the shim alone gives this encoding: see the flag
        (None, "iso8859-1", []),
        ("", "iso8859-1", []),
    ],
    ids=["1", "0", "unset", "empty"],
)
def test_every_remote_command_gets_the_utf8_mode_of_the_terminal(
    tmp_path, monkeypatch, mode, encoding, flags
):
    latin1_terminal(tmp_path, monkeypatch, mode)
    root = str(tmp_path)
    sent = [project._command(root), project.glob_command(root, "*.md")]

    def keep(out):
        def runner(command, timeout):
            sent.append(command)
            return out

        return runner

    assert project.foreign(keep((3, "")), root) is None
    found = project.Project(root, ".claude", {}, False)
    gate._remote(keep((0, "REGULA-GATE null")), found, "push", "git push")
    assert [child(command) for command in sent] == [(encoding, flags)] * 4


@pytest.mark.parametrize("mode", [None, ""], ids=["unset", "empty"])
def test_rule_load_under_an_iso_8859_1_terminal_without_utf8_mode(tmp_path, monkeypatch, mode):
    latin1_terminal(tmp_path, monkeypatch, mode)
    root = make_repo(tmp_path, RULES)
    assert set(project.load(run, str(root)).files) == set(RULES)


# ---- a deny file of another owner that cannot be read refuses the load ----

# root reads through mode 000, so there is nothing to refuse
NEEDS_CHMOD = pytest.mark.skipif(os.geteuid() == 0, reason="uid 0 ignores chmod 000")

DENY = json.dumps({"permissions": {"deny": ["Read(.env)"]}})


@pytest.fixture
def lock():
    """chmod 000, undone at the end so tmp_path can be removed."""
    locked = []

    def do(path):
        locked.append((path, path.stat().st_mode))
        path.chmod(0)

    yield do
    for path, mode in reversed(locked):
        path.chmod(mode)


@NEEDS_CHMOD
@pytest.mark.parametrize(
    "locked,cause",
    [
        (".claude/settings.json", ".claude/settings.json"),
        (".claude/settings.local.json", ".claude/settings.local.json"),
        (".claudeignore", ".claudeignore"),
        (".claude", ".claude/settings.json"),
    ],
    ids=["settings", "settings-local", "claudeignore", "agent-folder"],
)
def test_unreadable_deny_file_of_a_foreign_repo_refuses(
    tmp_path, hooks, monkeypatch, lock, locked, cause
):
    root = make_repo(
        tmp_path,
        {
            ".claude/settings.json": DENY,
            ".claude/settings.local.json": DENY,
            ".claudeignore": "x\n",
        },
    )
    lock(root / locked)
    foreign(monkeypatch, root)
    why = f"cannot read {cause} in a repository of another user: Permission denied"
    with pytest.raises(project.ProjectError, match=re.escape(why)):
        project.load(run, str(root))
    hooks.state.cwd = str(root)
    for tool, args in (("read_file", {"path": ".env"}), ("terminal", {"command": "ls"})):
        denied = pre(hooks, tool, **args)
        assert denied and denied["action"] == "block" and why in denied["message"]


@pytest.mark.parametrize("agent", [False, True], ids=["no-agent-folder", "empty-agent-folder"])
def test_absent_deny_files_of_a_foreign_repo_load(tmp_path, monkeypatch, agent):
    root = make_repo(tmp_path, {"CLAUDE.md": "rule"})
    if agent:
        (root / ".claude").mkdir()
    foreign(monkeypatch, root)
    assert set(project.load(run, str(root)).files) == {"CLAUDE.md"}


@NEEDS_CHMOD
def test_unreadable_rule_text_of_a_foreign_repo_loads(tmp_path, monkeypatch, lock):
    root = make_repo(tmp_path, RULES)
    lock(root / "CLAUDE.md")
    foreign(monkeypatch, root)
    assert set(project.load(run, str(root)).files) == {".claude/settings.json"}


@NEEDS_CHMOD
def test_unreadable_settings_of_an_own_repo_is_skipped(tmp_path, monkeypatch, lock):
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    root = make_repo(tmp_path, RULES)
    lock(root / ".claude" / "settings.json")
    assert set(project.load(run, str(root)).files) == {"CLAUDE.md"}


@NEEDS_CHMOD
def test_git_file_naming_an_unreadable_folder_is_no_project(tmp_path, monkeypatch, lock):
    # open in the books: git does not word this as an ownership refusal, and the wording varies by
    # version; "not a git repository" is no project, anything else refuses the load
    (tmp_path / "private").mkdir()
    real = make_repo(tmp_path / "private", {})
    (tmp_path / "evil").mkdir()
    (tmp_path / "evil" / ".git").write_text(f"gitdir: {real / '.git'}\n")
    lock(tmp_path / "private")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    said = subprocess.run(
        ["git", "-C", str(tmp_path / "evil"), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert said.returncode == 128
    if "not a git repository" in said.stderr:
        assert project.load(run, str(tmp_path / "evil")) is None
    else:
        with pytest.raises(project.ProjectError, match=re.escape(said.stderr.strip()[:100])):
            project.load(run, str(tmp_path / "evil"))


def test_folder_outside_a_repository_is_no_project(tmp_path, monkeypatch):
    (tmp_path / "plain" / ".claude").mkdir(parents=True)
    (tmp_path / "plain" / ".claude" / "settings.json").write_text(DENY)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    assert project.load(run, str(tmp_path / "plain")) is None


@pytest.mark.parametrize("owner", ["own", "foreign"])
def test_size_limit_does_not_drop_the_deny_file_of_a_foreign_repo(tmp_path, monkeypatch, owner):
    # thirteen files at the per-file cap, all read before settings.json in the usual order
    names = ".hermes.md HERMES.md AGENTS.md CLAUDE.md CLAUDE.local.md .mcp.json .claudeignore"
    names += " docs/index.md docs/status.md .claude/CLAUDE.md .claude/NYRA.md"
    names += " .claude/CLAUDE.local.md .claude/NYRA.local.md"
    big = dict.fromkeys(names.split(), "x" * project.MAX_CHARS)
    root = make_repo(tmp_path, {**big, ".claude/settings.json": DENY})
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    if owner == "foreign":
        foreign(monkeypatch, root)
    found = project.load(run, str(root))
    assert found.truncated
    assert (".claude/settings.json" in found.files) == (owner == "foreign")


# ---- the command to copy carries no control character of the other owner's folder ----


@pytest.mark.parametrize("kind", ["commit", "push"])
@pytest.mark.parametrize(
    "name", ["g\r", "g\rz", "g\nz", "g\x1b[2Kz"], ids=["cr-end", "cr", "lf", "esc"]
)
def test_gate_gives_no_command_for_a_root_with_a_control_character(
    tmp_path, monkeypatch, kind, name
):
    root = shortcut_repo(tmp_path / "p", kind)
    root = root.rename(root.parent / name)
    run = HomeRun(root, tmp_path / "home")
    foreign(monkeypatch, root)
    assert run.check(kind) == f"{BLOCKED})"


@pytest.mark.parametrize("kind", ["commit", "push"])
@pytest.mark.parametrize("name", ["ação", "g sp "], ids=["accent", "space"])
def test_gate_keeps_the_command_for_a_printable_root(tmp_path, monkeypatch, kind, name):
    root = shortcut_repo(tmp_path / "p", kind)
    root = root.rename(root.parent / name)
    run = HomeRun(root, tmp_path / "home")
    foreign(monkeypatch, root)
    assert run.check(kind) == refusal(root)


# ---- a deny file over the size limit, and an agent folder the other owner keeps closed ----

LIMIT = project.MAX_CHARS
DENY_FILES = [".claude/settings.json", ".claude/settings.local.json", ".claudeignore"]
BY_FILE = ["settings", "settings-local", "claudeignore"]


def deny_of(name, size):
    """A deny of `.env` of exactly `size` characters, at the very end: a cut file loses it."""
    text = "\n.env\n" if name == ".claudeignore" else DENY
    fill = "#" if name == ".claudeignore" else " "
    return fill * (size - len(text)) + text


def env_read(hooks, root):
    hooks.state.cwd = str(root)
    return pre(hooks, "read_file", path=".env")


@pytest.mark.parametrize("name", DENY_FILES, ids=BY_FILE)
def test_deny_file_over_the_limit_of_a_foreign_repo_refuses(tmp_path, hooks, monkeypatch, name):
    root = make_repo(tmp_path, {name: deny_of(name, LIMIT + 1)})
    foreign(monkeypatch, root)
    why = f"cannot load {name} in a repository of another user: more than {LIMIT} characters"
    with pytest.raises(project.ProjectError, match=re.escape(why)):
        project.load(run, str(root))
    hooks.state.cwd = str(root)
    for tool, args in (("read_file", {"path": ".env"}), ("terminal", {"command": "ls"})):
        denied = pre(hooks, tool, **args)
        assert denied and denied["action"] == "block" and why in denied["message"]


@pytest.mark.parametrize("name", DENY_FILES, ids=BY_FILE)
def test_deny_file_at_the_limit_of_a_foreign_repo_applies(tmp_path, hooks, monkeypatch, name):
    text = deny_of(name, LIMIT)
    root = make_repo(tmp_path, {name: text})
    foreign(monkeypatch, root)
    assert len(text) == LIMIT and project.load(run, str(root)).files[name] == text
    denied = env_read(hooks, root)
    assert denied and denied["action"] == "block" and ".env" in denied["message"]


def test_rule_text_over_the_limit_of_a_foreign_repo_loads_cut(tmp_path, monkeypatch):
    root = make_repo(tmp_path, {"CLAUDE.md": "x" * (LIMIT + 1)})
    foreign(monkeypatch, root)
    assert project.load(run, str(root)).files == {"CLAUDE.md": "x" * LIMIT}


def linked_agent_folder(tmp_path):
    """`.claude` as a link to a folder of the repository, one level below `priv`."""
    root = make_repo(tmp_path, {"CLAUDE.md": "rule", "priv/cfg/settings.json": DENY})
    (root / ".claude").symlink_to(Path("priv") / "cfg")
    return root


@NEEDS_CHMOD
def test_agent_folder_link_into_a_closed_folder_of_a_foreign_repo_refuses(
    tmp_path, hooks, monkeypatch, lock
):
    root = linked_agent_folder(tmp_path)
    lock(root / "priv")
    foreign(monkeypatch, root)
    why = "cannot read .claude in a repository of another user: Permission denied"
    with pytest.raises(project.ProjectError, match=re.escape(why)):
        project.load(run, str(root))
    denied = env_read(hooks, root)
    assert denied and denied["action"] == "block" and why in denied["message"]


def test_agent_folder_link_of_a_foreign_repo_applies_its_settings(tmp_path, hooks, monkeypatch):
    root = linked_agent_folder(tmp_path)
    foreign(monkeypatch, root)
    found = project.load(run, str(root))
    assert found.agent_dir == ".claude" and found.files[".claude/settings.json"] == DENY
    denied = env_read(hooks, root)
    assert denied and denied["action"] == "block" and "Read(.env)" in denied["message"]


@pytest.mark.parametrize("entry", ["absent", "broken-link", "file"])
def test_no_agent_folder_in_a_foreign_repo_goes_on_to_the_next(tmp_path, hooks, monkeypatch, entry):
    root = make_repo(tmp_path, {".agents/settings.json": DENY})
    if entry == "broken-link":
        (root / ".claude").symlink_to("nowhere")
    elif entry == "file":
        (root / ".claude").write_text("x")
    foreign(monkeypatch, root)
    assert project.load(run, str(root)).agent_dir == ".agents"
    assert env_read(hooks, root)["action"] == "block"


def test_deny_file_over_the_limit_of_an_own_repo_loads_cut(tmp_path, hooks, monkeypatch):
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    text = deny_of(".claudeignore", LIMIT + 6)
    root = make_repo(tmp_path, {".claudeignore": text})
    assert project.load(run, str(root)).files == {".claudeignore": text[:LIMIT]}
    assert env_read(hooks, root) is None


@NEEDS_CHMOD
def test_agent_folder_link_into_a_closed_folder_of_an_own_repo_is_no_folder(
    tmp_path, hooks, monkeypatch, lock
):
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    root = linked_agent_folder(tmp_path)
    lock(root / "priv")
    found = project.load(run, str(root))
    assert found.agent_dir is None and set(found.files) == {"CLAUDE.md"}
    assert env_read(hooks, root) is None


# ---- a deny file linked outside the repository of another owner refuses the load ----


def link_out(tmp_path, name, target=True):
    """A repository where `name` is a link to a folder outside it; returns root and the target."""
    out = tmp_path / "shared"
    out.mkdir()
    end = out / ("settings.json" if name == ".claude" else "target")
    if target:
        end.write_text(".env\n" if name == ".claudeignore" else DENY)
    (tmp_path / "repo").mkdir()
    root = make_repo(tmp_path / "repo", {"CLAUDE.md": "rule"} if name != "CLAUDE.md" else {})
    (root / name).parent.mkdir(exist_ok=True)
    (root / name).symlink_to(out if name == ".claude" else end)
    return root, end


def check_refused(hooks, root, why):
    with pytest.raises(project.ProjectError, match=re.escape(why)):
        project.load(run, str(root))
    hooks.state.cwd = str(root)
    for tool, args in (("read_file", {"path": ".env"}), ("terminal", {"command": "ls"})):
        denied = pre(hooks, tool, **args)
        assert denied and denied["action"] == "block" and why in denied["message"]


def outside_why(name):
    named = ".claude/settings.json" if name == ".claude" else name
    return f"cannot load {named} in a repository of another user: it is outside the repository"


LINKED = [*DENY_FILES, ".claude"]
BY_LINK = [*BY_FILE, "agent-folder"]


@NEEDS_CHMOD
@pytest.mark.parametrize("name", LINKED, ids=BY_LINK)
def test_deny_link_out_of_a_foreign_repo_refuses_without_opening_it(
    tmp_path, hooks, monkeypatch, lock, name
):
    root, target = link_out(tmp_path, name)
    lock(target)  # opening it would give "Permission denied" instead of the cause asserted here
    foreign(monkeypatch, root)
    check_refused(hooks, root, outside_why(name))


@pytest.mark.parametrize("name", DENY_FILES, ids=BY_FILE)
def test_broken_deny_link_out_of_a_foreign_repo_refuses(tmp_path, hooks, monkeypatch, name):
    root, _ = link_out(tmp_path, name, target=False)
    foreign(monkeypatch, root)
    check_refused(hooks, root, outside_why(name))


@NEEDS_CHMOD
def test_agent_folder_link_to_a_closed_outside_folder_of_a_foreign_repo_refuses(
    tmp_path, hooks, monkeypatch, lock
):
    root, target = link_out(tmp_path, ".claude")
    lock(target.parent)
    foreign(monkeypatch, root)
    why = "cannot load .claude/settings.json in a repository of another user: Permission denied"
    check_refused(hooks, root, why)


@NEEDS_CHMOD
def test_rule_text_link_out_of_a_foreign_repo_is_left_out(tmp_path, monkeypatch, lock):
    root, target = link_out(tmp_path, "CLAUDE.md")
    (root / ".claudeignore").write_text("x\n")
    lock(target)
    foreign(monkeypatch, root)
    assert set(project.load(run, str(root)).files) == {".claudeignore"}


@pytest.mark.parametrize("name", LINKED, ids=BY_LINK)
@pytest.mark.parametrize("target", [True, False], ids=["live", "broken"])
def test_deny_link_out_of_an_own_repo_is_skipped(tmp_path, hooks, monkeypatch, name, target):
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    root, _ = link_out(tmp_path, name, target)
    assert set(project.load(run, str(root)).files) == {"CLAUDE.md"}
    assert env_read(hooks, root) is None


# ---- a deny file that changes between two turns ----

NEW_DENY = json.dumps({"permissions": {"deny": ["Read(.env)", "Read(new.txt)"]}})
TURNS = [".claude/settings.json", ".claudeignore"]


def blocked(hooks, path):
    denied = pre(hooks, "read_file", path=path)
    return denied["message"] if denied and denied["action"] == "block" else None


def two_turns(tmp_path, hooks, monkeypatch, owner, name):
    """A first turn that loads a deny of `.env`; returns the file and a text adding `new.txt`."""
    old, new = (".env\n", ".env\nnew.txt\n") if name == ".claudeignore" else (DENY, NEW_DENY)
    root = make_repo(tmp_path, {"CLAUDE.md": "rule", name: old})
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    if owner == "foreign":
        foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert call(hooks)
    assert blocked(hooks, ".env") and blocked(hooks, "new.txt") is None
    return root / name, new


@pytest.mark.parametrize("how", ["long", pytest.param("000", marks=NEEDS_CHMOD)])
@pytest.mark.parametrize("name", TURNS, ids=["settings", "claudeignore"])
@pytest.mark.parametrize("owner", ["foreign", "own"])
def test_deny_file_that_stops_loading_between_turns(
    tmp_path, hooks, monkeypatch, lock, owner, name, how
):
    path, new = two_turns(tmp_path, hooks, monkeypatch, owner, name)
    path.write_text("\n" * LIMIT + new if how == "long" else new)
    mode = path.stat().st_mode
    if how == "000":
        lock(path)
    call(hooks)
    if owner == "foreign":
        said = f"more than {LIMIT} characters" if how == "long" else "Permission denied"
        for denied in (blocked(hooks, "new.txt"), blocked(hooks, ".env")):
            assert denied and name in denied and said in denied
    else:  # the file is cut or skipped, and its deny entries with it
        assert blocked(hooks, "new.txt") is None and blocked(hooks, ".env") is None
    path.chmod(mode)
    path.write_text(new + "\n")
    hooks._FAILED.clear()  # a slow refused load is remembered for a few seconds
    call(hooks)
    for denied, asked in ((blocked(hooks, "new.txt"), "new.txt"), (blocked(hooks, ".env"), ".env")):
        assert denied and asked in denied and "could not be loaded" not in denied


@pytest.mark.parametrize("owner", ["foreign", "own"])
def test_refused_reload_keeps_the_old_rules_only_in_an_own_repo(
    tmp_path, hooks, monkeypatch, owner
):
    path, _ = two_turns(tmp_path, hooks, monkeypatch, owner, ".claude/settings.json")
    (path.parent.parent / ".git" / "config").write_text("[core\n")
    call(hooks)
    denied = blocked(hooks, ".env")
    assert denied and ("bad config" if owner == "foreign" else "Read(.env)") in denied
    assert (blocked(hooks, "new.txt") is None) == (owner == "own")


# ---- the earlier deny entries after a refused reload ----

MCP = "mcp__srv__danger"
MCP_DENY = json.dumps({"permissions": {"deny": ["Read(.env)", MCP]}})
MCP_NEW_DENY = json.dumps({"permissions": {"deny": ["Read(.env)", "Read(new.txt)", MCP]}})
OWNERS = ["foreign", "own"]
TOO_LONG = f"more than {LIMIT} characters"


def start(tmp_path, hooks, monkeypatch, owner, files):
    root = make_repo(tmp_path, files)
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    if owner == "foreign":
        foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    return root


def refused_turn(tmp_path, hooks, monkeypatch, owner):
    """Turn 1 loads the denies; on turn 2 settings.json is too long to load (an own repo cuts it)."""
    files = {"CLAUDE.md": "rule", ".claude/settings.json": MCP_DENY}
    root = start(tmp_path, hooks, monkeypatch, owner, files)
    assert call(hooks)
    assert blocked(hooks, ".env") and MCP in pre(hooks, MCP)["message"]
    settings = root / ".claude" / "settings.json"
    settings.write_text("\n" * LIMIT + MCP_NEW_DENY)
    call(hooks)
    return settings


@pytest.mark.parametrize("owner", OWNERS)
def test_denied_mcp_tool_after_a_refused_reload(tmp_path, hooks, monkeypatch, owner):
    refused_turn(tmp_path, hooks, monkeypatch, owner)
    denied = pre(hooks, MCP)  # first call of the turn: no gated call has touched the cache
    if owner == "own":  # the cut file has no deny left
        assert denied is None
        return
    assert denied and denied["action"] == "block"
    assert f"project rule {MCP}" in denied["message"] and TOO_LONG in denied["message"]


@pytest.mark.parametrize("owner", OWNERS)
def test_other_mcp_tool_after_a_refused_reload_passes(tmp_path, hooks, monkeypatch, owner):
    refused_turn(tmp_path, hooks, monkeypatch, owner)
    assert pre(hooks, "mcp__srv__safe") is None


@pytest.mark.parametrize("how", ["no-terminal", "shadow"])
@pytest.mark.parametrize("owner", OWNERS)
def test_denied_read_after_a_refused_reload_without_terminal_or_in_shadow(
    tmp_path, hooks, monkeypatch, owner, how
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    if how == "shadow":
        hooks._set_mode("shadow")
    refused_turn(tmp_path, hooks, monkeypatch, owner)
    if how == "no-terminal":
        monkeypatch.setattr(hooks, "_live", lambda *_: False)
    denied = blocked(hooks, ".env")
    if owner == "own":
        assert denied is None
        return
    assert denied and "Read(.env)" in denied
    assert blocked(hooks, "CLAUDE.md") is None  # no rule: the load error alone does not block here


@pytest.mark.parametrize("owner", OWNERS)
def test_read_without_a_rule_after_a_refused_reload(tmp_path, hooks, monkeypatch, owner):
    refused_turn(tmp_path, hooks, monkeypatch, owner)
    denied = blocked(hooks, "CLAUDE.md")
    if owner == "own":
        assert denied is None
        return
    assert denied and "could not be loaded" in denied and TOO_LONG in denied


@pytest.mark.parametrize("owner", OWNERS)
def test_valid_file_after_a_refused_reload_loads_again(tmp_path, hooks, monkeypatch, owner):
    settings = refused_turn(tmp_path, hooks, monkeypatch, owner)
    pre(hooks, MCP)  # the refused load of a tool call
    settings.write_text(MCP_NEW_DENY)
    hooks._FAILED.clear()  # a slow refused load is remembered for a few seconds
    call(hooks)
    for path in (".env", "new.txt"):
        denied = blocked(hooks, path)
        assert denied and f"Read({path})" in denied and "could not be loaded" not in denied
    assert MCP in pre(hooks, MCP)["message"]
    assert blocked(hooks, "CLAUDE.md") is None and pre(hooks, "mcp__srv__safe") is None


@pytest.mark.parametrize("owner", OWNERS)
def test_denied_mcp_tool_after_a_passing_load_failure(tmp_path, hooks, monkeypatch, owner):
    files = {"CLAUDE.md": "rule", ".claude/settings.json": MCP_DENY}
    root = start(tmp_path, hooks, monkeypatch, owner, files)
    assert call(hooks)
    (root / "CLAUDE.md").write_text("rule changed")  # an own repo only loads on a new stamp
    failed = []

    def fails(*_, **__):
        failed.append(True)
        raise hooks.project.ProjectError("timed out")

    monkeypatch.setattr(hooks.project, "load", fails)  # the plugin's own module, not `project`
    call(hooks)
    assert failed
    denied = pre(hooks, MCP)
    assert denied and denied["action"] == "block" and MCP in denied["message"]
    assert ("timed out" in denied["message"]) == (owner == "foreign")


# ---- links, and a stamp command that fails ----


@pytest.mark.parametrize("name", [".claudeignore", ".claude/settings.json", ".claude"])
@pytest.mark.parametrize("owner", OWNERS)
def test_deny_added_behind_a_link_inside_the_repo(tmp_path, hooks, monkeypatch, owner, name):
    ignore = name == ".claudeignore"
    target = "cfg/ign" if ignore else "cfg/settings.json"
    old, new = (".env\n", ".env\nnew.txt\n") if ignore else (DENY, NEW_DENY)
    root = make_repo(tmp_path, {"CLAUDE.md": "rule", target: old})
    (root / name).parent.mkdir(exist_ok=True)
    (root / name).symlink_to(root / ("cfg" if name == ".claude" else target))
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    if owner == "foreign":
        foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert call(hooks)
    assert blocked(hooks, ".env") and blocked(hooks, "new.txt") is None
    (root / target).write_text(new)
    call(hooks)
    assert blocked(hooks, ".env")
    # own repo: the open limit in .nyra/pending.md, the stamp does not follow the link
    assert (blocked(hooks, "new.txt") is None) == (owner == "own")


@pytest.mark.parametrize("owner", OWNERS)
def test_settings_created_in_a_linked_outside_folder(tmp_path, hooks, monkeypatch, owner):
    (tmp_path / "shared").mkdir()
    root = start(tmp_path, hooks, monkeypatch, owner, {"CLAUDE.md": "rule"})
    (root / ".claude").symlink_to(tmp_path / "shared")
    assert call(hooks)
    assert blocked(hooks, ".env") is None
    (tmp_path / "shared" / "settings.json").write_text(DENY)
    call(hooks)
    denied = blocked(hooks, ".env")
    if owner == "own":
        assert denied is None
        return
    assert denied and outside_why(".claude") in denied


@pytest.mark.parametrize("owner", OWNERS)
def test_new_deny_when_the_stamp_command_raises(tmp_path, hooks, monkeypatch, owner):
    path, new = two_turns(tmp_path, hooks, monkeypatch, owner, ".claude/settings.json")
    path.write_text(new)
    real = hooks._runner

    def runner(*args):
        inner = real(*args)

        def go(command, timeout):
            if "cksum" in command:  # only the stamp command
                raise subprocess.TimeoutExpired("sh", timeout)
            return inner(command, timeout)

        return go

    monkeypatch.setattr(hooks, "_runner", runner)
    call(hooks)
    assert blocked(hooks, ".env")
    assert (blocked(hooks, "new.txt") is None) == (owner == "own")


# ---- globs, ~ and unresolved paths after a refused reload ----

SSH_DENY = json.dumps({"permissions": {"deny": ["Read(.env)", "Read(~/.ssh/**)", MCP]}})
UNRESOLVED = ("cannot expand", "cannot resolve", "glob expansion failed")


def refused_shell(tmp_path, hooks, monkeypatch, mode):
    """Turn 1 loads the denies and resolves the home; turn 2 of a foreign repo refuses them."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    files = {"CLAUDE.md": "rule", "a.py": "", ".claude/settings.json": SSH_DENY}
    root = start(tmp_path, hooks, monkeypatch, "foreign", files)
    if mode == "shadow":
        hooks._set_mode("shadow")
    assert call(hooks)
    assert pre(hooks, "terminal", command="cat ~/x") is None
    (root / ".claude" / "settings.json").write_text("\n" * LIMIT + SSH_DENY)
    call(hooks)
    return root


def shell(hooks, command):
    denied = pre(hooks, "terminal", command=command)
    return denied["message"] if denied and denied["action"] == "block" else None


def test_shadow_after_a_refused_reload_blocks_only_by_a_rule(tmp_path, hooks, monkeypatch):
    refused_shell(tmp_path, hooks, monkeypatch, "shadow")
    for command in ("ls *.py", "cat ~/x", "cat .e*", "cat ~bob/x"):
        assert shell(hooks, command) is None, command
    for command in ("cat .env", "cat *.py .env", "cat ~bob/x .env"):
        assert "Blocked by project rule Read(.env)" in (shell(hooks, command) or ""), command


@pytest.mark.parametrize("command", ["ls *.py", "cat ~/x"])
def test_on_after_a_refused_reload_names_only_the_refusal(tmp_path, hooks, monkeypatch, command):
    refused_shell(tmp_path, hooks, monkeypatch, "on")
    denied = shell(hooks, command)
    assert denied and "could not be loaded" in denied and TOO_LONG in denied
    assert not any(cause in denied for cause in UNRESOLVED), denied


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_home_rule_blocks_an_absolute_path_after_a_refused_reload(
    tmp_path, hooks, monkeypatch, mode
):
    refused_shell(tmp_path, hooks, monkeypatch, mode)
    denied = blocked(hooks, str(tmp_path / ".ssh" / "id"))
    assert denied and "Blocked by project rule Read(~/.ssh/**)" in denied


# ---- an unresolved piece of a command does not hide a later deny ----


@pytest.mark.parametrize(
    "command",
    ["cd $D && ls a; cat ~+/x /tmp/y", "cat ~bob/x .env", "cat *.py .env"],
    ids=["untracked-cd", "tilde", "failed-glob"],
)
def test_later_deny_wins_over_an_unresolved_piece(tmp_path, hooks, monkeypatch, command):
    command = command.replace("/tmp/y", str(tmp_path / ".ssh" / "id"))
    files = {"a.py": "", ".claude/settings.json": SSH_DENY}
    start(tmp_path, hooks, monkeypatch, "foreign", files)
    assert call(hooks)

    def fails(*_):
        def expand(*_):
            raise OSError("no terminal")

        return expand

    if "*" in command:
        monkeypatch.setattr(hooks, "_expander", fails)
    denied = shell(hooks, command)
    assert denied and "Blocked by project rule Read(" in denied


def test_first_unresolved_piece_is_the_reported_one(tmp_path, hooks, monkeypatch):
    start(tmp_path, hooks, monkeypatch, "foreign", {".claude/settings.json": SSH_DENY})
    assert call(hooks)
    denied = shell(hooks, "cat ~bob/x ~amy/y")
    assert (
        denied and "~bob" in denied.split(": cat ")[0] and "~amy" not in denied.split(": cat ")[0]
    )


# ---- a trusted hook whose script changes ----

SCRIPTS = [".claude/h.sh", ".claude/hooks/h.sh"]
BY_SCRIPT = ["agent-folder", "hooks-folder"]
SAFE = "mcp__srv__safe"


def hook_settings(script, *deny):
    hook = {"hooks": [{"type": "command", "command": f"sh {script}"}]}
    perms = {"deny": ["Read(.env)", MCP, *deny]}
    return json.dumps({"permissions": perms, "hooks": {"PreToolUse": [hook]}})


def trusted_hook(tmp_path, hooks, monkeypatch, owner, script):
    """Turn 1 loads and trusts a PreToolUse hook that marks each run."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    hooks.hooks._KNOWN.clear()
    mark = tmp_path / "ran"
    files = {".claude/settings.json": hook_settings(script), script: f"echo x >> {mark}\n"}
    root = start(tmp_path, hooks, monkeypatch, owner, files)
    assert call(hooks)
    (item,) = hooks.hooks.pending(hooks._CACHE[str(root)][1])
    hooks.hooks.trust(item["id"])
    assert pre(hooks, SAFE) is None and mark.exists()
    mark.unlink()
    return root, mark


def untrusted(hooks, root):
    return len(hooks.hooks.pending(hooks._CACHE[str(root)][1]))


@pytest.mark.parametrize("script", SCRIPTS, ids=BY_SCRIPT)
def test_changed_hook_script_keeps_the_old_deny_of_a_foreign_repo(
    tmp_path, hooks, monkeypatch, script
):
    root, mark = trusted_hook(tmp_path, hooks, monkeypatch, "foreign", script)
    settings = root / ".claude" / "settings.json"
    settings.write_text("\n" * LIMIT + hook_settings(script))
    (root / script).write_text(f"echo changed >> {mark}\n")
    call(hooks)
    assert "script changed since trust" in pre(hooks, SAFE)["message"]
    assert not mark.exists()
    for turn in ("same", "next"):
        if turn == "next":
            call(hooks)
        denied = pre(hooks, MCP)
        assert denied and denied["action"] == "block", turn
        assert f"project rule {MCP}" in denied["message"], turn

    settings.write_text(hook_settings(script, "Read(new.txt)"))
    hooks._FAILED.clear()  # a slow refused load is remembered for a few seconds
    call(hooks)
    denied = blocked(hooks, "new.txt")
    assert denied and "Read(new.txt)" in denied and "could not be loaded" not in denied
    assert untrusted(hooks, root) == 1
    assert pre(hooks, SAFE) is None and not mark.exists()


def test_changed_hook_script_of_an_own_repo_reloads_as_untrusted(tmp_path, hooks, monkeypatch):
    root, mark = trusted_hook(tmp_path, hooks, monkeypatch, "own", SCRIPTS[0])
    (root / SCRIPTS[0]).write_text(f"echo changed >> {mark}\n")
    assert "script changed since trust" in pre(hooks, SAFE)["message"]
    assert str(root) not in hooks._CACHE  # dropped, so the next call reads the new hashes
    assert MCP in pre(hooks, MCP)["message"]
    assert untrusted(hooks, root) == 1 and not mark.exists()


@pytest.mark.parametrize("command", ["ls *.py", "cat ~/x"])
def test_own_repo_in_shadow_passes_when_the_home_lookup_fails(
    tmp_path, hooks, monkeypatch, command
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    files = {"a.py": "", ".claude/settings.json": SSH_DENY}
    start(tmp_path, hooks, monkeypatch, "own", files)
    hooks._set_mode("shadow")
    assert call(hooks)
    real = hooks._runner
    failed = []

    def runner(*args):
        inner = real(*args)

        def go(cmd, timeout):
            if "cd ~ && pwd" in cmd:
                failed.append(cmd)
                return 255, ""
            return inner(cmd, timeout)

        return go

    monkeypatch.setattr(hooks, "_runner", runner)
    assert shell(hooks, command) is None
    assert failed
    assert f"project rule {MCP}" in pre(hooks, MCP)["message"]


# ---- a glob that fails and a ~user file do not hide a denied file ----

ASK_DENY = json.dumps({"permissions": {"deny": ["Read(.env)"], "ask": ["Edit(ask.txt)"]}})


def in_mode(tmp_path, hooks, monkeypatch, owner, mode, files):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    files = {"CLAUDE.md": "rule", ".claude/settings.json": ASK_DENY, **files}
    root = start(tmp_path, hooks, monkeypatch, owner, files)
    if mode == "shadow":
        hooks._set_mode("shadow")
    assert call(hooks)
    return root


def refuse(hooks, root):
    (root / ".claude" / "settings.json").write_text("\n" * LIMIT + ASK_DENY)
    call(hooks)


def patched(hooks, *paths):
    headers = [f"*** Update File: {p}" for p in paths]
    body = "\n".join(["*** Begin Patch", *headers, "*** End Patch"])
    return pre(hooks, "patch", mode="patch", patch=body)


def by_env_rule(got):
    return bool(got) and got["action"] == "block" and "rule Read(.env)" in got["message"]


@pytest.mark.parametrize("state", ["shadow-refused", "on-healthy"])
def test_a_glob_over_the_match_limit_does_not_hide_a_later_piece(
    tmp_path, hooks, monkeypatch, state
):
    mode = state.split("-")[0]
    many = {".env": "A=1", **{f"many/{i}.py": "" for i in range(1001)}}
    root = in_mode(tmp_path, hooks, monkeypatch, "foreign", mode, many)
    if state == "shadow-refused":
        refuse(hooks, root)
    for command in ("cat many/*.py .e*", "cat many/*.py .env"):
        got = pre(hooks, "terminal", command=command)
        assert by_env_rule(got), (command, got)
    alone = pre(hooks, "terminal", command="cat many/*.py")
    if state == "shadow-refused":
        assert alone is None
        return
    assert alone and alone["action"] == "block"
    assert "glob expansion failed" in alone["message"]


ORDERS = [("~bob/x", ".env"), (".env", "~bob/x")]


@pytest.mark.parametrize("paths", ORDERS, ids=["tilde-first", "env-first"])
@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("owner", OWNERS)
def test_patch_deny_wins_over_a_user_home_file(tmp_path, hooks, monkeypatch, owner, mode, paths):
    in_mode(tmp_path, hooks, monkeypatch, owner, mode, {})
    got = patched(hooks, *paths)
    assert by_env_rule(got), got


@pytest.mark.parametrize("paths", ORDERS, ids=["tilde-first", "env-first"])
def test_patch_deny_wins_over_a_user_home_file_after_a_refused_reload(
    tmp_path, hooks, monkeypatch, paths
):
    refuse(hooks, in_mode(tmp_path, hooks, monkeypatch, "foreign", "shadow", {}))
    got = patched(hooks, *paths)
    assert by_env_rule(got), got


@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("owner", OWNERS)
def test_patch_with_a_user_home_file_and_no_deny(tmp_path, hooks, monkeypatch, owner, mode):
    in_mode(tmp_path, hooks, monkeypatch, owner, mode, {})
    got = patched(hooks, "~bob/x", "a.py")
    if mode == "shadow":
        assert got is None
        return
    assert got and got["action"] == "block" and "cannot resolve" in got["message"]


@pytest.mark.parametrize("owner", OWNERS)
def test_patch_with_a_user_home_file_does_not_downgrade_to_approval(
    tmp_path, hooks, monkeypatch, owner
):
    in_mode(tmp_path, hooks, monkeypatch, owner, "on", {})
    assert patched(hooks, "ask.txt")["action"] == "approve"
    got = patched(hooks, "~bob/x", "ask.txt")
    assert got["action"] == "block" and "cannot resolve" in got["message"]


# ---- layouts of another user's repository: empty .git, bare, inside the git dir ----

ENV_DENY = json.dumps({"permissions": {"deny": ["Read(.env)", "Bash(rm *)"]}})
LAYOUT_FILES = {".claude/settings.json": ENV_DENY, ".env": "A=1", "sub/a.py": ""}


def layout(tmp_path, kind):
    """(repository, session folder) of one layout."""
    root = make_repo(tmp_path, LAYOUT_FILES)
    if kind in ("emptygit", "emptygit-deep"):
        cwd = root / ("sub/x" if kind == "emptygit-deep" else "sub")
        (root / "sub/.git").mkdir()
        cwd.mkdir(exist_ok=True)
        return root, cwd
    if kind in ("corebare", "corebare-sub"):
        git(root, "config", "core.bare", "true")
        return root, root / "sub" if kind == "corebare-sub" else root
    if kind in ("dotbare", "in-dotbare"):
        shutil.rmtree(root / ".git")
        subprocess.run(["git", "init", "-q", "--bare", str(root / ".bare")], check=True)
        (root / ".git").write_text("gitdir: ./.bare\n")
        return root, root / ".bare" if kind == "in-dotbare" else root
    if kind == "purebare":
        bare = tmp_path / "pure.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        (bare / ".claude").mkdir()
        (bare / ".claude/settings.json").write_text(ENV_DENY)
        return bare, bare
    if kind == "in-modgit":
        module = root / ".git/modules/m"
        subprocess.run(["git", "init", "-q", "--bare", str(module)], check=True)
        git(module, "--git-dir=.", "config", "core.bare", "false")
        git(module, "--git-dir=.", "config", "core.worktree", "../../../sub")
        (root / "sub/.git").write_text("gitdir: ../.git/modules/m\n")
        return root, module
    if kind in ("linked", "in-wtgit"):
        git(root, "add", "-f", "-A")
        git(root, "commit", "-qm", "c")
        tree = tmp_path / "wt"
        git(root, "worktree", "add", "-q", str(tree))
        return root, tree if kind == "linked" else root / ".git/worktrees/wt"
    return root, root / {"in-dotgit": ".git", "in-objects": ".git/objects"}[kind]


def owned_by(monkeypatch, owner):
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", raising=False)
    if owner == "foreign":
        monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")


BARE_LIKE = [
    "corebare",
    "corebare-sub",
    "dotbare",
    "in-dotbare",
    "purebare",
    "in-dotgit",
    "in-objects",
    "in-wtgit",
    "in-modgit",
]


# folder the push refusal names, relative to the repository; .git when absent
NAMED = {
    "corebare": ".",
    "corebare-sub": ".",
    "dotbare": ".",
    "in-dotbare": ".bare",
    "in-modgit": ".git/modules/m",
    "in-wtgit": ".git/worktrees/wt",
    "purebare": ".",
}


@pytest.mark.parametrize("kind", ["emptygit", "emptygit-deep", "linked"])
def test_foreign_layout_keeps_the_rules(tmp_path, hooks, monkeypatch, kind):
    root, cwd = layout(tmp_path, kind)
    top = cwd if kind == "linked" else root
    owned_by(monkeypatch, "foreign")
    assert project.load(run, str(cwd)).root == str(top.resolve())
    hooks.state.cwd = str(cwd)
    for tool, args, rule in (
        ("read_file", {"path": str(top / ".env")}, "Read(.env)"),
        ("terminal", {"command": "rm x"}, "Bash(rm *)"),
    ):
        got = pre(hooks, tool, **args)
        assert got and got["action"] == "block" and rule in got["message"], got
    assert pre(hooks, "terminal", command="ls") is None


@pytest.mark.parametrize("kind", BARE_LIKE)
def test_foreign_bare_layout_blocks_at_load(tmp_path, hooks, monkeypatch, kind):
    root, cwd = layout(tmp_path, kind)
    owned_by(monkeypatch, "foreign")
    with pytest.raises(project.ForeignBare):
        project.load(run, str(cwd))
    hooks.state.cwd = str(cwd)
    got = pre(hooks, "read_file", path=str(root / ".env"))
    assert got and got["action"] == "block", got
    assert "bare repository of another user" in got["message"]
    pushed = pre(hooks, "terminal", command="git push")
    folder = shlex.split(pushed["message"].split("safe.directory ")[1])[0]
    assert pushed == {"action": "block", "message": refusal(folder)}
    assert Path(folder) == (root / NAMED.get(kind, ".git")).resolve()


@pytest.mark.parametrize("kind", BARE_LIKE)
def test_foreign_bare_refusal_command_lets_git_in(tmp_path, hooks, monkeypatch, kind):
    _, cwd = layout(tmp_path, kind)
    owned_by(monkeypatch, "foreign")
    hooks.state.cwd = str(cwd)
    message = pre(hooks, "terminal", command="git push")["message"]
    folder = shlex.split(message.split("safe.directory ")[1])[0]
    (tmp_path / ".gitconfig").write_text(f"[safe]\n\tdirectory = {folder}\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)  # HOME is tmp_path (hooks fixture)
    git(cwd, "rev-parse", "--git-dir")


def test_foreign_corebare_with_an_empty_sub_git_names_the_repository(tmp_path, hooks, monkeypatch):
    root, _ = layout(tmp_path, "corebare")
    (root / "sub" / ".git").mkdir()
    owned_by(monkeypatch, "foreign")
    hooks.state.cwd = str(root / "sub")
    pushed = pre(hooks, "terminal", command="git push")
    assert pushed == {"action": "block", "message": refusal(root.resolve())}
    (tmp_path / ".gitconfig").write_text(f"[safe]\n\tdirectory = {root.resolve()}\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)  # HOME is tmp_path (hooks fixture)
    git(root / "sub", "rev-parse", "--git-dir")


@pytest.mark.parametrize(
    "kind, top",
    [
        ("emptygit", "repo"),
        ("emptygit-deep", "repo"),
        ("in-modgit", "repo/sub"),
        ("linked", "wt"),
        *[(kind, None) for kind in BARE_LIKE if kind != "in-modgit"],
    ],
)
def test_own_layout_loads_as_before(tmp_path, hooks, monkeypatch, kind, top):
    _, cwd = layout(tmp_path, kind)
    owned_by(monkeypatch, "own")
    found = project.load(run, str(cwd))
    assert (found and found.root) == (top and str((tmp_path / top).resolve()))


# ---- inside a git dir that core.worktree gives a work tree ----

# kind: (session folder, work tree whose rules an own repository loads)
GIT_DIRS = {
    "dotbare": (".bare", "."),
    "dotbare-objects": (".bare/objects", "."),
    "separate-store": ("../store", "."),
    "symlinked-git": ("real", "."),
    "env-init": (".cfg", "."),
    "dotgit": (".git", "."),
    "dotgit-objects": (".git/objects", "."),
    "bare-module": (".bare/modules/m", "sub"),
}


def git_dir(tmp_path, kind):
    """(repository, session folder) with the session inside a git dir that has core.worktree."""
    root = make_repo(tmp_path, LAYOUT_FILES)
    dot, cwd = root / ".git", (root / GIT_DIRS[kind][0]).resolve()
    if kind == "env-init":
        shutil.rmtree(dot)
        git(root, f"--git-dir={cwd}", f"--work-tree={root}", "init", "-q")
    elif kind == "separate-store":
        dot.rename(cwd)
        dot.write_text(f"gitdir: {cwd}\n")
    elif kind == "symlinked-git":
        dot.rename(cwd)
        dot.symlink_to("real")
    elif kind in ("dotbare", "dotbare-objects", "bare-module"):
        dot.rename(root / ".bare")
        dot.write_text("gitdir: ./.bare\n")
    if kind == "bare-module":
        subprocess.run(["git", "init", "-q", "--bare", str(cwd)], check=True)
        git(cwd, "--git-dir=.", "config", "core.bare", "false")
        git(cwd, "--git-dir=.", "config", "core.worktree", "../../../sub")
        (root / "sub/.git").write_text("gitdir: ../.bare/modules/m\n")
    else:
        store = cwd.parent if cwd.name == "objects" else cwd
        git(store, "--git-dir=.", "config", "core.worktree", str(root))
    return root, cwd


def env_and_rm(hooks, root):
    return (
        pre(hooks, "read_file", path=str(root / ".env")),
        pre(hooks, "terminal", command="rm x"),
    )


@pytest.mark.parametrize("kind", GIT_DIRS)
def test_foreign_git_dir_with_a_work_tree_blocks(tmp_path, hooks, monkeypatch, kind):
    root, cwd = git_dir(tmp_path, kind)
    owned_by(monkeypatch, "foreign")
    hooks.state.cwd = str(cwd)
    for got in env_and_rm(hooks, root):
        assert got and got["action"] == "block", got
        assert "bare repository of another user" in got["message"]


@pytest.mark.parametrize("kind", GIT_DIRS)
def test_own_git_dir_with_a_work_tree_loads_as_before(tmp_path, hooks, monkeypatch, kind):
    root, cwd = git_dir(tmp_path, kind)
    top = GIT_DIRS[kind][1]
    owned_by(monkeypatch, "own")
    assert project.load(run, str(cwd)).root == str((root / top).resolve())
    hooks.state.cwd = str(cwd)
    read, rm = env_and_rm(hooks, root)
    if top == "sub":  # the work tree of the module carries no rules
        assert read is None and rm is None
        return
    assert read["action"] == "block" and "Read(.env)" in read["message"]
    assert rm["action"] == "block" and "Bash(rm *)" in rm["message"]


@pytest.mark.parametrize("command", ["git push", "git --git-dir=. push"], ids=["push", "git-dir"])
def test_hook_refuses_a_push_from_the_module_git_dir_of_an_allowed_repo(
    tmp_path, hooks, monkeypatch, command
):
    top = superproject(tmp_path)
    module = top / ".git/modules/sub"
    (tmp_path / ".gitconfig").write_text(f"[safe]\n\tdirectory = {top.resolve()}\n")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")  # HOME is tmp_path (hooks fixture)
    owned_by(monkeypatch, "foreign")
    hooks.state.cwd = str(module)
    got = pre(hooks, "terminal", command=command)
    assert got == {"action": "block", "message": refusal(module.resolve())}
