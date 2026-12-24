"""regula: loading from a repository owned by another user (GIT_TEST_ASSUME_DIFFERENT_OWNER).

Every "nothing ran" assertion has a positive control: the same repository with the neutralization
taken out of the program regula sends to the shell must create the marker.
"""

import base64
import json
import re
import shutil
import subprocess

import pytest

import gate
import project
from test_gate import CFG, pre
from test_hooks import call, hooks, make_repo  # noqa: F401  (fixture)
from test_project import run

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


def foreign(monkeypatch, root):
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    plain = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, text=True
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


def test_rules_reach_the_context_and_the_stamp_caches_them(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, RULES)
    foreign(monkeypatch, root)
    hooks.state.cwd = str(root)
    assert "project rule text" in call(hooks)["context"]
    stamp, found = hooks._CACHE[str(root)]
    assert stamp  # an empty stamp means the stamp command failed and every call reloads
    call(hooks)
    assert hooks._CACHE[str(root)][1] is found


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


# ---- a real read failure stays closed ----


def test_broken_config_still_blocks_every_call(tmp_path, hooks, monkeypatch):
    root = make_repo(tmp_path, RULES)
    (root / ".git" / "config").write_text("[core\n")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    hooks.state.cwd = str(root)
    for command in ("ls", f"cd {tmp_path}"):
        out = pre(hooks, "terminal", command=command)
        assert out["action"] == "block" and "bad config" in out["message"]
