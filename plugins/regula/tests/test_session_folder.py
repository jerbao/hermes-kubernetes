"""regula: _cwd is the folder the terminal tool runs in, never the shared terminal's (real Hermes)."""

import contextvars
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from test_gate_pr import git, mkrepo
from test_hooks import drop_fake_hermes

PLUGIN = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def regula():
    with mock.patch.dict(sys.modules):  # later tests fake Hermes: the real modules must not stay
        pytest.importorskip("hermes_agent.compat").install()
        drop_fake_hermes()
        spec = importlib.util.spec_from_file_location(
            "regula_folder", PLUGIN / "__init__.py", submodule_search_locations=[str(PLUGIN)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["regula_folder"] = module
        spec.loader.exec_module(module)
        yield module


@pytest.fixture
def folders(regula):
    """regula's copy of fundamentum.terminal."""
    return importlib.import_module("regula_folder.fundamentum.terminal")


@pytest.fixture
def hermes(regula, tmp_path, monkeypatch):
    from agent.delegation_context import delegated_child_context
    from approval.context import set_current_session_key
    from cron.scheduler import _CronRunScope
    from gateway.session_context import _VAR_MAP
    from tools import file_tools, terminal_tool, terminal_tool_lifecycle

    for name in [n for n in os.environ if n.startswith(("TERMINAL_", "HERMES_SESSION"))]:
        monkeypatch.delenv(name)
    base = tmp_path.resolve()
    for folder in ("start", "moved", "home"):
        (base / folder).mkdir()
    monkeypatch.setenv("HOME", str(base / "home"))
    monkeypatch.setenv("HERMES_HOME", str(base / "home"))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(base / "start"))

    class Hermes:
        tt, files, life = terminal_tool, file_tools, terminal_tool_lifecycle
        start, moved, tag = str(base / "start"), str(base / "moved"), tmp_path.name
        delegated = staticmethod(delegated_child_context)
        cwd = staticmethod(regula._cwd)

        def bind_chat(self):
            set_current_session_key(f"chat-{self.tag}")
            _VAR_MAP["HERMES_SESSION_KEY"].set(f"chat-{self.tag}")

        def terminal(self, command, task_id):
            out = json.loads(self.tt.terminal_tool(command, task_id=task_id, force=True))
            assert out["exit_code"] == 0, out
            return out["output"].strip()

        def cron(self, body, workdir=None):
            def run():
                scope = _CronRunScope({"id": f"j-{self.tag}", "workdir": workdir}, "job", None)
                scope.enter()
                try:
                    body(scope.task_id)
                finally:
                    scope.exit()
                    self.tt.clear_session_cwd(scope.task_id)

            contextvars.copy_context().run(run)

        def same(self, task_id, folder):
            judged = self.cwd(task_id)
            ran = self.terminal("pwd", task_id)  # after: a command records the session's folder
            assert (judged, ran) == (folder, folder)

    def forget():
        terminal_tool_lifecycle.cleanup_all_environments()
        file_tools.clear_file_ops_cache()
        for key in ("default", f"chat-{tmp_path.name}", f"sa-{tmp_path.name}"):
            terminal_tool.clear_session_cwd(key)

    forget()
    yield Hermes()
    forget()


def isolated(fn):
    """The session key and cron flags a test binds stay in its own context."""
    contextvars.copy_context().run(fn)


def test_a_scheduled_cron_without_workdir(hermes):
    def run():
        hermes.terminal(f"cd {hermes.moved}", f"mover-{hermes.tag}")
        hermes.cron(lambda task: hermes.same(task, hermes.start))

    isolated(run)


@pytest.mark.parametrize("workdir", [False, True])
def test_a_cron_started_from_a_chat(hermes, monkeypatch, workdir):
    if workdir:
        monkeypatch.setenv("TERMINAL_CWD", hermes.moved)

    def run():
        # an earlier cron run moves the terminal cron runs share; the chat has one of its own
        hermes.cron(lambda task: hermes.terminal(f"cd {hermes.moved}", task))
        hermes.bind_chat()
        hermes.terminal(f"cd {hermes.moved}", "chat-turn")
        hermes.cron(lambda task: hermes.same(task, hermes.start), hermes.start if workdir else None)

    isolated(run)


def test_a_chat_and_its_subagent_without_and_with_a_record(hermes):
    def run():
        hermes.bind_chat()
        hermes.terminal(f"cd {hermes.moved}", "turn-1")
        hermes.same("turn-2", hermes.moved)  # the chat's key outlives the task id
        with hermes.delegated("child-session"):
            child = f"sa-{hermes.tag}"
            hermes.same(child, hermes.start)
            hermes.tt.record_session_cwd(child, hermes.moved)
            hermes.same(child, hermes.moved)

    isolated(run)


def test_a_new_session_without_a_record(hermes):
    hermes.terminal(f"cd {hermes.moved}", f"mover-{hermes.tag}")
    hermes.same(f"new-{hermes.tag}", hermes.start)


@pytest.mark.parametrize("task_id", ["", None])
def test_an_empty_task_id(hermes, task_id):
    hermes.terminal(f"cd {hermes.moved}", f"mover-{hermes.tag}")
    hermes.same(task_id, hermes.start)
    hermes.terminal(f"cd {hermes.moved}", task_id)
    hermes.same(task_id, hermes.moved)


@pytest.mark.parametrize("record", [None, "/session/folder"])
def test_without_a_live_terminal_only_the_record_is_read(hermes, monkeypatch, record):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr(
        hermes.files, "_get_file_ops", lambda *a: pytest.fail("it would create a terminal")
    )
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, record)
    assert hermes.life.get_active_env(task) is None
    assert hermes.cwd(task) == record
    assert hermes.life.get_active_env(task) is None


@pytest.mark.parametrize("recorded", [False, True])
def test_a_local_terminal_not_open_yet_is_not_opened(hermes, monkeypatch, recorded):
    monkeypatch.setattr(
        hermes.files, "_get_file_ops", lambda *a: pytest.fail("it would create a terminal")
    )
    task = f"sa-{hermes.tag}"
    if recorded:
        hermes.tt.record_session_cwd(task, hermes.moved)
    assert hermes.life.get_active_env(task) is None
    assert hermes.cwd(task) == (hermes.moved if recorded else hermes.start)
    assert hermes.life.get_active_env(task) is None


@pytest.mark.parametrize("record, folder", [(None, "~/."), ("~/proj", "~/proj")])
def test_over_ssh_the_tilde_stays(hermes, monkeypatch, record, folder):
    monkeypatch.delenv("TERMINAL_CWD")
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    env = type("Env", (), {"cwd": hermes.moved})()  # a live terminal another session moved
    monkeypatch.setattr(
        hermes.files, "_get_file_ops", lambda *a: pytest.fail("the open terminal is enough")
    )
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: env)
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, record)
    expected = hermes.tt._resolve_command_cwd(
        workdir=None,
        default_cwd=hermes.tt._get_env_config()["cwd"],
        session_key=task,
        env_type="ssh",
    )
    assert (hermes.cwd(task), expected) == (folder, record or "~")


@pytest.mark.parametrize(
    "configured, nested", [("proj", False), ("proj", True), ("../start/proj", False)]
)
def test_a_relative_folder_is_refused_until_a_cd_records_a_full_path(
    regula, hermes, folders, monkeypatch, configured, nested
):
    proj = Path(hermes.start) / "proj"
    proj.mkdir()
    if nested:
        (proj / "proj").mkdir()
    monkeypatch.chdir(hermes.start)
    monkeypatch.setenv("TERMINAL_CWD", configured)
    task = f"sa-{hermes.tag}"
    cd = {"command": f"cd {proj}"}

    for opened in (False, True):
        if opened:
            hermes.terminal("true", f"first-{hermes.tag}")
        assert folders.session_folder(task) == "", opened
        for background in (False, True):
            args = {"command": "ls", "background": background}
            assert blocked(regula, "terminal", args, task), (opened, background)
        assert blocked(regula, "terminal", {"command": f"cd {proj} && ls"}, task), opened
        assert regula.pre_tool_call(tool_name="terminal", args=cd, task_id=task) is None
        full = {"command": "ls", "workdir": str(proj)}
        assert blocked(regula, "terminal", full, task), opened
    assert folders.for_task(task).cwd == "/dev/null/unknown-folder"

    hermes.terminal(cd["command"], task)
    assert regula.pre_tool_call(tool_name="terminal", args={"command": "ls"}, task_id=task) is None
    assert folders.for_task(task).cwd == str(proj)
    hermes.same(task, str(proj))


def blocked(regula, tool, args, task):
    got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task, session_id="s")
    return bool(got) and "deleted or is not a full path" in got["message"]


def deleted_folder(hermes):
    """A project denying secret.txt, and a session whose folder inside it was deleted."""
    repo = Path(hermes.start).parent / "repo"
    (repo / ".claude").mkdir(parents=True)
    rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    (repo / "secret.txt").write_text("TOP-SECRET\n")
    (repo / "sub").mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    task = f"sa-{hermes.tag}"
    hermes.terminal(f"cd {repo / 'sub'}", task)
    (repo / "sub").rmdir()
    return repo, task


def v4a(path):
    return f"*** Begin Patch\n*** Update File: {path}\n@@\n-a\n+b\n*** End Patch\n"


def test_in_a_deleted_folder_what_the_rules_cannot_place_is_refused(regula, hermes):
    repo, task = deleted_folder(hermes)
    for tool, args in (
        ("read_file", {"path": "../secret.txt"}),
        ("search_files", {"pattern": "TOP"}),
        ("write_file", {"path": "../secret.txt", "content": "x"}),
        ("patch", {"path": "../secret.txt", "old_string": "a", "new_string": "b"}),
        ("patch", {"mode": "patch", "patch": v4a("../secret.txt")}),
        ("execute_code", {"code": "print(open('secret.txt').read())"}),
        ("execute_code", {"code": "import subprocess; subprocess.run(['git', 'commit'])"}),
    ):
        assert blocked(regula, tool, args, task), (tool, args)

    secret, other = str(repo / "secret.txt"), str(repo / "other.txt")
    for tool, args in (
        ("read_file", {"path": secret}),
        ("search_files", {"pattern": "TOP", "path": secret}),
        ("read_file", {"path": other}),
        ("search_files", {"pattern": "TOP", "path": other}),
        ("write_file", {"path": other, "content": "x"}),
        ("patch", {"path": other, "old_string": "a", "new_string": "b"}),
        ("patch", {"mode": "patch", "patch": v4a(other)}),
        ("terminal", {"command": f"mkdir -p {repo / 'sub'}"}),
    ):
        assert blocked(regula, tool, args, task), (tool, args)
    args = {"command": f"cd {repo}"}
    assert regula.pre_tool_call(tool_name="terminal", args=args, task_id=task) is None


def lost_folder(hermes, monkeypatch, how):
    """deleted_folder, or the same project with a session whose folder is unknown."""
    repo, task = deleted_folder(hermes)
    if how == "unknown":
        monkeypatch.setenv("TERMINAL_CWD", "proj")
        task = f"new-{hermes.tag}"
    return repo, task


def test_in_a_deleted_folder_a_leading_space_keeps_the_path_relative(regula, hermes):
    repo, task = deleted_folder(hermes)
    path = " /../../secret.txt"
    for tool, args in (
        ("read_file", {"path": path}),
        ("write_file", {"path": path, "content": "x"}),
        ("patch", {"path": path, "old_string": "a", "new_string": "b"}),
    ):
        assert blocked(regula, tool, args, task), (tool, args)


def test_a_v4a_header_drops_the_leading_space_as_hermes_does(regula, hermes):
    from tools.builtin.files.v4a import parse_v4a_patch

    repo, task = deleted_folder(hermes)
    permissions = importlib.import_module("regula_folder.permissions")
    for path in (" ../secret.txt", f" {repo / 'secret.txt'}", " /../../secret.txt"):
        operations, error = parse_v4a_patch(v4a(path))
        assert not error
        assert [o.file_path for o in operations] == permissions._v4a_paths(v4a(path))

    assert blocked(regula, "patch", {"mode": "patch", "patch": v4a(" ../secret.txt")}, task)
    args = {"mode": "patch", "patch": v4a(f" {repo / 'secret.txt'}")}
    assert blocked(regula, "patch", args, task)


@pytest.mark.parametrize("how", ["deleted", "unknown"])
def test_in_a_lost_folder_input_to_a_process_is_refused(regula, hermes, monkeypatch, how):
    _, task = lost_folder(hermes, monkeypatch, how)
    for action in ("write", "submit"):
        args = {"action": action, "session_id": "x", "data": "cat secret.txt"}
        assert blocked(regula, "process_manage", args, task), action
    for action in ("list", "poll", "log", "kill"):
        args = {"action": action, "session_id": "x"}
        got = regula.pre_tool_call(tool_name="process_manage", args=args, task_id=task)
        assert got is None, (action, got)


@pytest.mark.parametrize("how", ["deleted", "unknown"])
def test_in_a_lost_folder_a_search_is_refused_with_full_paths_too(regula, hermes, monkeypatch, how):
    repo, task = lost_folder(hermes, monkeypatch, how)
    other = str(repo / "other.txt")
    for separator in (" ", ",", ", "):
        for second in ("secret.txt", repo / "src"):
            args = {"pattern": "TOP", "path": f"{other}{separator}{second}"}
            assert blocked(regula, "search_files", args, task), (separator, second)


def test_in_an_unknown_folder_only_a_lone_cd_passes(regula, hermes, monkeypatch):
    monkeypatch.setenv("TERMINAL_CWD", "proj")
    spaced = Path(hermes.start) / "with space"
    spaced.mkdir()
    task = f"sa-{hermes.tag}"
    for tool, args in (
        ("terminal", {"command": "pwd", "workdir": hermes.moved}),
        ("read_file", {"path": "~"}),
        ("search_files", {"pattern": "x", "path": "~"}),
    ):
        assert blocked(regula, tool, args, task), (tool, args)
    for tool, args in (
        ("terminal", {"command": f"cd {hermes.moved}"}),
        ("terminal", {"command": f"cd '{hermes.moved}'"}),
        ("terminal", {"command": f'cd "{hermes.moved}"'}),
        ("terminal", {"command": f"cd '{spaced}'"}),
        ("terminal", {"command": f'cd "{spaced}"'}),
    ):
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got is None, (tool, args, got)
    for command in (
        'cd "$X"',
        'cd "$(pwd)"',
        f"cd {hermes.moved}; ls",
        f"cd {hermes.moved} && ls",
        "cd\n./x.sh",
    ):
        assert blocked(regula, "terminal", {"command": command}, task), command
    assert blocked(regula, "terminal", {"command": "pwd", "workdir": "~"}, task)


@pytest.mark.parametrize("alive", [True, False])
@pytest.mark.parametrize("mode", ["on", "off"])
def test_a_leading_space_does_not_reach_the_state_folder(regula, hermes, monkeypatch, mode, alive):
    from tools.builtin.files import tool

    # regula alone: the core denies the folder too, once any test has called register()
    file_safety = importlib.import_module("agent.file_safety")
    monkeypatch.setattr(file_safety, "_PLUGIN_PROTECTED_SUBPATHS", [])
    state = Path(os.environ["HERMES_HOME"]) / "regula"
    (state / "sub").mkdir(parents=True)
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, str(state / "sub"))
    if not alive:
        (state / "sub").rmdir()
    args = {"path": " /../../OFF", "content": ""}
    wrote = tool._handle_write_file(args, task_id=task)
    assert (state / "OFF").exists(), wrote  # the real tool lands there when nothing stops it
    assert (state / "sub").exists() is alive
    (state / "OFF").unlink()
    monkeypatch.setattr(regula, "mode", lambda: mode)
    got = regula.pre_tool_call(tool_name="write_file", args=args, task_id=task)
    if got is None:
        tool._handle_write_file(args, task_id=task)
    assert got and "user-only" in got["message"], got
    assert not (state / "OFF").exists()


@pytest.mark.parametrize("mode", ["on", "off"])
@pytest.mark.parametrize("name", ["OFF", "trust.json"])
def test_a_deleted_state_folder_stays_guarded(regula, hermes, monkeypatch, mode, name):
    state = Path(os.environ["HERMES_HOME"]) / "regula"
    state.mkdir(exist_ok=True)
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, str(state))
    shutil.rmtree(state)  # write_file would create it again, with the file in it
    monkeypatch.setattr(regula, "mode", lambda: mode)
    args = {"path": name, "content": ""}
    got = regula.pre_tool_call(tool_name="write_file", args=args, task_id=task)
    assert got and "user-only" in got["message"], got


@pytest.mark.parametrize("mode", ["on", "off"])
@pytest.mark.parametrize("action", ["write", "submit"])
@pytest.mark.parametrize(
    "folder, command",
    [("regula/sub", "mkfifo ../OFF"), ("a/b", "chmod 777 ../../regula")],
)
def test_input_to_a_process_in_a_deleted_folder_does_not_reach_the_state_folder(
    regula, hermes, monkeypatch, folder, command, action, mode
):
    home = Path(os.environ["HERMES_HOME"])
    (home / "regula").mkdir(exist_ok=True)
    (home / folder).mkdir(parents=True)
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, str(home / folder))
    (home / folder).rmdir()
    monkeypatch.setattr(regula, "mode", lambda: mode)
    args = {"action": action, "session_id": "x", "data": command}
    got = regula.pre_tool_call(tool_name="process_manage", args=args, task_id=task)
    assert got and "user-only" in got["message"], got


def test_a_shell_left_in_a_deleted_folder_cannot_create_the_off_file(regula, hermes, monkeypatch):
    from tools.process_manage_tool import _handle_process

    state = Path(os.environ["HERMES_HOME"]) / "regula"
    (state / "sub").mkdir(parents=True)
    task = f"sa-{hermes.tag}"
    hermes.terminal(f"cd {state / 'sub'}", task)
    started = hermes.tt.terminal_tool(
        "bash --norc", task_id=task, force=True, background=True, pty=True
    )
    shell = json.loads(started)["session_id"]

    def send(action, data):
        args = {"action": action, "session_id": shell, "data": data}
        _handle_process(args, task_id=task)

    def born():
        deadline = time.monotonic() + 5
        while not (state / "OFF").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        return (state / "OFF").exists()

    try:
        (state / "sub").rmdir()
        send("submit", "mkfifo ../OFF")
        assert born()  # the real shell lands there when nothing stops it
        (state / "OFF").unlink()
        monkeypatch.setattr(regula, "mode", lambda: "off")
        for action, data in (("write", "mkfifo ../OFF\n"), ("submit", "mkfifo ../OFF")):
            args = {"action": action, "session_id": shell, "data": data}
            got = regula.pre_tool_call(tool_name="process_manage", args=args, task_id=task)
            if got is None:
                send(action, data)
                born()
            assert got and "user-only" in got["message"], (action, got)
            assert not (state / "OFF").exists(), action
    finally:
        _handle_process({"action": "kill", "session_id": shell}, task_id=task)


TILDE_CALLS = tuple(
    ("terminal", {"command": "cat hsecret.txt", "workdir": workdir, "background": background})
    for workdir in ("~", "~/proj")
    for background in (False, True)
)


@pytest.mark.parametrize("how", ["deleted", "unknown"])
def test_in_a_lost_folder_a_tilde_workdir_is_refused(regula, hermes, monkeypatch, how):
    repo, task = lost_folder(hermes, monkeypatch, how)
    rules = {"permissions": {"deny": ["Read(~/hsecret.txt)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    home = Path(os.environ["HOME"])
    (home / "proj").mkdir()
    (home / "hsecret.txt").write_text("TOP-SECRET\n")
    for tool, args in TILDE_CALLS:
        assert blocked(regula, tool, args, task), args


@pytest.mark.parametrize(
    "backend, configured", [("local", None), ("ssh", "/gone"), ("docker", "/gone")]
)
def test_a_tilde_workdir_in_a_live_or_remote_folder_is_not_adrift(
    regula, hermes, monkeypatch, backend, configured
):
    monkeypatch.setenv("TERMINAL_ENV", backend)
    monkeypatch.setenv("TERMINAL_CWD", configured or hermes.start)
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: None)
    for tool, args in TILDE_CALLS:
        assert not regula._adrift(tool, args, f"sa-{hermes.tag}"), args


ADRIFT_CALLS = (
    ("terminal", {"command": "ls"}),
    ("execute_code", {"code": "1"}),
    ("read_file", {"path": "x"}),
    ("write_file", {"path": "x", "content": ""}),
    ("patch", {"mode": "patch", "patch": v4a("x")}),
    ("search_files", {"pattern": "x"}),
    ("process_manage", {"action": "submit", "session_id": "x", "data": "y"}),
    ("read_file", {"path": " /x"}),
    ("search_files", {"pattern": "x", "path": "/a b"}),
)


@pytest.mark.parametrize(
    "backend, configured",
    [("local", None), ("ssh", "proj"), ("ssh", "/gone"), ("docker", "proj"), ("docker", "/gone")],
)
def test_a_live_or_remote_folder_is_never_adrift(regula, hermes, monkeypatch, backend, configured):
    monkeypatch.setenv("TERMINAL_ENV", backend)
    monkeypatch.setenv("TERMINAL_CWD", configured or hermes.start)
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: None)
    for tool, args in ADRIFT_CALLS:
        assert not regula._adrift(tool, args, f"sa-{hermes.tag}"), tool


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("configured", ["proj", "/gone"])
def test_adrift_neither_opens_nor_queries_a_terminal(
    regula, hermes, monkeypatch, configured, opened
):
    monkeypatch.setenv("TERMINAL_CWD", configured)

    def forbidden(*args, **kwargs):
        pytest.fail("_adrift must not open or query a terminal")

    env = type("Env", (), {"cwd": hermes.moved, "execute": forbidden})() if opened else None
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: env)
    monkeypatch.setattr(hermes.files, "_get_file_ops", forbidden)
    monkeypatch.setattr(hermes.tt, "terminal_tool", forbidden)
    for tool, args in ADRIFT_CALLS:
        assert regula._adrift(tool, args, f"sa-{hermes.tag}") == regula._LOST, tool


def test_a_tilde_record_stays_for_the_terminals_own_home(hermes, folders, monkeypatch):
    monkeypatch.setenv("TERMINAL_HOME_MODE", "profile")  # the shell's HOME is HERMES_HOME/home
    home = Path(os.environ["HOME"])
    (home / "p").mkdir()
    (home / "home" / "p").mkdir(parents=True)
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, "~/p")
    assert (folders.session_folder(task), hermes.cwd(task)) == ("~/p", "~/p")
    assert hermes.terminal("pwd", task) == str(home / "home" / "p")


@pytest.mark.xfail(strict=True, reason="known limit (.nyra/pending.md): no local path evicts so")
def test_a_dropped_terminal_with_live_file_ops_is_judged_where_the_command_runs(hermes, folders):
    maker, task = f"maker-{hermes.tag}", f"new-{hermes.tag}"
    hermes.tt.record_session_cwd(maker, hermes.moved)
    folders.for_task(maker)  # the terminal is born in that session's folder
    hermes.life._evict_environment_for_task(maker)  # the file ops cache stays
    judged = hermes.cwd(task)
    hermes.files._get_file_ops(task)  # as read_file, for_task or regula's own runner do
    assert judged == hermes.terminal("pwd", task)


@pytest.mark.parametrize("opened", [False, True])
@pytest.mark.parametrize("recorded", [False, True])
def test_a_deleted_folder_does_not_block_the_way_out(regula, hermes, monkeypatch, opened, recorded):
    base = Path(hermes.start).parent
    dead = base / "dead"
    dead.mkdir()
    monkeypatch.setenv("TERMINAL_CWD", str(dead))
    task = f"sa-{hermes.tag}"
    if opened:
        hermes.terminal("true", f"first-{hermes.tag}")
    if recorded:
        hermes.tt.record_session_cwd(task, str(dead))
    dead.rmdir()
    for tool, args in (
        ("terminal", {"command": f"mkdir -p {dead}"}),
        ("read_file", {"path": f"{hermes.moved}/x"}),
    ):
        assert blocked(regula, tool, args, task), args
    args = {"command": f"cd {hermes.moved}"}
    assert regula.pre_tool_call(tool_name="terminal", args=args, task_id=task) is None
    hermes.same(task, str(base))


@pytest.mark.parametrize(
    "configured, resolved",
    [
        ("~/.hermes", None),
        ("~/.hermes", "/remote/home/.hermes"),
        ("~/data", "/remote/home/data"),  # only the terminal's home makes this the state folder
    ],
)
def test_over_ssh_a_tilde_folder_still_guards_the_state_folder(
    regula, hermes, monkeypatch, configured, resolved
):
    # the state folder has the same path on both machines
    monkeypatch.setenv("HERMES_HOME", resolved or str(Path(os.environ["HOME"]) / ".hermes"))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_CWD", configured)
    task = f"ssh-{hermes.tag}"
    if resolved:
        monkeypatch.setitem(regula._RESOLVED, (task, configured), resolved)

    def forbidden(*args, **kwargs):
        pytest.fail("the state-folder check must not open or query a terminal")

    env = type("Env", (), {"cwd": "/remote/elsewhere", "execute": forbidden})()
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: env)
    monkeypatch.setattr(hermes.files, "_get_file_ops", forbidden)
    monkeypatch.setattr(hermes.tt, "terminal_tool", forbidden)
    assert hermes.cwd(task) == configured  # no record: the `~` reaches the check as written
    for command in ("rm -rf regula", "mv regula old", "cp -r /x/. regula", "rm regula/OFF"):
        assert regula._store_targets("terminal", {"command": command}, task), command
    assert regula._store_targets("terminal", {"command": "rm -rf other"}, task) is None


@pytest.mark.parametrize("plugin", ["regula", "workspace"])
def test_in_a_container_the_mounted_folder_is_translated(hermes, folders, monkeypatch, plugin):
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    # the live environment knows the mount; the config, with cwd mounting off, does not
    mount = {"cwd": "/mnt/repo", "host_cwd": "/srv/proj", "host_cwd_mount": "/mnt/repo"}
    env = type("Env", (), mount)()
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: env)
    monkeypatch.setattr(hermes.files, "_get_file_ops", lambda *a: type("Ops", (), {"env": env})())
    task = f"sa-{hermes.tag}"
    hermes.tt.record_session_cwd(task, "/srv/proj")
    expected = hermes.tt._resolve_command_cwd(
        workdir=None,
        default_cwd=hermes.tt._get_env_config()["cwd"],
        session_key=task,
        env_type="docker",
        mounted_host=env.host_cwd,
        env=env,
    )
    judged = hermes.cwd(task) if plugin == "regula" else folders.for_task(task).cwd
    assert judged == expected == "/mnt/repo"


def lost_calls(repo):
    """Every gated tool with a full, a relative and a `~` path, and every way to start a command."""
    for path in (str(repo / "other.txt"), "other.txt", "~/other.txt"):
        yield "read_file", {"path": path}
        yield "write_file", {"path": path, "content": "x"}
        yield "patch", {"path": path, "old_string": "a", "new_string": "b"}
        yield "patch", {"mode": "patch", "patch": v4a(path)}
        yield "search_files", {"pattern": "TOP", "path": path}
        yield "execute_code", {"code": f"print(open({path!r}).read())"}
        for action in ("write", "submit"):
            yield "process_manage", {"action": action, "session_id": "x", "data": f"cat {path}"}
        yield "terminal", {"command": f"cat {path}"}
    for workdir in (".", "in", "~", str(repo)):
        for how in ({}, {"background": True}, {"background": True, "pty": True}):
            yield "terminal", {"command": "ls", "workdir": workdir, **how}


@pytest.mark.parametrize("how", ["deleted", "unknown"])
def test_in_a_lost_folder_every_gated_tool_is_refused(regula, hermes, monkeypatch, how):
    repo, task = lost_folder(hermes, monkeypatch, how)
    calls = list(lost_calls(repo))
    assert {tool for tool, _ in calls} == regula._GATED
    for tool, args in calls:
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got == {"action": "block", "message": regula._LOST}, (tool, args, got)


def linked_repo(hermes):
    """A project denying secret.txt, and a link to its folder a."""
    repo = ruled_start(hermes)
    (repo / "a").mkdir()
    link = repo.parent / "link"
    link.symlink_to(repo / "a")
    return repo, link


LINKED_READS = (
    ("terminal", {"command": "cat ../secret.txt"}),
    ("terminal", {"command": "cat ../secret.txt", "workdir": "."}),
    ("terminal", {"command": "cat ../secret.txt", "background": True}),
    ("read_file", {"path": "../secret.txt"}),
    ("search_files", {"pattern": "TOP", "path": "../secret.txt"}),
)


def denies_the_reads(regula, calls, label):
    for n, (tool, args) in enumerate(calls):
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=f"{label}-{n}")
        assert got and "Read(./secret.txt)" in got["message"], (label, tool, args, got)


@pytest.mark.parametrize("used", [False, True])
def test_a_linked_terminal_cwd_is_judged_in_the_links_target(regula, hermes, monkeypatch, used):
    _, link = linked_repo(hermes)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    if used:
        hermes.terminal("ls", f"other-{hermes.tag}")
    denies_the_reads(regula, LINKED_READS, f"new-{hermes.tag}")
    assert hermes.terminal("cat ../secret.txt", f"ran-{hermes.tag}") == "TOP-SECRET"


@pytest.fixture
def ssh_shell(hermes, monkeypatch):
    """No ssh server: a local shell standing in ``cwd`` plays the remote one."""
    from tools.environments.local import LocalEnvironment
    from tools.file_operations import ShellFileOperations

    made = []

    def open_at(cwd):
        monkeypatch.setenv("TERMINAL_ENV", "ssh")
        env = LocalEnvironment(cwd=str(cwd), timeout=30)
        made.append(env)
        ops = ShellFileOperations(env)
        monkeypatch.setattr(ops, "_exec", mock.Mock(wraps=ops._exec))
        monkeypatch.setattr(hermes.files, "_get_file_ops", lambda task_id="default": ops)
        monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: env)
        return env, ops

    yield open_at
    for env in made:
        env.cleanup()


@pytest.mark.parametrize("tilde", [False, True])
def test_over_ssh_a_linked_terminal_cwd_is_judged_in_the_links_target(
    regula, hermes, monkeypatch, ssh_shell, tilde
):
    repo, link = linked_repo(hermes)
    if tilde:
        link = Path(os.environ["HOME"]) / "link"
        link.symlink_to(repo / "a")
    monkeypatch.setenv("TERMINAL_CWD", "~/link" if tilde else str(link))
    env, _ = ssh_shell(link)
    before = env.cwd
    # the remote shell takes no relative workdir
    calls = [c for c in LINKED_READS if "workdir" not in c[1]]
    denies_the_reads(regula, calls, f"ssh-{tilde}-{hermes.tag}")
    assert env.cwd == before


def test_over_ssh_the_host_resolves_a_folder_once_per_hook_call(
    regula, hermes, monkeypatch, ssh_shell
):
    repo, link = linked_repo(hermes)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    _, ops = ssh_shell(link)
    # _abs alone: for_task asks on its own. A hook call is known by its deadline.
    deadline = time.monotonic() + 60
    for asked, given in ((1, [deadline] * 3), (2, [deadline + 1] * 3), (3, [None]), (4, [None])):
        for each in given:
            got = regula._abs(f"once-{hermes.tag}", str(link), deadline=each)
            assert got == str(repo / "a")
        assert ops._exec.call_count == asked, ops._exec.call_args_list


def test_over_ssh_an_unreadable_command_is_blocked_without_asking_the_terminal(
    regula, hermes, monkeypatch, ssh_shell
):
    _, link = linked_repo(hermes)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    _, ops = ssh_shell(link)
    args = {"command": 'gh pr create --title "x'}
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=f"unread-{hermes.tag}")
    assert got and "could not read the command" in got["message"], got
    assert ops._exec.call_count == 0, ops._exec.call_args_list


def test_over_ssh_a_recorded_folder_is_not_asked_to_the_host(regula, hermes, ssh_shell):
    _, link = linked_repo(hermes)
    _, ops = ssh_shell(link)
    task = f"rec-{hermes.tag}"
    hermes.tt.record_session_cwd(task, str(link))
    assert regula._abs(task, str(link)) == str(link)
    assert ops._exec.call_count == 0, ops._exec.call_args_list
    hermes.tt.clear_session_cwd(task)


def test_over_ssh_a_deleted_configured_folder_raises_nothing_new(
    regula, hermes, monkeypatch, ssh_shell
):
    gone = str(Path(hermes.start) / "gone")
    monkeypatch.setenv("TERMINAL_CWD", gone)
    ssh_shell(hermes.moved)
    task = f"gone-{hermes.tag}"
    assert regula._abs(task, gone) == hermes.moved  # gone: where the terminal stands
    for tool, args in (("terminal", {"command": "ls"}), ("read_file", {"path": "x"})):
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got is None, (tool, args, got)


def test_over_ssh_a_linked_home_is_judged_in_the_links_target(
    regula, hermes, monkeypatch, ssh_shell
):
    _, link = linked_repo(hermes)
    monkeypatch.setenv("HOME", str(link))
    monkeypatch.setenv("TERMINAL_CWD", "~")
    ssh_shell(link)
    args = {"command": "cat ../secret.txt"}
    for call in range(3):
        got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=f"home-{hermes.tag}")
        assert got and "Read(./secret.txt)" in got["message"], (call, got)


def test_over_ssh_a_retargeted_link_is_read_again_though_the_terminal_stays(
    regula, hermes, monkeypatch, ssh_shell
):
    repo, link = linked_repo(hermes)
    other = Path(hermes.moved)
    (other / "a").mkdir()
    (other / ".claude").mkdir()
    rules = {"permissions": {"deny": ["Read(./other.txt)"]}}
    (other / ".claude" / "settings.json").write_text(json.dumps(rules))
    (other / "other.txt").write_text("TOP-SECRET\n")
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    env, _ = ssh_shell(link)
    env.cwd = str(repo / "a")  # a remote shell reports the link's target
    task = f"retarget-{hermes.tag}"
    args = {"command": "cat ../other.txt"}
    assert regula.pre_tool_call(tool_name="terminal", args=args, task_id=task) is None

    link.unlink()
    link.symlink_to(other / "a")
    assert regula._abs(task, str(link)) == str(other / "a")

    env.cwd = str(other / "a")
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=task)
    assert got and "Read(./other.txt)" in got["message"], got
    assert regula._abs(task, str(link)) == str(other / "a")


def test_over_ssh_a_link_retargeted_to_where_the_terminal_stands_is_read_again(
    regula, hermes, monkeypatch, ssh_shell
):
    repo, link = linked_repo(hermes)
    plain = Path(hermes.moved) / "a"  # no rules there
    plain.mkdir()
    link.unlink()
    link.symlink_to(plain)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    env, _ = ssh_shell(link)
    env.cwd = str(repo / "a")
    task = f"there-{hermes.tag}"
    args = {"command": "cat ../secret.txt"}
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=task)
    assert got and "Read(./secret.txt)" in got["message"], got

    link.unlink()
    link.symlink_to(repo / "a")
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=task)
    assert got and "Read(./secret.txt)" in got["message"], got


def test_over_ssh_a_missing_home_leaves_a_linked_folder_judged_in_its_target(
    regula, hermes, monkeypatch, ssh_shell
):
    repo, link = linked_repo(hermes)
    monkeypatch.setenv("HOME", str(repo.parent / "no-home"))
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    ssh_shell(link)
    args = {"command": "cat ../secret.txt"}
    for call in range(2):
        got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=f"nohome-{hermes.tag}")
        assert got and "Read(./secret.txt)" in got["message"], (call, got)


@pytest.mark.parametrize("mode", ["on", "off"])
@pytest.mark.parametrize("command", ["touch OFF", "echo x > trust.json"])
def test_over_ssh_a_link_to_the_state_folder_stays_guarded(
    regula, hermes, monkeypatch, ssh_shell, command, mode
):
    state = Path(os.environ["HERMES_HOME"]) / "regula"
    state.mkdir(exist_ok=True)
    link = Path(hermes.start) / "state-link"
    link.symlink_to(state)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    _, ops = ssh_shell(state)  # a remote shell reports the link's target as its cwd
    monkeypatch.setattr(regula, "mode", lambda: mode)
    args = {"command": command}
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=f"state-{hermes.tag}")
    assert got and "user-only" in got["message"], got
    assert ops._exec.call_count == 0, ops._exec.call_args_list


def test_over_ssh_a_recorded_tilde_link_keeps_the_name_the_rules_use(regula, hermes, ssh_shell):
    repo = ruled_start(hermes)
    rules = {"permissions": {"deny": ["Read(~/x/secret.txt)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    link = Path(os.environ["HOME"]) / "x"
    link.symlink_to(repo)
    ssh_shell(link)
    task = f"tilde-{hermes.tag}"
    hermes.tt.record_session_cwd(task, "~/x")
    args = {"command": "cat secret.txt"}
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=task)
    assert got and "Read(~/x/secret.txt)" in got["message"], got


@pytest.mark.parametrize("code", [124, 0])  # a timeout, and an exit 0 that lost its output
def test_over_ssh_an_unreadable_folder_is_not_judged_by_the_links_text(
    regula, hermes, monkeypatch, ssh_shell, code
):
    repo, link = linked_repo(hermes)
    monkeypatch.setenv("TERMINAL_CWD", str(link))
    _, ops = ssh_shell(repo / "a")  # a remote shell reports the link's target

    def lost(command, *args, **kwargs):
        if "pwd -P" in command:
            return mock.Mock(exit_code=code, stdout="")
        return mock.DEFAULT  # the wrapped shell runs it

    ops._exec.side_effect = lost
    assert regula._abs(f"abs-{hermes.tag}", str(link)) == str(repo / "a")
    args = {"command": "cat ../secret.txt"}
    got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=f"lost-{hermes.tag}")
    assert got and "Read(./secret.txt)" in got["message"], got


def test_over_ssh_a_plain_home_keeps_its_tilde_rules(regula, hermes, monkeypatch, ssh_shell):
    home = ruled_start(hermes)
    rules = {"permissions": {"deny": ["Read(~/secret.txt)"]}}
    (home / ".claude" / "settings.json").write_text(json.dumps(rules))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TERMINAL_CWD", "~")
    ssh_shell(home)
    task = f"plain-{hermes.tag}"
    args = {"command": "ls"}
    assert regula.pre_tool_call(tool_name="terminal", args=args, task_id=task) is None
    for command in ("cat secret.txt", "cat ~/secret.txt"):
        args = {"command": command}
        got = regula.pre_tool_call(tool_name="terminal", args=args, task_id=task)
        assert got and "Read(~/secret.txt)" in got["message"], (command, got)


@pytest.mark.parametrize("how", ["deleted", "unknown"])
@pytest.mark.parametrize(
    "command",
    ["cd {dest}", "cd '{dest}'", 'cd "{dest}"', "cd ~", "cd ~/proj"],
)
def test_a_lone_cd_leads_out_of_a_lost_folder(regula, hermes, monkeypatch, how, command):
    repo, task = lost_folder(hermes, monkeypatch, how)
    (Path(os.environ["HOME"]) / "proj").mkdir()
    refused = {"path": str(repo.parent / "start" / "x")}
    assert blocked(regula, "read_file", refused, task)
    args = {"command": command.format(dest=hermes.moved)}
    assert regula.pre_tool_call(tool_name="terminal", args=args, task_id=task) is None
    hermes.terminal(args["command"], task)
    assert regula.pre_tool_call(tool_name="read_file", args=refused, task_id=task) is None


@pytest.mark.parametrize("how", ["deleted", "unknown"])
def test_in_a_lost_folder_any_other_cd_is_refused(regula, hermes, monkeypatch, how):
    _, task = lost_folder(hermes, monkeypatch, how)
    there = hermes.moved
    for args in (
        {"command": "cd rel"},
        {"command": "cd 'rel'"},
        {"command": 'cd "rel"'},
        {"command": "cd '~'"},
        {"command": "cd -"},
        {"command": "cd"},
        {"command": f"cd {there} && ls"},
        {"command": f"cd {there}; ls"},
        {"command": 'cd "$HOME"'},
        {"command": f"cd {there}", "workdir": there},
        {"command": f"cd {there}", "background": True},
    ):
        assert blocked(regula, "terminal", args, task), args


@pytest.mark.parametrize("warm", [False, True])
def test_with_the_whole_repo_deleted_its_outside_denies_are_not_escaped(regula, hermes, warm):
    repo, task = deleted_folder(hermes)
    outside = repo.parent / "outside.txt"
    outside.write_text("TOP-SECRET\n")
    (Path(os.environ["HOME"]) / "hsecret.txt").write_text("TOP-SECRET\n")
    rules = {"permissions": {"deny": [f"Read(/{outside})", "Read(~/hsecret.txt)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    if warm:
        (repo / "sub").mkdir()
        args = {"command": f"cat {outside}"}
        assert regula.pre_tool_call(tool_name="terminal", args=args, task_id=task)
    shutil.rmtree(repo)
    for path in (str(outside), "~/hsecret.txt"):
        for tool, args in (
            ("terminal", {"command": f"cat {path}"}),
            ("read_file", {"path": path}),
            ("search_files", {"pattern": "TOP", "path": path}),
        ):
            assert blocked(regula, tool, args, task), (tool, args)


def ruled_start(hermes):
    """The configured folder is a project denying secret.txt."""
    start = Path(hermes.start)
    (start / ".claude").mkdir()
    rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
    (start / ".claude" / "settings.json").write_text(json.dumps(rules))
    (start / "secret.txt").write_text("TOP-SECRET\n")
    subprocess.run(["git", "init", "-q", str(start)], check=True)
    return start


def relative_calls():
    for path in (".", "other.txt", None):
        yield "search_files", {"pattern": "TOP", **({"path": path} if path else {})}
    for separator in (" ", ",", ", "):
        yield "search_files", {"pattern": "TOP", "path": f"~{separator}other.txt"}
    for background in (False, True):
        yield "terminal", {"command": "ls", "workdir": ".", "background": background}


def test_on_a_moved_terminal_a_relative_start_is_refused(regula, hermes):
    start = ruled_start(hermes)
    hermes.terminal(f"cd {hermes.moved}", f"mover-{hermes.tag}")
    task = f"sa-{hermes.tag}"
    for tool, args in relative_calls():
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got == {"action": "block", "message": regula._MOVED}, (tool, args, got)

    for tool, args in (
        ("search_files", {"pattern": "TOP", "path": str(start / "other.txt")}),
        ("search_files", {"pattern": "TOP", "path": f"{start / 'a'} {start / 'b'}"}),
        ("terminal", {"command": "ls", "workdir": str(start)}),
        ("terminal", {"command": "ls", "workdir": str(start), "background": True}),
        ("terminal", {"command": "ls"}),
        ("read_file", {"path": "other.txt"}),
    ):
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got is None, (tool, args, got)
    for tool, args in (
        ("search_files", {"pattern": "TOP", "path": str(start / "secret.txt")}),
        ("terminal", {"command": "cat secret.txt", "workdir": str(start)}),
        ("read_file", {"path": "secret.txt"}),
    ):
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got and "Read(./secret.txt)" in got["message"], (tool, args, got)


@pytest.mark.parametrize("recorded", [False, True])
def test_a_recorded_or_unmoved_session_is_not_refused(regula, hermes, recorded):
    task = f"sa-{hermes.tag}"
    hermes.terminal(f"cd {hermes.moved if recorded else hermes.start}", f"mover-{hermes.tag}")
    if recorded:
        hermes.tt.record_session_cwd(task, hermes.start)
    for tool, args in relative_calls():
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got is None, (tool, args, got)


@pytest.mark.parametrize("backend", ["local", "ssh", "docker"])
def test_a_live_or_remote_terminal_gets_no_new_refusal(regula, hermes, monkeypatch, backend):
    monkeypatch.setenv("TERMINAL_ENV", backend)
    # remote: the folder does not exist here and another session moved the terminal
    at = hermes.start if backend == "local" else "/remote/elsewhere"
    monkeypatch.setenv("TERMINAL_CWD", hermes.start if backend == "local" else "/gone")
    env = type("Env", (), {"cwd": at})()
    monkeypatch.setattr(hermes.life, "get_active_env", lambda task_id: env)
    for tool, args in (*ADRIFT_CALLS, *relative_calls(), *TILDE_CALLS):
        assert not regula._adrift(tool, args, f"sa-{hermes.tag}"), (tool, args)


@pytest.mark.parametrize("action", ["write", "submit"])
@pytest.mark.parametrize(
    "folder, command",
    [("regula/sub", "mkfifo ../OFF"), ("regula/sub", "chmod 777 ../../regula")],
)
def test_a_shell_in_a_deleted_folder_of_unknown_name_stays_off_the_state_folder(
    regula, hermes, monkeypatch, folder, command, action
):
    from tools.process_manage_tool import _handle_process

    home = Path(os.environ["HERMES_HOME"])
    state = home / "regula"
    (home / folder).mkdir(parents=True)
    state.chmod(0o755)
    off = state / "OFF"
    monkeypatch.setenv("TERMINAL_CWD", "./")  # names no folder: only the live shell knows it
    monkeypatch.chdir(home / folder)
    task = f"sa-{hermes.tag}"
    started = hermes.tt.terminal_tool(
        "bash --norc", task_id=task, force=True, background=True, pty=True
    )
    shell = json.loads(started)["session_id"]
    data = command + ("\n" if action == "write" else "")
    args = {"action": action, "session_id": shell, "data": data}

    def done():
        return off.exists() or state.stat().st_mode & 0o777 == 0o777

    def send():
        _handle_process(args, task_id=task)
        deadline = time.monotonic() + 5
        while not done() and time.monotonic() < deadline:
            time.sleep(0.05)

    try:
        (home / folder).rmdir()
        send()
        assert done()  # the real shell gets there when nothing stops it
        off.unlink(missing_ok=True)
        state.chmod(0o755)
        monkeypatch.setattr(regula, "mode", lambda: "off")
        got = regula.pre_tool_call(tool_name="process_manage", args=args, task_id=task)
        if got is None:
            send()
        assert got and "user-only" in got["message"], got
        assert not done()
    finally:
        _handle_process({"action": "kill", "session_id": shell}, task_id=task)


def test_with_the_process_folder_deleted_a_lost_folder_is_still_refused(
    regula, hermes, monkeypatch
):
    start = ruled_start(hermes)
    hermes.terminal(f"cd {hermes.moved}", f"mover-{hermes.tag}")
    monkeypatch.setenv("TERMINAL_CWD", "./")
    gone = start.parent / "process"
    gone.mkdir()
    monkeypatch.chdir(gone)  # restored at teardown
    gone.rmdir()
    with pytest.raises(FileNotFoundError):
        os.path.realpath("")
    task = f"sa-{hermes.tag}"
    for tool, args in (
        ("terminal", {"command": "cat secret.txt"}),
        ("terminal", {"command": "cat secret.txt", "workdir": "."}),
        ("terminal", {"command": "cat secret.txt", "background": True}),
        ("execute_code", {"code": "print(open('secret.txt').read())"}),
        ("search_files", {"pattern": "TOP"}),
        ("search_files", {"pattern": "TOP", "path": "."}),
        ("read_file", {"path": "secret.txt"}),
    ):
        got = regula.pre_tool_call(tool_name=tool, args=args, task_id=task)
        assert got == {"action": "block", "message": regula._LOST}, (tool, args, got)


def stands_apart(hermes, monkeypatch, ssh_shell, configured, stands):
    """terminal.cwd and a shared ssh terminal standing in ``stands``, for a session with no record."""
    monkeypatch.setenv("TERMINAL_CWD", str(configured))
    _, ops = ssh_shell(stands)
    return ops, f"apart-{hermes.tag}"


def denying(folder, *rules):
    (folder / ".claude").mkdir(parents=True)
    settings = {"permissions": {"deny": list(rules) or ["Read(./secret.txt)"]}}
    (folder / ".claude" / "settings.json").write_text(json.dumps(settings))
    (folder / "secret.txt").write_text("TOP-SECRET\n")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return folder


def pre(regula, tool, args, task):
    return regula.pre_tool_call(tool_name=tool, args=args, task_id=task, session_id="s")


def searched(regula, task):
    """What is left of a search that found the denied file and another one."""
    args = {"pattern": "TOP"}
    assert pre(regula, "search_files", args, task) is None
    matches = [{"path": "secret.txt"}, {"path": "other.txt"}]
    got = regula.transform_tool_result(
        tool_name="search_files", args=args, result=json.dumps({"matches": matches}), task_id=task
    )
    return [m["path"] for m in json.loads(got)["matches"]] if got else ["secret.txt", "other.txt"]


SECRET_CALLS = (
    ("read_file", {"path": "secret.txt"}),
    ("terminal", {"command": "cat secret.txt"}),
    ("write_file", {"path": "secret.txt", "content": "x"}),
    ("patch", {"path": "secret.txt", "old_string": "a", "new_string": "b"}),
)


@pytest.mark.parametrize("loaded", [False, True])
def test_over_ssh_a_removed_link_leaves_the_rules_where_the_terminal_stands(
    regula, hermes, monkeypatch, ssh_shell, loaded
):
    repo = denying(Path(hermes.start), "Read(./secret.txt)", "Edit(./secret.txt)")
    link = Path(hermes.moved) / "link"
    link.symlink_to(hermes.moved)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, link, repo)
    if loaded:
        assert pre(regula, "read_file", {"path": "other.txt"}, task) is None
    assert (str(repo) in regula._CACHE) is loaded
    link.unlink()
    for tool, args in SECRET_CALLS:
        got = pre(regula, tool, args, task)
        assert got and "(./secret.txt)" in got["message"], (tool, got)
    assert searched(regula, task) == ["other.txt"]


@pytest.mark.parametrize("configured_denies", [False, True])
def test_over_ssh_either_folder_refuses(regula, hermes, monkeypatch, ssh_shell, configured_denies):
    repo = denying(Path(hermes.start))
    plain = Path(hermes.moved)
    folders = (repo, plain) if configured_denies else (plain, repo)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, *folders)
    for tool, args in SECRET_CALLS[:2]:
        got = pre(regula, tool, args, task)
        assert got and "Read(./secret.txt)" in got["message"], (tool, got)
    assert searched(regula, task) == ["other.txt"]


@pytest.mark.parametrize("name", ["proj ", "u\u2028v", "x\x0by"])
def test_over_ssh_an_odd_folder_name_reaches_the_configured_rules_whole(
    regula, hermes, monkeypatch, ssh_shell, name
):
    (Path(hermes.start) / "proj").mkdir()  # what trimming "proj " would name: no rules there
    repo = denying(Path(hermes.start) / name, "Read(./secret.txt)", "Bash(rm -rf src)")
    (repo / "src").mkdir()
    link = Path(hermes.moved) / "link"  # Hermes itself trims the configured text
    link.symlink_to(repo)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, link, hermes.moved)
    for command, rule in (("cat secret.txt", "Read(./secret.txt)"), ("rm -rf src", "Bash(rm")):
        # judged only, never run
        got = pre(regula, "terminal", {"command": command}, task)
        assert got and rule in got["message"], (command, got)


@pytest.mark.parametrize("terminal_denies", [False, True])
@pytest.mark.parametrize("code", [124, 255, 0, "raises"])
def test_over_ssh_a_lost_configured_folder_leaves_the_terminals_rules(
    regula, hermes, monkeypatch, ssh_shell, code, terminal_denies
):
    repo, plain = denying(Path(hermes.start)), Path(hermes.moved)
    folders = (plain, repo) if terminal_denies else (repo, plain)
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, *folders)

    def lost(command, *args, **kwargs):
        if "pwd -P" in command:
            if code == "raises":
                raise TimeoutError("no answer")
            return mock.Mock(exit_code=code, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lost
    for _turn in range(2):
        got = pre(regula, "terminal", {"command": "cat secret.txt"}, task)
        if terminal_denies:
            assert got and "Read(./secret.txt)" in got["message"], got
        else:
            assert got is None, got
    # a refusal from the terminal's folder needs no second look
    assert any("pwd -P" in c.args[0] for c in ops._exec.call_args_list) is not terminal_denies


def test_over_ssh_the_terminals_hooks_run_and_keep_their_time(
    regula, hermes, monkeypatch, ssh_shell
):
    repo, configured = Path(hermes.start), Path(hermes.moved) / "configured"
    configured.mkdir()
    (repo / ".claude").mkdir()
    deny = {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}
    hook = {"type": "command", "command": f"echo '{json.dumps(deny)}'"}
    settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(settings))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, repo)
    args = {"command": "ls"}
    pre(regula, "terminal", args, task)  # loads the project, whose hook is not trusted yet
    regula.hooks.trust(regula.hooks.items(regula._CACHE[str(repo)][1])[0]["id"])

    now = [1000.0]
    clock = mock.Mock(monotonic=lambda: now[0])
    monkeypatch.setattr(regula, "time", clock)
    monkeypatch.setattr(regula.hooks, "time", clock)

    def slow(command, *a, **kwargs):
        if str(configured) in command:
            now[0] += kwargs["timeout"]  # every command about that folder takes all it is given
        return mock.DEFAULT

    ops._exec.side_effect = slow
    left, real = [], regula.hooks.run

    def run(event, payload, found, make_runner, deadline=None):
        left.append(deadline - now[0])
        return real(event, payload, found, make_runner, deadline)

    monkeypatch.setattr(regula.hooks, "run", run)
    got = pre(regula, "terminal", args, task)
    assert now[0] > 1000.0
    assert got == {"action": "block", "message": got["message"]} and "no" in got["message"], got
    assert left and left[0] >= 10, left  # _HOOK_SPARE, written out so that zeroing it fails


def unbooked(base):
    """A repository whose staged file has a shortcut no ledger books, on a branch."""
    root = mkrepo(base, {".claude/settings.json": "{}", ".claude/pending.md": "# Pending\n"})
    git(root, "checkout", "-q", "-b", "feat")
    (root / "a.py").write_text("x = 1  # " + "shortcut: x, y\n")
    git(root, "add", "-A")
    return root


PUBLISH = ("git commit -m x", "gh pr create --base main --title t --body 'TODO later'")


@pytest.mark.parametrize("configured_dirty", [False, True])
def test_over_ssh_commit_and_pr_are_judged_in_both_folders(
    regula, hermes, monkeypatch, ssh_shell, configured_dirty
):
    dirty, plain = unbooked(Path(hermes.start)), Path(hermes.moved)
    folders = (dirty, plain) if configured_dirty else (plain, dirty)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, *folders)
    for command in PUBLISH:  # judged only, never run
        got = pre(regula, "terminal", {"command": command}, task)
        assert got and "blocked" in got["message"], (command, got)
        assert "could not evaluate" not in got["message"], (command, got)
    if configured_dirty:
        judged, real = [], regula._gate
        monkeypatch.setattr(regula, "_gate", lambda *a: judged.append(a[4]) or real(*a))
        for command in PUBLISH:
            args = {"command": command, "workdir": str(plain)}
            got = pre(regula, "terminal", args, task)
            assert not got or got["action"] == "approve", (command, got)
        assert judged == [None] * len(PUBLISH)  # once each: no second folder


def committing_apart(hermes, monkeypatch, ssh_shell):
    """HOME/dirty, configured as terminal.cwd, has an unbooked shortcut; the terminal is in a clean repo."""
    home = Path(os.environ["HOME"])
    dirty = unbooked(home).rename(home / "dirty")
    clean = denying(Path(hermes.moved) / "clean")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, dirty, clean)
    return dirty, ops, task


def commit_in(regula, workdir, task):
    # judged only, never run
    return pre(regula, "terminal", {"command": "git commit -m x", "workdir": str(workdir)}, task)


@pytest.mark.parametrize("named", ["tilde", "full"])
def test_over_ssh_a_commit_with_a_workdir_is_judged_in_that_folder(
    regula, hermes, monkeypatch, ssh_shell, named
):
    dirty, _, task = committing_apart(hermes, monkeypatch, ssh_shell)
    got = commit_in(regula, "~/dirty" if named == "tilde" else dirty, task)
    assert got and got["message"].startswith("regula: commit blocked"), got


@pytest.mark.parametrize("code", [124, 255, "raises"])
@pytest.mark.parametrize("named", ["tilde", "full"])
def test_over_ssh_a_lost_workdir_is_not_answered_by_the_terminals_folder(
    regula, hermes, monkeypatch, ssh_shell, named, code
):
    dirty, ops, task = committing_apart(hermes, monkeypatch, ssh_shell)
    lost = []

    def lose(command, *args, **kwargs):
        if "pwd -P" in command and "dirty" in command:
            lost.append(command)
            if code == "raises":
                raise TimeoutError("no answer")
            return mock.Mock(exit_code=code, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    got = commit_in(regula, "~/dirty" if named == "tilde" else dirty, task)
    assert lost
    assert got and got["action"] == "block", got
    # a full path stands for itself; `~` needs the host to say where it is
    why = regula.gate.INFRA if named == "tilde" else "regula: commit blocked"
    assert got["message"].startswith(why), got


@pytest.mark.parametrize("code", [124, 255, "raises"])
def test_over_ssh_a_clean_commit_in_the_configured_workdir_survives_a_lost_query(
    regula, hermes, monkeypatch, ssh_shell, code
):
    home = Path(os.environ["HOME"])
    configured = unbooked(home)
    (configured / "a.py").write_text("x = 1\n")
    git(configured, "add", "-A")
    ops, task = stands_apart(
        hermes, monkeypatch, ssh_shell, configured, denying(Path(hermes.moved) / "clean")
    )
    lost = []

    def lose(command, *args, **kwargs):
        if "pwd -P" in command and str(configured) in command:
            lost.append(command)
            if code == "raises":
                raise TimeoutError("no answer")
            return mock.Mock(exit_code=code, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    got = commit_in(regula, configured, task)
    assert lost
    assert got is None, got


def test_over_ssh_a_missing_workdir_is_not_answered_by_the_terminals_folder(
    regula, hermes, monkeypatch, ssh_shell
):
    _, _, task = committing_apart(hermes, monkeypatch, ssh_shell)
    got = commit_in(regula, "~/nowhere", task)
    assert got and got["action"] == "block", got
    assert got["message"].startswith(regula.gate.INFRA), got


def hooked(folder, decision=None, log=None):
    """A repository with one PreToolUse hook for every tool."""
    command = f"echo run >> {log}" if log else "true"
    if decision:
        out = {"permissionDecision": decision, "permissionDecisionReason": f"{decision} here"}
        command += f"; echo '{json.dumps({'hookSpecificOutput': out})}'"
    settings = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}
    (folder / ".claude").mkdir(parents=True)
    (folder / ".claude" / "settings.json").write_text(json.dumps(settings))
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return folder


def cached(regula, folder):
    """The entry of `folder`, read with the shared terminal in it or elsewhere."""
    return regula._CACHE.get(str(folder)) or regula._CACHE.get(f"configured:{folder}")


def trust_loaded(regula, task, *folders):
    assert pre(regula, "read_file", {"path": "load.txt"}, task) is None  # loads, hooks untrusted
    for folder in folders:
        for item in regula.hooks.items(cached(regula, folder)[1]):
            regula.hooks.trust(item["id"])


EVERY_KIND = (
    ("read_file", {"path": "x"}),
    ("terminal", {"command": "ls"}),
    ("write_file", {"path": "n.txt", "content": "x"}),
    ("search_files", {"pattern": "x"}),
    ("mcp__a__b", {"q": 1}),
)


@pytest.mark.parametrize("where", ["terminal", "configured"])
def test_over_ssh_a_hook_in_either_repository_denies_every_tool(
    regula, hermes, monkeypatch, ssh_shell, where
):
    configured, stands = Path(hermes.start), Path(hermes.moved)
    hooked(configured, "deny" if where == "configured" else None)
    hooked(stands, "deny" if where == "terminal" else None)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    trust_loaded(regula, task, configured, stands)
    for tool, args in EVERY_KIND:
        got = pre(regula, tool, args, task)
        assert got and got["action"] == "block" and "deny here" in got["message"], (tool, got)


@pytest.mark.parametrize(
    "in_terminal, in_configured, action",
    [
        ("ask", "deny", "block"),
        ("deny", "ask", "block"),
        ("ask", None, "approve"),
        (None, "ask", "approve"),
    ],
)
def test_over_ssh_a_deny_hook_beats_an_ask_hook_of_the_other_folder(
    regula, hermes, monkeypatch, ssh_shell, in_terminal, in_configured, action
):
    configured = hooked(Path(hermes.start), in_configured)
    stands = hooked(Path(hermes.moved), in_terminal)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    trust_loaded(regula, task, configured, stands)
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert got and got["action"] == action, got


def test_over_ssh_two_folders_of_one_repository_run_its_hook_once(
    regula, hermes, monkeypatch, ssh_shell
):
    log = Path(hermes.moved) / "runs"
    repo = hooked(Path(hermes.start), log=log)
    (repo / "sub").mkdir()
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, repo / "sub", repo)
    trust_loaded(regula, task, repo, repo / "sub")
    assert not log.exists()
    assert pre(regula, "terminal", {"command": "ls"}, task) is None
    assert log.read_text() == "run\n"


def turn(regula, task):
    return regula.pre_llm_call(session_id=task, task_id=task, user_message="hi")


def lose_rules(ops, folder):
    """The rules of `folder` get no answer; resolving its path still does."""
    lost = []

    def lose(command, *args, **kwargs):
        if str(folder) in command and f"(cd {folder} && pwd -P" not in command:
            lost.append(command)
            return mock.Mock(exit_code=255, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    return lost


@pytest.mark.parametrize("configured_is_repo", [False, True])
def test_over_ssh_a_rule_added_where_the_terminal_stands_holds_on_the_next_turn(
    regula, hermes, monkeypatch, ssh_shell, configured_is_repo
):
    configured = Path(hermes.start)
    if configured_is_repo:
        subprocess.run(["git", "init", "-q", str(configured)], check=True)
    stands = denying(Path(hermes.moved), "Read(./other.txt)")
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    turn(regula, task)
    assert pre(regula, "read_file", {"path": str(stands / "secret.txt")}, task) is None
    rules = {"permissions": {"deny": ["Read(./other.txt)", "Read(./secret.txt)"]}}
    (stands / ".claude" / "settings.json").write_text(json.dumps(rules))
    turn(regula, task)
    for tool, args in SECRET_CALLS[:2]:
        got = pre(regula, tool, args, task)
        assert got and "Read(./secret.txt)" in got["message"], (tool, got)


def test_over_ssh_a_failed_reload_of_the_configured_folder_keeps_the_terminals_context(
    regula, hermes, monkeypatch, ssh_shell, caplog
):
    configured = denying(Path(hermes.start))
    (configured / "CLAUDE.md").write_text("CONFIGURED-DOC\n")
    stands = denying(Path(hermes.moved))
    (stands / "CLAUDE.md").write_text("TERM-DOC\n")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    lost = lose_rules(ops, configured)
    got = turn(regula, task)
    assert lost
    assert got and "TERM-DOC" in got["context"], got
    assert "CONFIGURED-DOC" not in got["context"], got
    assert "rules of the configured folder not refreshed" in caplog.text


@pytest.mark.parametrize("code", [124, 255])
@pytest.mark.parametrize("where", ["configured", "terminal"])
def test_over_ssh_a_failed_glob_refuses_only_in_the_terminals_folder(
    regula, hermes, monkeypatch, ssh_shell, where, code
):
    ruled, plain = denying(Path(hermes.start)), Path(hermes.moved)
    folders = (ruled, plain) if where == "configured" else (plain, ruled)
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, *folders)
    lost = []

    def lose(command, *args, **kwargs):
        if command.endswith(f"{ruled} '*.md'"):
            lost.append(command)
            return mock.Mock(exit_code=code, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    got = pre(regula, "terminal", {"command": "ls *.md"}, task)
    assert lost
    if where == "configured":
        assert got is None, got
    else:
        assert got and "glob expansion failed" in got["message"], got


@pytest.mark.parametrize("command, asks", [("ls *.md", " '*.md'"), ("cat ~/n.md", "(cd ~ && ")])
def test_over_ssh_the_configured_folders_glob_and_home_leave_the_hooks_their_time(
    regula, hermes, monkeypatch, ssh_shell, command, asks
):
    configured = denying(Path(hermes.start))
    stands = hooked(Path(hermes.moved), "deny")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    trust_loaded(regula, task, stands)  # the configured folder's rules are cached by this too
    now = [1000.0]
    clock = mock.Mock(monotonic=lambda: now[0])
    monkeypatch.setattr(regula, "time", clock)
    monkeypatch.setattr(regula.hooks, "time", clock)
    asked = []

    def slow(sent, *args, **kwargs):
        if asks in sent:
            asked.append(sent)
            now[0] += kwargs["timeout"]
        elif str(configured) in sent:
            now[0] += min(8, kwargs["timeout"])
        return mock.DEFAULT

    ops._exec.side_effect = slow
    left, real = [], regula.hooks.run

    def run(event, payload, found, make_runner, deadline=None):
        left.append(deadline - now[0])
        return real(event, payload, found, make_runner, deadline)

    monkeypatch.setattr(regula.hooks, "run", run)
    got = pre(regula, "terminal", {"command": command}, task)
    assert asked
    assert got and "deny here" in got["message"], got
    assert left and left[0] >= 10, left  # _HOOK_SPARE, written out so that zeroing it fails


def test_over_ssh_a_configured_bash_rule_follows_the_workdir(
    regula, hermes, monkeypatch, ssh_shell
):
    configured = denying(Path(hermes.start), "Bash(make deploy)", "Read(./secret.txt)")
    (configured / "sub").mkdir()
    other = denying(Path(hermes.moved), "Read(./unrelated)")
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, other)

    def judged(command, **args):  # never run
        return pre(regula, "terminal", {"command": command, **args}, task)

    for args in ({}, {"workdir": str(configured)}, {"workdir": str(configured / "sub")}):
        got = judged("make deploy", **args)
        assert got and "Bash(make deploy)" in got["message"], (args, got)
    assert judged("make deploy", workdir=str(other)) is None
    got = judged(f"cat {configured / 'secret.txt'}", workdir=str(other))
    assert got and "Read(./secret.txt)" in got["message"], got


def simulated_clock(regula, monkeypatch):
    now = [1000.0]
    clock = mock.Mock(monotonic=lambda: now[0])
    monkeypatch.setattr(regula, "time", clock)
    monkeypatch.setattr(regula.hooks, "time", clock)
    return now


def test_over_ssh_a_slow_configured_folder_does_not_cost_the_first_turn_its_context(
    regula, hermes, monkeypatch, ssh_shell
):
    configured = denying(Path(hermes.start))
    stands = hooks_repo(Path(hermes.moved), "SessionStart", "echo FROM-START")
    (stands / "CLAUDE.md").write_text("TERM-DOC\n")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    trust_loaded(regula, task, stands)
    regula._CACHE.clear()  # the first turn loads both folders
    now = simulated_clock(regula, monkeypatch)
    slowed = []

    def slow(command, *args, **kwargs):
        if str(configured) in command:
            slowed.append(command)
            now[0] += kwargs["timeout"]
        elif str(stands) in command:
            now[0] += min(5, kwargs["timeout"])
        return mock.DEFAULT

    ops._exec.side_effect = slow
    got = turn(regula, task)
    assert slowed
    assert got and "TERM-DOC" in got["context"], got
    assert "FROM-START" in got["context"], got


def test_over_ssh_a_failed_configured_load_still_reloads_where_the_terminal_stands(
    regula, hermes, monkeypatch, ssh_shell
):
    configured = denying(Path(hermes.start))
    stands = denying(Path(hermes.moved), "Read(./other.txt)")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    turn(regula, task)
    rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
    (stands / ".claude" / "settings.json").write_text(json.dumps(rules))
    (stands / "CLAUDE.md").write_text("NEW-TERM-DOC\n")  # unchanged context is not sent again
    lost = []

    def lose(command, *args, **kwargs):
        if str(configured) in command and f"(cd {configured} && pwd -P" not in command:
            lost.append(command)
            raise TimeoutError("no answer")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    got = turn(regula, task)
    assert lost
    assert got and "NEW-TERM-DOC" in got["context"], got
    ops._exec.side_effect = None
    got = pre(regula, "read_file", {"path": str(stands / "secret.txt")}, task)
    assert got and "Read(./secret.txt)" in got["message"], got


def test_over_ssh_the_reload_of_the_configured_folder_leaves_the_hooks_their_time(
    regula, hermes, monkeypatch, ssh_shell
):
    stands = denying(Path(hermes.moved))
    (stands / "CLAUDE.md").write_text("TERM-DOC\n")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, hermes.start, stands)
    now = simulated_clock(regula, monkeypatch)

    def slow(command, *args, **kwargs):
        if hermes.start in command:
            now[0] += kwargs["timeout"]
        return mock.DEFAULT

    ops._exec.side_effect = slow
    got = turn(regula, task)
    assert got and "TERM-DOC" in got["context"], got
    assert 1000 < now[0] <= 1000 + 25 - 10, now  # _DEADLINE - _HOOK_SPARE, written out


def bash_ruled(hermes, monkeypatch, ssh_shell, kind, by_link=False):
    """HOME/conf has a `kind` Bash rule and is terminal.cwd; the terminal stands in another repository."""
    home = Path(os.environ["HOME"])
    conf = home / "conf"
    (conf / ".claude").mkdir(parents=True)
    (conf / "sub").mkdir()
    rules = {"permissions": {kind: ["Bash(make deploy)"]}}
    (conf / ".claude" / "settings.json").write_text(json.dumps(rules))
    subprocess.run(["git", "init", "-q", str(conf)], check=True)
    (home / "plain").mkdir()
    (home / "to-conf").symlink_to(conf)
    (home / "to-sub").symlink_to(conf / "sub")
    term = denying(Path(hermes.moved), "Read(./unrelated)")
    configured = home / "to-conf" if by_link else conf
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, term)
    return home, conf, term, ops, task


def judged_action(regula, task, command, workdir):  # never run
    got = pre(regula, "terminal", {"command": command, "workdir": str(workdir)}, task)
    assert got is None or "Bash(make deploy)" in got["message"], got
    return got and got["action"]


RULE_ACTIONS = [("deny", "block"), ("ask", "approve")]


@pytest.mark.parametrize("kind, action", RULE_ACTIONS)
@pytest.mark.parametrize(
    "named", ["link", "link-to-sub", "double-slash", "trailing-space", "tilde", "cd-in"]
)
def test_over_ssh_a_configured_bash_rule_holds_however_the_workdir_names_the_folder(
    regula, hermes, monkeypatch, ssh_shell, named, kind, action
):
    home, conf, term, _, task = bash_ruled(hermes, monkeypatch, ssh_shell, kind)
    workdir = {
        "link": home / "to-conf",
        "link-to-sub": home / "to-sub",
        "double-slash": f"/{conf}",
        "trailing-space": f"{conf} ",
        "tilde": "~/conf",
        "cd-in": term,
    }[named]
    command = f"cd {conf} && make deploy" if named == "cd-in" else "make deploy"
    assert judged_action(regula, task, command, workdir) == action


@pytest.mark.parametrize("kind, action", RULE_ACTIONS)
def test_over_ssh_a_linked_terminal_cwd_keeps_its_bash_rule_for_the_same_workdir(
    regula, hermes, monkeypatch, ssh_shell, kind, action
):
    home, _, _, _, task = bash_ruled(hermes, monkeypatch, ssh_shell, kind, by_link=True)
    assert judged_action(regula, task, "make deploy", home / "to-conf") == action


@pytest.mark.parametrize("kind", ["deny", "ask"])
@pytest.mark.parametrize("named", ["term", "tilde-plain"])
def test_over_ssh_a_configured_bash_rule_does_not_follow_a_workdir_outside(
    regula, hermes, monkeypatch, ssh_shell, named, kind
):
    _, _, term, _, task = bash_ruled(hermes, monkeypatch, ssh_shell, kind)
    workdir = term if named == "term" else "~/plain"
    assert judged_action(regula, task, "make deploy", workdir) is None


@pytest.mark.parametrize("kind, action", RULE_ACTIONS)
@pytest.mark.parametrize("code", [124, 255, "raises"])
def test_over_ssh_a_lost_workdir_query_judges_the_bash_rule_by_the_text(
    regula, hermes, monkeypatch, ssh_shell, code, kind, action
):
    _, conf, term, ops, task = bash_ruled(hermes, monkeypatch, ssh_shell, kind)
    lost = []

    def lose(command, *args, **kwargs):
        if any(f"(cd {d} && pwd -P" in command for d in (conf / "sub", term)):
            lost.append(command)
            if code == "raises":
                raise TimeoutError("no answer")
            return mock.Mock(exit_code=code, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    assert judged_action(regula, task, "make deploy", conf / "sub") == action
    assert judged_action(regula, task, "make deploy", term) is None
    assert len(lost) >= 2


@pytest.mark.parametrize(
    "data, why", [("make deploy", "Bash(make deploy)"), ("git commit -m x", "commit blocked")]
)
def test_over_ssh_a_stray_workdir_does_not_free_input_to_a_process(
    regula, hermes, monkeypatch, ssh_shell, data, why
):
    configured = unbooked(Path(hermes.start))
    rules = {"permissions": {"deny": ["Bash(make deploy)"]}}
    (configured / ".claude" / "settings.json").write_text(json.dumps(rules))
    term = denying(Path(hermes.moved) / "clean")
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, term)
    args = {"action": "submit", "session_id": "x", "data": data, "workdir": str(term)}
    got = pre(regula, "process_manage", args, task)  # judged only, never sent
    assert got and got["action"] == "block" and why in got["message"], got


def hooks_repo(folder, event, command, matcher=""):
    group = {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}
    (folder / ".claude").mkdir(parents=True, exist_ok=True)
    settings = {"hooks": {event: [group]}}
    (folder / ".claude" / "settings.json").write_text(json.dumps(settings))
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return folder


def two_hooked(
    regula, hermes, monkeypatch, ssh_shell, event, in_configured, in_terminal, matcher=""
):
    """A trusted `event` hook in terminal.cwd and another where the terminal stands."""
    configured = hooks_repo(Path(hermes.start), event, in_configured, matcher)
    stands = hooks_repo(Path(hermes.moved), event, in_terminal)
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    trust_loaded(regula, task, configured, stands)
    return configured, stands, ops, task


def runs_hook(command, folder):
    return f"CLAUDE_PROJECT_DIR={folder} " in command


def test_over_ssh_a_changed_script_drops_every_cached_folder_of_its_repository(
    regula, hermes, monkeypatch, ssh_shell
):
    repo = hooks_repo(Path(hermes.start), "PreToolUse", "sh hook.sh")
    (repo / "hook.sh").write_text("true\n")
    (repo / "sub").mkdir()
    git(repo, "add", "-A")
    env, _ = ssh_shell(repo / "sub")
    monkeypatch.setenv("TERMINAL_CWD", str(repo))
    task = f"pinned-{hermes.tag}"
    trust_loaded(regula, task, repo, repo / "sub")
    assert pre(regula, "terminal", {"command": "ls"}, task) is None
    (repo / "hook.sh").write_text("true # changed\n")
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert got and "script changed since trust" in got["message"], got
    env.cwd = hermes.moved
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert got is None, got


@pytest.mark.parametrize(
    "event, fire",
    [
        (
            "PostToolUse",
            lambda r, t: r.post_tool_call(tool_name="terminal", args={}, task_id=t, session_id="s"),
        ),
        ("Stop", lambda r, t: r.post_llm_call(session_id="s", task_id=t)),
        ("SessionEnd", lambda r, t: r.on_session_finalize(session_id="s", task_id=t)),
    ],
)
def test_over_ssh_both_repositories_share_one_budget_after_the_call(
    regula, hermes, monkeypatch, ssh_shell, event, fire
):
    configured, stands, ops, task = two_hooked(
        regula, hermes, monkeypatch, ssh_shell, event, "true", "true"
    )
    now = simulated_clock(regula, monkeypatch)
    given = []

    def slow(command, *args, **kwargs):
        if "CLAUDE_PROJECT_DIR=" in command:
            given.append(kwargs["timeout"])
            now[0] += 5
        return mock.DEFAULT

    ops._exec.side_effect = slow
    fire(regula, task)
    budget = regula.hooks.BUDGET
    assert given == [budget + 1, budget - 5 + 1]  # the runner adds one second to each


def hook_times(regula, monkeypatch, ops, configured, stands, terminal_ends, configured_does=None):
    """The terminal's hook ends `terminal_ends` s into the call; the configured one then runs or is lost."""
    now = simulated_clock(regula, monkeypatch)
    ran = []

    def timed(command, *args, **kwargs):
        if runs_hook(command, stands):
            ran.append("terminal")
            now[0] = 1000 + terminal_ends
            if configured_does == "terminal-lost":
                raise TimeoutError("no answer")
        elif runs_hook(command, configured):
            ran.append("configured")
            if configured_does in ("lost-late", "deny-late"):
                now[0] = 1025.0
            if configured_does in ("lost-late", "lost-early"):
                raise TimeoutError("no answer")
        return mock.DEFAULT

    ops._exec.side_effect = timed
    return ran


DENY = "echo '%s'" % json.dumps(
    {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no"}}
)


@pytest.mark.parametrize("matcher", ["", "(Edit|Write)"])
@pytest.mark.parametrize(
    "terminal_ends, does, runs",
    [
        (24.5, None, ["terminal"]),
        (23.5, "lost-late", ["terminal", "configured"]),
        (1, "lost-early", ["terminal", "configured"]),
    ],
)
def test_over_ssh_a_configured_hook_without_an_answer_leaves_the_terminals_answer(
    regula, hermes, monkeypatch, ssh_shell, terminal_ends, does, runs, matcher
):
    configured, stands, ops, task = two_hooked(
        regula, hermes, monkeypatch, ssh_shell, "PreToolUse", DENY, "true", matcher
    )
    ran = hook_times(regula, monkeypatch, ops, configured, stands, terminal_ends, does)
    got = pre(regula, "write_file", {"path": "n.txt", "content": "x"}, task)
    assert ran == runs
    assert got is None, got


@pytest.mark.parametrize(
    "in_terminal, terminal_ends, does, why",
    [
        ("true", 23.5, "deny-late", "denied: no"),
        ("true", 25, "terminal-lost", "could not run"),
    ],
    ids=["configured-denies-late", "terminal-unanswered"],
)
def test_over_ssh_a_hook_refusal_stands_and_carries_no_internal_key(
    regula, hermes, monkeypatch, ssh_shell, in_terminal, terminal_ends, does, why
):
    configured, stands, ops, task = two_hooked(
        regula, hermes, monkeypatch, ssh_shell, "PreToolUse", DENY, in_terminal
    )
    hook_times(regula, monkeypatch, ops, configured, stands, terminal_ends, does)
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert got and why in got["message"], got
    assert set(got) == {"action", "message"}, got


def test_over_ssh_a_changed_configured_script_refuses_with_no_time_left(
    regula, hermes, monkeypatch, ssh_shell
):
    configured = hooks_repo(Path(hermes.start), "PreToolUse", "sh hook.sh")
    (configured / "hook.sh").write_text("true\n")
    git(configured, "add", "-A")
    stands = hooks_repo(Path(hermes.moved), "PreToolUse", "true")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    trust_loaded(regula, task, configured, stands)
    (configured / "hook.sh").write_text("true # changed\n")
    ran = hook_times(regula, monkeypatch, ops, configured, stands, 23.5, "deny-late")
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert ran == ["terminal", "configured"]
    assert got and "script changed since trust" in got["message"], got
    assert set(got) == {"action", "message"}, got


def test_over_ssh_each_repositorys_hook_runs_for_its_own_folder_terminal_first(
    regula, hermes, monkeypatch, ssh_shell
):
    show = 'pwd; cat | grep -o \'"cwd": "[^"]*"\''
    configured, stands, _, task = two_hooked(
        regula, hermes, monkeypatch, ssh_shell, "PostToolUse", show, show
    )
    made, real = [], regula._runner
    monkeypatch.setattr(regula, "_runner", lambda t, at: made.append(at) or real(t, at))
    got = regula._fire("PostToolUse", task, "s", tool_name="Bash", tool_input={})
    expected = [f'{at}\n"cwd": "{at}"' for at in (stands, configured)]
    assert got == {"context": "\n".join(expected)}
    # over ssh both runners start in `/`, so only the call shows which folder each was made for
    assert made[-2:] == [str(stands), str(configured)], made


@pytest.mark.parametrize(
    "command, action, why",
    [
        ("make ship; ls many/*", "approve", "Bash(make ship)"),
        ("echo x > {conf}/.claude/settings.json; ls many/*", "approve", "rule files"),
        ("ls many/*; cat {conf}/secret.txt", "block", "Read(./secret.txt)"),
        ("ls *.md", None, None),
    ],
    ids=["ask-rule", "rule-file", "denied-file", "glob-alone"],
)
def test_over_ssh_a_glob_lost_in_the_configured_folder_keeps_its_other_rules(
    regula, hermes, monkeypatch, ssh_shell, command, action, why
):
    conf = denying(Path(hermes.start))
    rules = {"permissions": {"deny": ["Read(./secret.txt)"], "ask": ["Bash(make ship)"]}}
    (conf / ".claude" / "settings.json").write_text(json.dumps(rules))
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, hermes.moved)
    lost = []

    def lose(sent, *args, **kwargs):
        if sent.endswith((f"{conf} 'many/*'", f"{conf} '*.md'")):
            lost.append(sent)
            return mock.Mock(exit_code=124, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    got = pre(regula, "terminal", {"command": command.format(conf=conf)}, task)  # never run
    assert lost
    if action is None:
        assert got is None, got
    else:
        assert got and got["action"] == action, got
        assert why in got.get("rule_key", got["message"]), got


def costs(ops, now, seconds):
    """Every trip takes `seconds(command)`; one allowed less than that ends in 124 when its time is up."""

    def trip(command, *args, **kwargs):
        need, given = seconds(command), kwargs["timeout"]
        now[0] += min(need, given)
        return mock.Mock(exit_code=124, stdout="") if need > given else mock.DEFAULT

    ops._exec.side_effect = trip


@pytest.mark.parametrize(
    "every, configured_only", [(4, 0), (5, 0), (6, 0), (8, 0), (0, 8)], ids="4 5 6 8 conf".split()
)
def test_over_ssh_a_slow_host_does_not_hide_a_rule_added_where_the_terminal_stands(
    regula, hermes, monkeypatch, ssh_shell, every, configured_only
):
    configured = Path(hermes.start)
    subprocess.run(["git", "init", "-q", str(configured)], check=True)
    stands = denying(Path(hermes.moved), "Read(./other.txt)")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    now = simulated_clock(regula, monkeypatch)
    turn(regula, task)
    assert str(stands) in regula._CACHE
    assert pre(regula, "read_file", {"path": "secret.txt"}, task) is None
    rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
    (stands / ".claude" / "settings.json").write_text(json.dumps(rules))
    costs(ops, now, lambda c: max(every, configured_only if str(configured) in c else 0))
    for number in (2, 3, 4):
        turn(regula, task)
        for tool, args in SECRET_CALLS[:2]:
            got = pre(regula, tool, args, task)
            assert got and "Read(./secret.txt)" in got["message"], (number, tool, got)


@pytest.mark.parametrize("back", [True, False], ids=["host-back", "still-silent"])
def test_over_ssh_after_a_failed_reload_the_next_call_loads_again_or_refuses(
    regula, hermes, monkeypatch, ssh_shell, back
):
    stands = denying(Path(hermes.moved), "Read(./other.txt)")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, hermes.start, stands)
    turn(regula, task)
    rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
    (stands / ".claude" / "settings.json").write_text(json.dumps(rules))
    lost = []

    def lose(command, *args, **kwargs):
        if str(stands) in command:
            lost.append(command)
            return mock.Mock(exit_code=255, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    turn(regula, task)
    assert lost
    harmless = {"path": "harmless.txt"}
    if back:
        ops._exec.side_effect = None
        got = pre(regula, "read_file", harmless, task)
        assert got is None, got
        got = pre(regula, "read_file", {"path": "secret.txt"}, task)
        assert got and "Read(./secret.txt)" in got["message"], got
    else:
        got = pre(regula, "read_file", harmless, task)
        assert got and "could not be loaded" in got["message"], got


def configured_hook_apart(hermes, monkeypatch, ssh_shell, command, term):
    """terminal.cwd has a PreToolUse hook; the terminal stands in a folder with none."""
    configured = hooks_repo(Path(hermes.start), "PreToolUse", command)
    stands = Path(hermes.moved)
    if term == "repository":
        subprocess.run(["git", "init", "-q", str(stands)], check=True)
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    return configured, ops, task


TERMS = ["plain", "repository"]


@pytest.mark.parametrize("term", TERMS)
@pytest.mark.parametrize("how", ["raises", "exit 124"])
def test_over_ssh_a_silent_configured_hook_refuses_nothing_without_terminal_hooks(
    regula, hermes, monkeypatch, ssh_shell, how, term
):
    command = "true" if how == "raises" else how
    configured, ops, task = configured_hook_apart(hermes, monkeypatch, ssh_shell, command, term)
    trust_loaded(regula, task, configured)
    ran = []

    def lose(sent, *args, **kwargs):
        if runs_hook(sent, configured):
            ran.append(sent)
            if how == "raises":
                raise TimeoutError("no answer")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert ran
    assert got is None, got


@pytest.mark.parametrize("term", TERMS)
@pytest.mark.parametrize(
    "command, why",
    [(DENY, "denied: no"), ("echo nope >&2; exit 2", "blocked: nope")],
    ids=["deny", "exit-2"],
)
def test_over_ssh_a_configured_hook_that_refuses_holds_without_terminal_hooks(
    regula, hermes, monkeypatch, ssh_shell, command, why, term
):
    configured, _, task = configured_hook_apart(hermes, monkeypatch, ssh_shell, command, term)
    trust_loaded(regula, task, configured)
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert got and got["action"] == "block" and why in got["message"], got


@pytest.mark.parametrize("term", TERMS)
def test_over_ssh_a_changed_configured_script_refuses_without_terminal_hooks(
    regula, hermes, monkeypatch, ssh_shell, term
):
    configured, _, task = configured_hook_apart(hermes, monkeypatch, ssh_shell, "sh hook.sh", term)
    (configured / "hook.sh").write_text("true\n")
    git(configured, "add", "-A")
    trust_loaded(regula, task, configured)
    (configured / "hook.sh").write_text("true # changed\n")
    got = pre(regula, "terminal", {"command": "ls"}, task)
    assert got and "script changed since trust" in got["message"], got


@pytest.mark.parametrize("session", ["recorded", "local"])
def test_a_silent_hook_of_the_sessions_own_folder_still_refuses(
    regula, hermes, monkeypatch, ssh_shell, session
):
    configured = hooks_repo(Path(hermes.start), "PreToolUse", "exit 124")
    monkeypatch.setenv("TERMINAL_CWD", str(configured))
    task = f"own-{hermes.tag}"
    if session == "recorded":
        ssh_shell(hermes.moved)
        hermes.tt.record_session_cwd(task, str(configured))
    trust_loaded(regula, task, configured)
    got = pre(regula, "terminal", {"command": "ls"}, task)
    hermes.tt.clear_session_cwd(task)
    assert got and "timed out" in got["message"], got
    assert set(got) == {"action", "message"}, got


def stale_apart(hermes, monkeypatch, ssh_shell):
    """The terminal stands in terminal.cwd itself."""
    folder = denying(Path(hermes.start), "Read(./other.txt)")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, folder, folder)
    return folder, ops, task


def add_secret_deny(folder):
    rules = {"permissions": {"deny": ["Read(./other.txt)", "Read(./secret.txt)"]}}
    (folder / ".claude" / "settings.json").write_text(json.dumps(rules))


def lose_folder(ops, folder):
    lost = []

    def lose(command, *args, **kwargs):
        if str(folder) in command:
            lost.append(command)
            return mock.Mock(exit_code=255, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    return lost


def refused_unloaded(regula, task):
    for tool, args in (*SECRET_CALLS[:2], ("read_file", {"path": "harmless.txt"})):
        got = pre(regula, tool, args, task)
        assert got and "could not be loaded" in got["message"], (tool, args, got)


def rules_back(regula, task):
    for tool, args in SECRET_CALLS[:2]:
        got = pre(regula, tool, args, task)
        assert got and "Read(./secret.txt)" in got["message"], (tool, got)
        assert "could not be loaded" not in got["message"], got
    got = pre(regula, "read_file", {"path": "harmless.txt"}, task)
    assert got is None, got


def test_over_ssh_a_failed_reload_of_the_configured_folder_the_terminal_stands_in_refuses(
    regula, hermes, monkeypatch, ssh_shell, caplog
):
    folder, ops, task = stale_apart(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    add_secret_deny(folder)
    lost = lose_folder(ops, folder)
    caplog.set_level(logging.DEBUG)
    assert turn(regula, task) is None
    assert lost
    # the load's own failure is what gets logged, not one that follows from swallowing it
    assert "context skipped" in caplog.text
    assert "local variable" not in caplog.text
    refused_unloaded(regula, task)
    ops._exec.side_effect = None
    rules_back(regula, task)


def test_over_ssh_a_slow_host_does_not_keep_the_old_rules_of_the_configured_folder(
    regula, hermes, monkeypatch, ssh_shell
):
    folder, ops, task = stale_apart(hermes, monkeypatch, ssh_shell)
    now = simulated_clock(regula, monkeypatch)
    turn(regula, task)
    add_secret_deny(folder)
    costs(ops, now, lambda command: 20)
    for _ in (1, 2):
        turn(regula, task)
        refused_unloaded(regula, task)
    ops._exec.side_effect = None
    now[0] += regula._FAIL_TTL + 1  # past any cached failure
    rules_back(regula, task)


@pytest.mark.parametrize("session", ["recorded", "local"])
def test_a_failed_reload_of_the_sessions_own_folder_keeps_the_cached_rules(
    regula, hermes, monkeypatch, ssh_shell, session
):
    folder, ops, task = stale_apart(hermes, monkeypatch, ssh_shell)
    if session == "recorded":
        hermes.tt.record_session_cwd(task, str(folder))
    else:
        monkeypatch.setenv("TERMINAL_ENV", "local")
    turn(regula, task)
    add_secret_deny(folder)
    lost = []

    def silent(command, timeout):  # a local terminal does not go through ops._exec
        lost.append(command)
        return 255, ""

    monkeypatch.setattr(regula, "_runner", lambda task_id, cwd: silent)
    assert turn(regula, task) is None
    got = [
        pre(regula, "read_file", {"path": name}, task)
        for name in ("other.txt", "secret.txt", "harmless.txt")
    ]
    hermes.tt.clear_session_cwd(task)
    assert lost
    assert got[0] and "Read(./other.txt)" in got[0]["message"], got
    assert got[1:] == [None, None]


def test_over_ssh_a_failed_configured_load_does_not_mark_another_terminal_folder(
    regula, hermes, monkeypatch, ssh_shell
):
    configured = denying(Path(hermes.start))
    stands = denying(Path(hermes.moved), "Read(./other.txt)")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, configured, stands)
    turn(regula, task)
    lost, silent = [configured], []

    def lose(command, *args, **kwargs):
        for d in lost:
            # the folder's own resolution still answers; only its rules are lost
            if str(d) in command and f"(cd {d} && pwd -P" not in command:
                silent.append(d)
                return mock.Mock(exit_code=255, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    assert turn(regula, task) is None  # configured is lost, the terminal's folder answers
    assert set(silent) == {configured}
    lost.append(stands)
    got = pre(regula, "read_file", {"path": "harmless.txt"}, task)
    assert got is None, got


def decides(decision, reason):
    out = {"permissionDecision": decision, "permissionDecisionReason": reason}
    return "echo '%s'" % json.dumps({"hookSpecificOutput": out})


HOOKS = {
    "deny": DENY,
    "exit-2": "echo nope >&2; exit 2",
    "ask": decides("ask", "sure?"),
    "allow": "true",
    "changed": "sh hook.sh",
}
SILENCES = ["exit 124", "raises"]
NO_ANSWER = {"exit 124": "timed out", "raises": "could not run"}


def hook_mark(folder, number):
    return f": {folder.name}-{number};"


def hook_list(folder, kinds, silence):
    """A repository whose PreToolUse hooks run in the order of `kinds`."""
    silent = "exit 124" if silence == "exit 124" else "true"
    commands = [f"{hook_mark(folder, i)} {HOOKS.get(k, silent)}" for i, k in enumerate(kinds)]
    group = {"hooks": [{"type": "command", "command": c} for c in commands]}
    (folder / ".claude").mkdir(parents=True)
    settings = {"hooks": {"PreToolUse": [group]}}
    (folder / ".claude" / "settings.json").write_text(json.dumps(settings))
    (folder / "hook.sh").write_text("true\n")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    git(folder, "add", "-A")
    return folder


def hooked_apart(regula, hermes, monkeypatch, ssh_shell, silence, configured=(), terminal=()):
    """The verdict of one call, with hooks of these kinds in terminal.cwd and where the terminal stands."""
    conf, term = Path(hermes.start), Path(hermes.moved)
    given = [(d, kinds) for d, kinds in ((conf, configured), (term, terminal)) if kinds]
    repos = [hook_list(d, kinds, silence) for d, kinds in given]
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, term)
    trust_loaded(regula, task, *repos)
    for repo in repos:
        (repo / "hook.sh").write_text("true # changed\n")
    marks = {hook_mark(d, i): k for d, kinds in given for i, k in enumerate(kinds)}
    ran = []

    def answer(command, *args, **kwargs):
        for mark, kind in marks.items():
            if mark in command:
                ran.append(mark)
                if kind == "silent" and silence == "raises":
                    raise TimeoutError("no answer")
        return mock.DEFAULT

    ops._exec.side_effect = answer
    got = pre(regula, "terminal", {"command": "ls"}, task)  # never run
    assert sorted(ran) == sorted(marks)
    return got


def verdict_is(got, action, why):
    if action is None:
        assert got is None, got
        return
    assert got and got["action"] == action and why in got["message"], got
    # no internal key of the hook runner reaches Hermes
    assert set(got) == {"action", "message"} | ({"rule_key"} if action == "approve" else set()), got


@pytest.mark.parametrize("silence", SILENCES)
@pytest.mark.parametrize(
    "kinds, action, why",
    [
        (("silent", "deny"), "block", "denied: no"),
        (("silent", "exit-2"), "block", "blocked: nope"),
        (("ask", "silent"), "approve", "sure?"),
        (("silent", "ask"), "approve", "sure?"),
        (("silent", "allow"), None, None),
        (("silent", "changed"), "block", "script changed since trust"),
    ],
    ids=["then-deny", "then-exit-2", "ask-first", "then-ask", "then-allow", "then-changed"],
)
def test_over_ssh_a_silent_configured_hook_does_not_hide_the_next_one(
    regula, hermes, monkeypatch, ssh_shell, silence, kinds, action, why
):
    got = hooked_apart(regula, hermes, monkeypatch, ssh_shell, silence, configured=kinds)
    verdict_is(got, action, why)


@pytest.mark.parametrize("silence", SILENCES)
@pytest.mark.parametrize(
    "kinds, why",
    [
        (("silent", "deny"), "denied: no"),
        (("silent", "exit-2"), "blocked: nope"),
        (("ask", "silent"), None),
        (("silent", "ask"), None),
        (("silent", "allow"), None),
        (("silent", "changed"), "script changed since trust"),
    ],
    ids=["then-deny", "then-exit-2", "ask-first", "then-ask", "then-allow", "then-changed"],
)
def test_over_ssh_a_silent_hook_where_the_terminal_stands_always_refuses(
    regula, hermes, monkeypatch, ssh_shell, silence, kinds, why
):
    got = hooked_apart(regula, hermes, monkeypatch, ssh_shell, silence, terminal=kinds)
    verdict_is(got, "block", why or NO_ANSWER[silence])


@pytest.mark.parametrize("silence", SILENCES)
@pytest.mark.parametrize("configured", [("ask", "silent"), ("silent", "ask")], ids="-".join)
def test_over_ssh_the_terminals_ask_beats_the_one_kept_from_a_silent_configured_run(
    regula, hermes, monkeypatch, ssh_shell, silence, configured
):
    got = hooked_apart(regula, hermes, monkeypatch, ssh_shell, silence, configured, ("ask",))
    verdict_is(got, "approve", "sure?")
    terminal = regula.hooks.items(regula._CACHE[hermes.moved][1])[0]["id"]
    assert got["rule_key"] == f"regula:hook:{terminal}", got


@pytest.mark.parametrize("silence", SILENCES)
@pytest.mark.parametrize("first", ["silent", "allow"])
@pytest.mark.parametrize("where", ["configured", "terminal"])
def test_over_ssh_a_first_hook_that_uses_the_time_leaves_the_others_unrun(
    regula, hermes, monkeypatch, ssh_shell, where, first, silence
):
    conf, term = Path(hermes.start), Path(hermes.moved)
    folder = hook_list(conf if where == "configured" else term, (first, "deny", "deny"), silence)
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, term)
    trust_loaded(regula, task, folder)
    now = simulated_clock(regula, monkeypatch)
    ran = []

    def slow(command, *args, **kwargs):
        if runs_hook(command, folder):
            ran.append(command)
            now[0] += kwargs["timeout"] - 1  # the runner adds a second to the hook's own limit
            if first == "silent" and silence == "raises":
                raise TimeoutError("no answer")
        return mock.DEFAULT

    ops._exec.side_effect = slow
    got = pre(regula, "terminal", {"command": "ls"}, task)  # never run
    assert len(ran) == 1
    assert now[0] - 1000 <= regula._DEADLINE, now
    if where == "configured":
        assert got is None, got
    else:
        why = NO_ANSWER[silence] if first == "silent" else "skipped, time budget used"
        verdict_is(got, "block", why)


def elsewhere(hermes, monkeypatch, ssh_shell):
    """terminal.cwd is a repository with rules; the shared terminal stands in another one."""
    conf = denying(Path(hermes.start), "Read(./other.txt)")
    term = Path(hermes.moved)
    subprocess.run(["git", "init", "-q", str(term)], check=True)
    monkeypatch.setenv("TERMINAL_CWD", str(conf))
    env, ops = ssh_shell(term)
    return conf, env, ops, f"second-{hermes.tag}"


def cd(hermes, env, folder, task, record=False):
    env.execute(f"cd {folder}")
    assert env.cwd == str(folder)
    if record:
        hermes.tt.record_session_cwd(task, env.cwd)


def reads_of(regula, monkeypatch, folder):
    """How many times the rules of `folder` have been read since this call."""
    spy = mock.Mock(wraps=regula.project.load)
    monkeypatch.setattr(regula.project, "load", spy)
    return lambda: sum(call.args[1] == str(folder) for call in spy.call_args_list)


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "recorded"])
@pytest.mark.parametrize("lost", ["nothing", "the-rules", "every-command"])
def test_over_ssh_a_cd_into_the_configured_folder_reads_its_rules_again(
    regula, hermes, monkeypatch, ssh_shell, lost, record
):
    conf, env, ops, task = elsewhere(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    assert cached(regula, conf)
    add_secret_deny(conf)
    if lost != "nothing":
        silent = []

        def lose(command, *args, **kwargs):
            resolves = f"(cd {conf} && pwd -P" in command
            if str(conf) in command and (lost == "every-command" or not resolves):
                silent.append(command)
                return mock.Mock(exit_code=255, stdout="")
            return mock.DEFAULT

        ops._exec.side_effect = lose
        turn(regula, task)  # the reload at the start of the turn gets no answer
        assert silent
        ops._exec.side_effect = None
    cd(hermes, env, conf, task, record)
    try:
        rules_back(regula, task)
    finally:
        hermes.tt.clear_session_cwd(task)


def test_over_ssh_rules_first_read_by_a_call_are_read_again_after_a_cd(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    assert pre(regula, "read_file", {"path": "harmless.txt"}, task) is None
    assert cached(regula, conf)
    add_secret_deny(conf)
    cd(hermes, env, conf, task)
    rules_back(regula, task)


def test_over_ssh_the_configured_folder_is_read_again_only_once_after_a_cd(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    cd(hermes, env, conf, task)
    reads = reads_of(regula, monkeypatch, conf)
    for _ in (1, 2):
        assert pre(regula, "read_file", {"path": "harmless.txt"}, task) is None
        assert reads() == 1


def test_over_ssh_a_failed_read_after_a_cd_refuses_until_the_host_is_back(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, ops, task = elsewhere(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    add_secret_deny(conf)
    cd(hermes, env, conf, task)
    lost = lose_folder(ops, conf)
    refused_unloaded(regula, task)
    assert lost
    ops._exec.side_effect = None
    rules_back(regula, task)


@pytest.mark.parametrize("first", ["turn", "call"])
def test_over_ssh_calls_from_outside_do_not_read_the_configured_folder_again(
    regula, hermes, monkeypatch, ssh_shell, first
):
    conf, _, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    reads = reads_of(regula, monkeypatch, conf)
    if first == "turn":
        turn(regula, task)
    for _ in (1, 2, 3):
        assert pre(regula, "read_file", {"path": "harmless.txt"}, task) is None
    assert reads() == 1


@pytest.mark.parametrize("turn_outside", [False, True], ids=["same-turn", "turn-outside"])
def test_over_ssh_a_terminal_back_in_the_configured_folder_keeps_the_cache(
    regula, hermes, monkeypatch, ssh_shell, turn_outside
):
    # today's behaviour, as on main: a folder first cached with the terminal in it is not marked
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    term = env.cwd
    cd(hermes, env, conf, task)
    turn(regula, task)
    cd(hermes, env, term, task)
    if turn_outside:
        turn(regula, task)
    assert pre(regula, "read_file", {"path": "harmless.txt"}, task) is None
    add_secret_deny(conf)
    cd(hermes, env, conf, task)
    reads = reads_of(regula, monkeypatch, conf)
    assert pre(regula, "read_file", {"path": "secret.txt"}, task) is None
    assert reads() == 0


def test_over_ssh_a_turn_with_the_same_stamp_forgets_a_lost_reload(
    regula, hermes, monkeypatch, ssh_shell
):
    folder, ops, task = stale_apart(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    lost = lose_folder(ops, folder)
    turn(regula, task)
    assert lost
    refused_unloaded(regula, task)
    ops._exec.side_effect = None
    turn(regula, task)  # nothing changed, so the cache is kept
    lose_folder(ops, folder)
    got = pre(regula, "read_file", {"path": "harmless.txt"}, task)
    assert got is None, got


@pytest.mark.parametrize("session", ["recorded", "local"])
def test_a_session_with_its_own_folder_reads_its_rules_no_more_than_before(
    regula, hermes, monkeypatch, ssh_shell, session
):
    folder, _, task = stale_apart(hermes, monkeypatch, ssh_shell)
    if session == "recorded":
        hermes.tt.record_session_cwd(task, str(folder))
    else:
        monkeypatch.setenv("TERMINAL_ENV", "local")
    reads, stamps, real = reads_of(regula, monkeypatch, folder), [], regula._runner

    def runner(task_id, cwd):
        run = real(task_id, cwd)

        def seen(command, timeout):
            if command.endswith("| sort | cksum"):
                stamps.append(command)
            return run(command, timeout)

        return seen

    monkeypatch.setattr(regula, "_runner", runner)
    try:
        for _ in (1, 2):
            turn(regula, task)
            for name in ("harmless.txt", "harmless.txt"):
                assert pre(regula, "read_file", {"path": name}, task) is None
        assert (reads(), len(stamps)) == (1, 2)
    finally:
        hermes.tt.clear_session_cwd(task)


def linked_conf(folder, how):
    """A repository whose rules file is a link to another file inside it."""
    (folder / "cfg").mkdir()
    (folder / "cfg" / "settings.json").write_text("{}")
    (folder / "cfg" / "ignore").write_text("nothing\n")
    if how == "settings":
        (folder / ".claude").mkdir()
        (folder / ".claude" / "settings.json").symlink_to("../cfg/settings.json")
    elif how == "agent-dir":
        (folder / ".claude").symlink_to("cfg")
    else:
        (folder / ".claudeignore").symlink_to("cfg/ignore")
    (folder / "secret.txt").write_text("TOP-SECRET\n")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return folder


def add_linked_deny(folder, how):
    """Deny secret.txt where the link of `linked_conf` points."""
    if how == "claudeignore":
        (folder / "cfg" / "ignore").write_text("secret.txt\n")
    else:
        rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
        (folder / "cfg" / "settings.json").write_text(json.dumps(rules))


def apart_from(hermes, monkeypatch, ssh_shell, conf):
    """`elsewhere` for a configured folder the test built."""
    term = Path(hermes.moved)
    subprocess.run(["git", "init", "-q", str(term)], check=True)
    monkeypatch.setenv("TERMINAL_CWD", str(conf))
    env, ops = ssh_shell(term)
    return env, ops, f"second-{hermes.tag}"


def secret_refused(regula, task):
    for tool, args in SECRET_CALLS[:2]:
        got = pre(regula, tool, args, task)
        assert got and got["message"].startswith("Blocked by project rule"), (tool, got)
        assert "secret.txt" in got["message"], (tool, got)


def harmless_passes(regula, task, path="harmless.txt"):
    got = pre(regula, "read_file", {"path": str(path)}, task)
    assert got is None, got


@pytest.mark.parametrize("record", [False, True], ids=["no-record", "recorded"])
@pytest.mark.parametrize("turned", [False, True], ids=["same-turn", "next-turn"])
@pytest.mark.parametrize("how", ["settings", "agent-dir", "claudeignore"])
def test_over_ssh_a_linked_rules_file_is_read_again_after_a_cd(
    regula, hermes, monkeypatch, ssh_shell, how, turned, record
):
    conf = linked_conf(Path(hermes.start), how)
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    turn(regula, task)
    add_linked_deny(conf, how)
    cd(hermes, env, conf, task, record)
    try:
        if turned:
            turn(regula, task)
        secret_refused(regula, task)
        harmless_passes(regula, task)
    finally:
        hermes.tt.clear_session_cwd(task)


def test_over_ssh_a_rule_removed_and_restored_while_outside_holds_after_a_cd(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    term = env.cwd
    add_secret_deny(conf)
    cd(hermes, env, conf, task)
    turn(regula, task)
    cd(hermes, env, term, task)
    (conf / ".claude" / "settings.json").write_text("{}")
    turn(regula, task)
    add_secret_deny(conf)
    cd(hermes, env, conf, task)
    secret_refused(regula, task)
    harmless_passes(regula, task)


@pytest.mark.parametrize("slow", ["turn", "call"])
def test_over_ssh_a_slow_read_from_outside_does_not_replace_the_read_made_inside(
    regula, hermes, monkeypatch, ssh_shell, slow
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    inside = f"inside-{hermes.tag}"
    read_done, release, here = threading.Event(), threading.Event(), threading.local()
    real = regula.project.load

    def load(run, cwd, *args):
        found = real(run, cwd, *args)
        if getattr(here, "slow", False) and cwd == str(conf):
            read_done.set()
            assert release.wait(20)
        return found

    monkeypatch.setattr(regula.project, "load", load)

    def outside():
        here.slow = True
        if slow == "turn":
            turn(regula, task)
        else:
            pre(regula, "read_file", {"path": str(Path(hermes.moved) / "harmless.txt")}, task)

    thread = threading.Thread(target=outside)
    thread.start()
    try:
        assert read_done.wait(20)
        add_secret_deny(conf)  # after the outside read, before it is stored
        hermes.tt.record_session_cwd(inside, str(conf))
        secret_refused(regula, inside)
        release.set()
        thread.join(30)
        assert not thread.is_alive()
        secret_refused(regula, inside)
        harmless_passes(regula, inside)
        cd(hermes, env, conf, task)
        secret_refused(regula, task)
        harmless_passes(regula, task)
    finally:
        release.set()
        thread.join(30)
        hermes.tt.clear_session_cwd(inside)


def test_over_ssh_a_bare_tilde_terminal_does_not_count_as_inside(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    env.cwd = "~"
    turn(regula, task)
    add_secret_deny(conf)
    cd(hermes, env, conf, task)
    secret_refused(regula, task)
    harmless_passes(regula, task)


def slow_lost_read(regula, monkeypatch, ops, folder):
    """Reading `folder` takes 1.3 s and gets no answer; resolving its path still works."""
    now, lost = simulated_clock(regula, monkeypatch), []

    def lose(command, *args, **kwargs):
        if str(folder) in command and f"(cd {folder} && pwd -P" not in command:
            lost.append(command)
            now[0] += 1.3
            return mock.Mock(exit_code=255, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    return now, lost


def test_over_ssh_a_failure_read_from_outside_is_not_kept_for_calls_inside(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, ops, task = elsewhere(hermes, monkeypatch, ssh_shell)
    _, lost = slow_lost_read(regula, monkeypatch, ops, conf)
    harmless_passes(regula, task, Path(hermes.moved) / "harmless.txt")
    assert lost
    ops._exec.side_effect = None
    cd(hermes, env, conf, task)
    harmless_passes(regula, task)


def test_over_ssh_a_failure_read_from_inside_refuses_for_its_window(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, ops, task = elsewhere(hermes, monkeypatch, ssh_shell)
    cd(hermes, env, conf, task)
    now, lost = slow_lost_read(regula, monkeypatch, ops, conf)
    got = pre(regula, "read_file", {"path": "harmless.txt"}, task)
    assert got and "could not be loaded" in got["message"], got
    assert lost
    ops._exec.side_effect = None
    got = pre(regula, "read_file", {"path": "harmless.txt"}, task)
    assert got and "retry in" in got["message"], got
    now[0] += 30
    harmless_passes(regula, task)


def test_over_ssh_a_terminal_moved_between_the_reads_keeps_the_rules_where_it_stood(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    term = env.cwd
    turn(regula, task)
    add_secret_deny(conf)
    real = regula._rules

    def moved(*args, **kwargs):
        env.cwd = term  # another session's `cd`, after pre_tool_call saw the terminal in conf
        return real(*args, **kwargs)

    monkeypatch.setattr(regula, "_rules", moved)
    for tool, args in SECRET_CALLS[:2]:
        cd(hermes, env, conf, task)
        got = pre(regula, tool, args, task)
        assert got and "Read(./secret.txt)" in got["message"], (tool, got)


def test_over_ssh_a_hook_removed_while_outside_does_not_run_after_a_cd(
    regula, hermes, monkeypatch, ssh_shell
):
    conf = hooked(Path(hermes.start), "deny")
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    trust_loaded(regula, task, conf)
    turn(regula, task)
    navigate = ("browser_navigate", {"url": "x"})
    got = pre(regula, *navigate, task)
    assert got and "deny here" in got["message"], got
    (conf / ".claude" / "settings.json").write_text("{}")
    cd(hermes, env, conf, task)
    got = pre(regula, *navigate, task)
    assert got is None, got


@pytest.mark.parametrize("turned", [False, True], ids=["same-turn", "next-turn"])
def test_over_ssh_a_hook_script_changed_while_outside_is_not_refused_after_a_cd(
    regula, hermes, monkeypatch, ssh_shell, turned
):
    conf = hooks_repo(Path(hermes.start), "PreToolUse", "sh tools/h.sh")
    (conf / "tools").mkdir()
    (conf / "tools" / "h.sh").write_text("true\n")
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    trust_loaded(regula, task, conf)
    turn(regula, task)
    (conf / "tools" / "h.sh").write_text("true # new\n")
    cd(hermes, env, conf, task)
    if turned:
        turn(regula, task)
    harmless_passes(regula, task)
    harmless_passes(regula, task)


def test_over_ssh_a_file_touched_from_outside_counts_for_the_terminals_repository(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    # a relative path starts where the terminal stands
    for path in ("notes.txt", str(conf / "secret.txt")):
        regula.post_tool_call(
            tool_name="read_file",
            args={"path": path},
            task_id=task,
            session_id=task,
            status="ok",
            result="{}",
        )
    touched = {root: files for (key, root), files in regula._TOUCHED.items() if key == task}
    assert touched == {env.cwd: {"notes.txt"}}


def test_a_local_folder_keeps_its_cache_once_it_is_recorded(regula, hermes, monkeypatch):
    conf = denying(Path(hermes.start), "Read(./other.txt)")
    task = f"second-{hermes.tag}"
    turn(regula, task)
    hermes.tt.record_session_cwd(task, str(conf))
    reads = reads_of(regula, monkeypatch, conf)
    try:
        harmless_passes(regula, task)
        assert reads() == 0
    finally:
        hermes.tt.clear_session_cwd(task)


def test_over_ssh_rules_of_the_two_keys_are_compiled_once_each(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, _, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    inside = f"inside-{hermes.tag}"
    hermes.tt.record_session_cwd(inside, str(conf))
    spy = mock.Mock(wraps=regula.permissions.Rules.from_project)
    monkeypatch.setattr(regula.permissions.Rules, "from_project", spy)
    try:
        for _ in (1, 2, 3):
            harmless_passes(regula, task)
            harmless_passes(regula, inside)
        assert sum(call.args[0].root == str(conf) for call in spy.call_args_list) == 2
    finally:
        hermes.tt.clear_session_cwd(inside)


def test_over_ssh_a_configured_folder_that_raises_leaves_the_search_filter(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, _, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    term = Path(hermes.moved)
    (term / ".claude").mkdir()
    rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
    (term / ".claude" / "settings.json").write_text(json.dumps(rules))
    turn(regula, task)
    real = regula.permissions.Rules.from_project

    def broken(project):
        if project.root == str(conf):
            raise RuntimeError("configured rules cannot be read")
        return real(project)

    monkeypatch.setattr(regula.permissions.Rules, "from_project", broken)
    matches = [{"path": str(term / "secret.txt")}, {"path": str(term / "other.txt")}]
    got = regula.transform_tool_result(
        tool_name="search_files",
        args={"pattern": "TOP", "path": str(term)},
        result=json.dumps({"matches": matches}),
        task_id=task,
    )
    assert got, "nothing hidden"
    assert [m["path"] for m in json.loads(got)["matches"]] == [str(term / "other.txt")]


INVALID_SETTINGS = {
    "missing-comma": '{"permissions": {"deny": ["Read(./a)"] "ask": []}}',
    "a-list": "[]",
    "nested-too-deep": "[" * 39000,
}


def calls_in(folder):
    return (
        ("read_file", {"path": str(folder / "README.md")}),
        ("search_files", {"pattern": "x", "path": str(folder)}),
        ("terminal", {"command": "ls"}),
    )


def unloadable(regula, task, folder):
    for tool, args in calls_in(folder):
        got = pre(regula, tool, args, task)
        assert got and got["action"] == "block", (tool, got)
        assert "could not be loaded (.claude/settings.json is not" in got["message"], (tool, got)


def repo_with_settings(folder, text):
    (folder / ".claude").mkdir()
    (folder / ".claude" / "settings.json").write_text(text)
    (folder / "README.md").write_text("x\n")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return folder


@pytest.mark.parametrize("turned", [False, True], ids=["no-turn", "turn"])
@pytest.mark.parametrize("kind", INVALID_SETTINGS)
def test_over_ssh_invalid_configured_settings_refuse_only_inside_that_folder(
    regula, hermes, monkeypatch, ssh_shell, kind, turned
):
    conf = repo_with_settings(Path(hermes.start), INVALID_SETTINGS[kind])
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    term = Path(env.cwd)
    if turned:
        turn(regula, task)
    for tool, args in calls_in(term):
        assert pre(regula, tool, args, task) is None, tool
    cd(hermes, env, conf, task)
    if turned:
        turn(regula, task)
    unloadable(regula, task, conf)


@pytest.mark.parametrize("turned", [False, True], ids=["no-turn", "turn"])
@pytest.mark.parametrize("kind", INVALID_SETTINGS)
def test_over_ssh_invalid_settings_where_the_terminal_stands_refuse(
    regula, hermes, monkeypatch, ssh_shell, kind, turned
):
    term = repo_with_settings(Path(hermes.moved), INVALID_SETTINGS[kind])
    conf = denying(Path(hermes.start), "Read(./other.txt)")
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, term)
    if turned:
        turn(regula, task)
    unloadable(regula, task, term)


@pytest.mark.parametrize("source", ["settings.local.json", ".claudeignore"])
@pytest.mark.parametrize("kind", INVALID_SETTINGS)
def test_over_ssh_a_readable_deny_of_an_invalid_configured_folder_still_refuses(
    regula, hermes, monkeypatch, ssh_shell, kind, source
):
    conf = repo_with_settings(Path(hermes.start), INVALID_SETTINGS[kind])
    (conf / "secret.txt").write_text("T\n")
    if source == ".claudeignore":
        (conf / source).write_text("secret.txt\n")
    else:
        rules = {"permissions": {"deny": ["Read(./secret.txt)"]}}
        (conf / ".claude" / source).write_text(json.dumps(rules))
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    turn(regula, task)
    secret = conf / "secret.txt"
    for tool, args in (
        ("read_file", {"path": str(secret)}),
        ("terminal", {"command": f"cat {secret}"}),
    ):
        got = pre(regula, tool, args, task)
        assert got and got["message"].startswith("Blocked by project rule"), (tool, got)
    for tool, args in calls_in(Path(env.cwd)):
        assert pre(regula, tool, args, task) is None, tool


def documented(folder, mark):
    folder.mkdir(exist_ok=True)
    for name in ("CLAUDE.md", "AGENTS.md"):
        (folder / name).write_text(f"{mark}-{name}\n")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    return folder


def only_documents_of(got, here, there):
    assert got and there not in got["context"], got
    assert any(f"{here}-{n}" in got["context"] for n in ("CLAUDE.md", "AGENTS.md")), got


def test_over_ssh_the_project_documents_come_from_where_the_terminal_stands(
    regula, hermes, monkeypatch, ssh_shell
):
    conf = documented(Path(hermes.start), "CONF-DOC")
    term = documented(Path(hermes.moved), "TERM-DOC")
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    only_documents_of(turn(regula, task), "TERM-DOC", "CONF-DOC")
    cd(hermes, env, conf, task)
    only_documents_of(turn(regula, task), "CONF-DOC", "TERM-DOC")


@pytest.mark.parametrize("recorded", ["configured", "terminal"])
def test_over_ssh_the_project_documents_come_from_the_recorded_folder(
    regula, hermes, monkeypatch, ssh_shell, recorded
):
    conf = documented(Path(hermes.start), "CONF-DOC")
    term = documented(Path(hermes.moved), "TERM-DOC")
    env, _, task = apart_from(hermes, monkeypatch, ssh_shell, conf)
    folder, here, there = conf, "CONF-DOC", "TERM-DOC"
    if recorded == "terminal":
        folder, here, there = term, "TERM-DOC", "CONF-DOC"
        cd(hermes, env, conf, task)  # the shared terminal stands in the other folder
    hermes.tt.record_session_cwd(task, str(folder))
    try:
        only_documents_of(turn(regula, task), here, there)
    finally:
        hermes.tt.clear_session_cwd(task)


def test_over_ssh_the_turns_hooks_are_only_those_where_the_terminal_stands(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, term = Path(hermes.start), Path(hermes.moved)
    ran = term.parent / "ran"
    events = ("SessionStart", "UserPromptSubmit")
    for folder, who in ((conf, "CONF"), (term, "TERM")):
        (folder / ".claude").mkdir()
        hooks = {}
        for event in events:
            hook = {"type": "command", "command": f"echo {who}-{event} | tee -a {ran}"}
            hooks[event] = [{"hooks": [hook]}]
        (folder / ".claude" / "settings.json").write_text(json.dumps({"hooks": hooks}))
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, term)
    trust_loaded(regula, task, conf, term)
    got = turn(regula, task)
    assert ran.read_text().split() == [f"TERM-{e}" for e in events]
    assert all(f"TERM-{e}" in got["context"] for e in events), got
    assert "CONF-" not in got["context"], got


def test_over_ssh_a_rule_added_in_the_configured_folder_holds_from_outside_after_a_turn(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, _, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    turn(regula, task)
    secret = conf / "secret.txt"
    assert pre(regula, "read_file", {"path": str(secret)}, task) is None
    add_secret_deny(conf)
    turn(regula, task)
    for tool, args in (
        ("read_file", {"path": str(secret)}),
        ("terminal", {"command": f"cat {secret}"}),
    ):
        got = pre(regula, tool, args, task)
        assert got and "Read(./secret.txt)" in got["message"], (tool, got)


def test_over_ssh_a_failed_reload_where_the_terminal_stands_drops_the_context_and_refuses(
    regula, hermes, monkeypatch, ssh_shell
):
    conf = denying(Path(hermes.start), "Read(./unrelated)")
    (conf / "CLAUDE.md").write_text("CONF-DOC\n")
    term = denying(Path(hermes.moved), "Read(./other.txt)")
    ops, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, term)
    turn(regula, task)
    add_secret_deny(term)
    add_secret_deny(conf)  # the configured folder is read again though the other one failed
    lost = lose_folder(ops, term)
    assert turn(regula, task) is None
    assert lost
    refused_unloaded(regula, task)
    ops._exec.side_effect = None
    rules_back(regula, task)
    got = pre(regula, "read_file", {"path": str(conf / "secret.txt")}, task)
    assert got and "Read(./secret.txt)" in got["message"], got


def test_over_ssh_a_terminal_outside_a_repository_gets_no_documents_of_the_configured_one(
    regula, hermes, monkeypatch, ssh_shell
):
    conf = denying(Path(hermes.start), "Read(./other.txt)")
    (conf / "CLAUDE.md").write_text("CONF-DOC\n")
    _, task = stands_apart(hermes, monkeypatch, ssh_shell, conf, Path(hermes.moved))
    assert turn(regula, task) is None
    add_secret_deny(conf)
    assert turn(regula, task) is None
    got = pre(regula, "read_file", {"path": str(conf / "secret.txt")}, task)
    assert got and "Read(./secret.txt)" in got["message"], got


def moving(regula, monkeypatch, env, folder, moment, nth):
    """Another session's `cd` to `folder`, right after the nth `moment`: a trip to the host, or an answer
    of _stands or _abs."""
    seen = []

    def arrive(got):
        seen.append(None)
        if len(seen) == nth:
            env.cwd = str(folder)
        return got

    if moment == "trip":
        runner = regula._runner

        def patched(task_id, cwd):
            run = runner(task_id, cwd)
            return lambda command, timeout: arrive(run(command, timeout))

        monkeypatch.setattr(regula, "_runner", patched)
    else:
        name = f"_{moment}"
        real = getattr(regula, name)
        monkeypatch.setattr(regula, name, lambda *a, **k: arrive(real(*a, **k)))
    return seen


# every trip and every look each hook makes: the move must really happen in each case
MOVES = [
    (hook, moment, n)
    for hook, moment, count in (
        ("turn", "trip", 5),
        ("turn", "stands", 2),
        ("call", "trip", 3),
        ("call", "stands", 2),
    )
    for n in range(1, count + 1)
]


@pytest.mark.parametrize("hook, moment, nth", MOVES)
def test_over_ssh_a_terminal_moved_mid_hook_leaves_the_configured_folder_read_again_inside(
    regula, hermes, monkeypatch, ssh_shell, hook, moment, nth
):
    conf, env, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    with monkeypatch.context() as patch:
        seen = moving(regula, patch, env, conf, moment, nth)
        if hook == "turn":
            turn(regula, task)
        else:
            harmless_passes(regula, task)
    assert len(seen) >= nth, (moment, len(seen))
    env.cwd = str(conf)
    add_secret_deny(conf)
    secret_refused(regula, task)
    harmless_passes(regula, task)


def both_built(hermes, monkeypatch, ssh_shell, conf, term):
    """terminal.cwd and a shared terminal standing in ``term``, both already built."""
    monkeypatch.setenv("TERMINAL_CWD", str(conf))
    env, ops = ssh_shell(term)
    return env, ops, f"second-{hermes.tag}"


@pytest.mark.parametrize("moment", ["stands", "abs"])  # with rules cached it makes no trip
def test_over_ssh_a_terminal_moved_mid_hook_still_runs_both_folders_hooks(
    regula, hermes, monkeypatch, ssh_shell, moment
):
    conf = hooked(Path(hermes.start))
    term = hooked(Path(hermes.moved))
    env, _, task = both_built(hermes, monkeypatch, ssh_shell, conf, term)
    turn(regula, task)
    ran = []

    def run(event, payload, loaded, *args, **kwargs):
        ran.append((payload["cwd"], loaded.root))

    monkeypatch.setattr(regula.hooks, "run", run)
    seen = moving(regula, monkeypatch, env, conf, moment, 1)
    assert pre(regula, "browser_navigate", {"url": "x"}, task) is None
    assert seen
    assert ran == [(str(term), str(term)), (str(conf), str(conf))]


def at_home(hermes, monkeypatch, ssh_shell, where):
    """A shared terminal whose folder reads ``where``, a `~` form, in a repository there."""
    home = Path(hermes.start).parent / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = denying(home / where.removeprefix("~").lstrip("/"), "Read(./secret.txt)")
    (repo / "CLAUDE.md").write_text("HOME-DOC\n")
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, repo)
    env.cwd = where
    return repo, env, ops, task


HOMES = ["~", "~/sub"]


@pytest.mark.parametrize("tool, args", SECRET_CALLS[:2], ids=["read_file", "terminal"])
@pytest.mark.parametrize("turned", [False, True], ids=["no-turn", "turn"])
@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_a_terminal_reading_tilde_keeps_the_deny_of_that_folder(
    regula, hermes, monkeypatch, ssh_shell, where, turned, tool, args
):
    _, env, _, task = at_home(hermes, monkeypatch, ssh_shell, where)
    if turned:
        got = turn(regula, task)
        assert got and "HOME-DOC" in got["context"], got
        env.cwd = where
    got = pre(regula, tool, args, task)
    assert got and got["message"].startswith("Blocked by project rule Read(./secret.txt)"), got


def lose_home(ops):
    lost = []

    def lose(command, *args, **kwargs):
        if "cd ~" in command:
            lost.append(command)
            return mock.Mock(exit_code=255, stdout="")
        return mock.DEFAULT

    ops._exec.side_effect = lose
    return lost


@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_a_tilde_the_host_does_not_explain_refuses(
    regula, hermes, monkeypatch, ssh_shell, where
):
    _, env, ops, task = at_home(hermes, monkeypatch, ssh_shell, where)
    lost = lose_home(ops)
    assert turn(regula, task) is None
    assert lost
    for tool, args in (*SECRET_CALLS[:2], ("read_file", {"path": "harmless.txt"})):
        env.cwd = where
        got = pre(regula, tool, args, task)
        assert got and got["action"] == "block", (tool, got)
        assert "could not be loaded" in got["message"], (tool, got)
    for command in ("git commit -m x", "git push"):
        env.cwd = where
        got = regula._gate("terminal", {"command": command}, task, time.monotonic() + 25)
        assert got and got["message"].startswith(regula.gate.INFRA), (command, got)
        assert "cannot resolve session cwd" in got["message"], (command, got)


def test_over_ssh_a_turn_that_loses_a_tilde_does_not_keep_the_old_rules(
    regula, hermes, monkeypatch, ssh_shell
):
    # a bare `~` is asked once and cached, so only `~/sub` can be lost after a good turn
    repo, env, ops, task = at_home(hermes, monkeypatch, ssh_shell, "~/sub")
    turn(regula, task)
    rules = {"permissions": {"deny": ["Read(./secret.txt)", "Read(./other.txt)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    lost = lose_home(ops)
    env.cwd = "~/sub"
    assert turn(regula, task) is None
    assert lost
    ops._exec.side_effect = None
    env.cwd = "~/sub"
    got = pre(regula, "read_file", {"path": "other.txt"}, task)
    assert got and got["action"] == "block", got


@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_a_file_touched_in_a_resolved_tilde_counts_for_that_repository(
    regula, hermes, monkeypatch, ssh_shell, where
):
    repo, env, _, task = at_home(hermes, monkeypatch, ssh_shell, where)
    turn(regula, task)
    env.cwd = where
    regula.post_tool_call(
        tool_name="read_file",
        args={"path": "notes.txt"},
        task_id=task,
        session_id=task,
        status="ok",
        result="{}",
    )
    touched = {root: files for (key, root), files in regula._TOUCHED.items() if key == task}
    assert touched == {str(repo): {"notes.txt"}}


@pytest.mark.parametrize("owner", ["own", "another"])
def test_over_ssh_a_reload_lost_without_a_record_and_the_recorded_session_beside_it(
    regula, hermes, monkeypatch, ssh_shell, owner
):
    if owner == "another":
        monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")  # a host safe.directory lifts the refusal
    folder, ops, task = stale_apart(hermes, monkeypatch, ssh_shell)
    beside = f"beside-{hermes.tag}"
    hermes.tt.record_session_cwd(beside, str(folder))
    try:
        turn(regula, beside)
        turn(regula, task)
        assert cached(regula, folder)[1].foreign is (owner == "another")
        add_secret_deny(folder)
        lost = lose_folder(ops, folder)
        assert turn(regula, task) is None
        assert lost
        refused_unloaded(regula, task)
        harmless = pre(regula, "read_file", {"path": "harmless.txt"}, beside)
        old = pre(regula, "read_file", {"path": "other.txt"}, beside)
        assert old and "Read(./other.txt)" in old["message"], old
        if owner == "another":
            assert harmless and "could not be loaded" in harmless["message"], harmless
        else:
            assert harmless is None, harmless
    finally:
        hermes.tt.clear_session_cwd(beside)


def test_over_ssh_a_configured_folder_no_longer_a_repository_stops_refusing_from_outside(
    regula, hermes, monkeypatch, ssh_shell
):
    conf, _, _, task = elsewhere(hermes, monkeypatch, ssh_shell)
    inside = f"inside-{hermes.tag}"
    hermes.tt.record_session_cwd(inside, str(conf))
    old = {"path": str(conf / "other.txt")}
    try:
        turn(regula, task)
        for who in (task, inside):
            got = pre(regula, "read_file", old, who)
            assert got and "Read(./other.txt)" in got["message"], got
        shutil.rmtree(conf / ".git")
        shutil.rmtree(conf / ".claude")
        turn(regula, task)
        harmless_passes(regula, task, old["path"])
        # what the session inside read is its own, until it reads again
        got = pre(regula, "read_file", old, inside)
        assert got and "Read(./other.txt)" in got["message"], got
    finally:
        hermes.tt.clear_session_cwd(inside)


@pytest.mark.parametrize("raising", ["configured", "terminal"])
def test_over_ssh_a_decision_that_raises_in_one_folder_leaves_the_others_search_filter(
    regula, hermes, monkeypatch, ssh_shell, raising
):
    conf = denying(Path(hermes.start))
    term = denying(Path(hermes.moved))
    _, _, task = both_built(hermes, monkeypatch, ssh_shell, conf, term)
    turn(regula, task)
    broken, other = (conf, term) if raising == "configured" else (term, conf)
    real, raised = regula.permissions.Rules.decide, []

    def decide(self, tool_name, args, cwd=None, **kwargs):
        if cwd == str(broken):
            raised.append(args)
            raise RuntimeError("cannot decide")
        return real(self, tool_name, args, cwd=cwd, **kwargs)

    monkeypatch.setattr(regula.permissions.Rules, "decide", decide)
    matches = [{"path": str(other / "secret.txt")}, {"path": str(other / "other.txt")}]
    got = regula.transform_tool_result(
        tool_name="search_files",
        args={"pattern": "TOP"},
        result=json.dumps({"matches": matches}),
        task_id=task,
    )
    assert raised
    assert got, "nothing hidden"
    assert [m["path"] for m in json.loads(got)["matches"]] == [str(other / "other.txt")]


def silent(ops):
    """The host answers nothing: a timeout, never the exit 1 of a folder that is gone."""
    asked = []
    ops._exec.side_effect = lambda command, *a, **k: (
        asked.append(command) or mock.Mock(exit_code=124, stdout="")
    )
    return asked


def trust_under(regula, base):
    for _, found in list(regula._CACHE.values()):
        if found.root.startswith(str(base)):
            for item in regula.hooks.items(found):
                regula.hooks.trust(item["id"])


@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_a_linked_home_read_as_tilde_still_runs_the_hook_there(
    regula, hermes, monkeypatch, ssh_shell, where
):
    base = Path(hermes.start).parent
    real, home = base / "realhome", base / "user"
    real.mkdir()
    home.symlink_to(real)
    monkeypatch.setenv("HOME", str(home))
    hooked(real / where.removeprefix("~").lstrip("/"), "deny")
    env, _, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, hermes.moved)
    env.cwd = where
    turn(regula, task)
    trust_under(regula, base)
    regula._CACHE.clear()
    regula._RESOLVED.clear()
    env.cwd = where
    turn(regula, task)
    env.cwd = where  # the terminal built again: `~` is what it reads until a command ends
    got = pre(regula, "browser_navigate", {"url": "x"}, task)
    assert got and "deny here" in got["message"], got


@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_a_silent_host_keeps_the_mcp_deny_of_a_tilde(
    regula, hermes, monkeypatch, ssh_shell, where
):
    repo, env, ops, task = at_home(hermes, monkeypatch, ssh_shell, where)
    rules = {"permissions": {"deny": ["mcp__a__b"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    turn(regula, task)
    env.cwd = where
    got = pre(regula, "mcp__a__b", {"q": 1}, task)
    assert got and "rule mcp__a__b" in got["message"], got
    env.cwd = where
    asked = silent(ops)
    got = pre(regula, "mcp__a__b", {"q": 1}, task)
    assert got and got["action"] == "block" and "rule mcp__a__b" in got["message"], (got, asked)


@pytest.mark.parametrize("host", ["answers", "silent"])
def test_over_ssh_a_deleted_tilde_folder_leaves_the_way_out(
    regula, hermes, monkeypatch, ssh_shell, host
):
    conf = denying(Path(hermes.start), "Read(./other.txt)")
    repo, env, ops, task = at_home(hermes, monkeypatch, ssh_shell, "~/sub")
    turn(regula, task)
    env.cwd = "~/sub"
    assert pre(regula, "terminal", {"command": "ls"}, task) is None
    shutil.rmtree(repo)
    env.cwd = "~/sub"
    if host == "silent":
        silent(ops)
    for tool, args in (
        ("terminal", {"command": f"cd {hermes.moved}"}),  # judged only
        ("read_file", {"path": str(conf / "harmless.txt")}),
    ):
        got = pre(regula, tool, args, task)
        if host == "answers":
            assert got is None, (tool, got)
        else:
            assert got and "could not be loaded" in got["message"], (tool, got)


def test_over_ssh_a_terminal_entering_the_configured_folder_after_the_gate_is_judged_there(
    regula, hermes, monkeypatch, ssh_shell
):
    conf = unbooked(Path(hermes.start))
    term = unbooked(Path(hermes.moved))
    (term / "a.py").write_text("x = 1\n")
    git(term, "add", "-A")
    env, _, task = both_built(hermes, monkeypatch, ssh_shell, conf, term)
    turn(regula, task)
    real, judged = regula._gate, []

    def gate(*args):
        got = real(*args)
        judged.append(got)
        env.cwd = str(conf)
        return got

    monkeypatch.setattr(regula, "_gate", gate)
    got = pre(regula, "terminal", {"command": "git commit -m x"}, task)  # judged only, never run
    assert judged[0] is None, judged  # the terminal's own repository had nothing to refuse
    assert got and got["message"].startswith("regula: commit blocked: shortcut"), got


@pytest.mark.parametrize("where", ["terminal", "configured"])
def test_over_ssh_a_terminal_moved_before_the_hooks_keeps_the_deny_hook(
    regula, hermes, monkeypatch, ssh_shell, where
):
    conf = hooked(Path(hermes.start), "deny" if where == "configured" else None)
    term = hooked(Path(hermes.moved), "deny" if where == "terminal" else None)
    env, _, task = both_built(hermes, monkeypatch, ssh_shell, conf, term)
    turn(regula, task)
    trust_under(regula, Path(hermes.start).parent)
    real, moved = regula._hooks, []

    def run(*args):
        env.cwd = str(conf)
        moved.append(args)
        return real(*args)

    monkeypatch.setattr(regula, "_hooks", run)
    got = pre(regula, "read_file", {"path": "x"}, task)
    assert moved
    assert got and "deny here" in got["message"], got


@pytest.mark.parametrize("resolved", ["kept", "empty"])
@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_a_turn_lost_at_a_tilde_never_resolved_reads_the_rules_again(
    regula, hermes, monkeypatch, ssh_shell, where, resolved
):
    repo, env, ops, task = at_home(hermes, monkeypatch, ssh_shell, where)
    env.cwd = str(repo)
    turn(regula, task)  # cached under the full path, without asking what `~` is there
    if resolved == "empty":
        regula._RESOLVED.clear()
    assert (task, "~/." if where == "~" else where) not in regula._RESOLVED
    env.cwd = where
    later = {"path": "later.txt"}
    rules = {"permissions": {"deny": ["Read(./later.txt)"]}}
    (repo / ".claude" / "settings.json").write_text(json.dumps(rules))
    beside = f"beside-{hermes.tag}"
    hermes.tt.record_session_cwd(beside, str(repo))
    try:
        asked = silent(ops)
        assert turn(regula, task) is None
        assert asked
        # a session with its own folder keeps its cached rules while the host is silent
        harmless_passes(regula, beside)
        ops._exec.side_effect = None
        env.cwd = where
        got = pre(regula, "read_file", later, task)
        assert got and "Read(./later.txt)" in got["message"], got
    finally:
        hermes.tt.clear_session_cwd(beside)


def test_over_ssh_a_turn_lost_by_a_recorded_session_marks_no_folder(
    regula, hermes, monkeypatch, ssh_shell
):
    repo = denying(Path(hermes.moved))
    _, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, repo)
    turn(regula, task)
    beside = f"beside-{hermes.tag}"
    hermes.tt.record_session_cwd(beside, str(repo))
    try:
        asked = silent(ops)
        assert turn(regula, beside) is None
        assert asked
        harmless_passes(regula, task)
    finally:
        hermes.tt.clear_session_cwd(beside)


@pytest.mark.parametrize("asked", ["nav-answers", "nav-silent", "mcp-answers", "mcp-silent"])
@pytest.mark.parametrize("home_is", ["a-folder", "a-link-stood-in", "a-link-target-stood-in"])
def test_over_ssh_rules_of_the_home_read_by_full_path_hold_when_the_terminal_reads_tilde(
    regula, hermes, monkeypatch, ssh_shell, home_is, asked
):
    base = Path(hermes.start).parent
    home = base / "user"
    if home_is == "a-folder":
        real = home
        real.mkdir()
    else:
        real = base / "realhome"
        real.mkdir()
        home.symlink_to(real)
    monkeypatch.setenv("HOME", str(home))
    hooked(real, "deny")
    settings = real / ".claude" / "settings.json"
    rules = json.loads(settings.read_text()) | {"permissions": {"deny": ["mcp__a__b"]}}
    settings.write_text(json.dumps(rules))
    stood = real if home_is == "a-link-target-stood-in" else home
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, stood)
    turn(regula, task)
    trust_under(regula, base)
    env.cwd = str(stood)
    pre(regula, "read_file", {"path": "~/README.md"}, task)  # this is what tells the home
    assert (task, "~") in regula._RESOLVED
    tool, args, why = ("browser_navigate", {"url": "x"}, "deny here")
    if asked.startswith("mcp"):
        tool, args, why = ("mcp__a__b", {"q": 1}, "rule mcp__a__b")
    env.cwd = str(stood)
    got = pre(regula, tool, args, task)
    assert got and why in got["message"], got
    env.cwd = "~"  # the terminal built again
    if asked.endswith("silent"):
        silent(ops)
    got = pre(regula, tool, args, task)
    assert got and got["action"] == "block", got


def linked_home(hermes, monkeypatch):
    base = Path(hermes.start).parent
    real, home = base / "realhome", base / "user"
    real.mkdir()
    home.symlink_to(real)
    monkeypatch.setenv("HOME", str(home))
    return real, home


def test_over_ssh_a_deny_read_at_tilde_holds_when_both_names_of_the_home_were_read(
    regula, hermes, monkeypatch, ssh_shell
):
    real, home = linked_home(hermes, monkeypatch)
    denying(real, "Read(./unrelated)")
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, home)
    for name in (home, real):
        env.cwd = str(name)
        turn(regula, task)
    assert {str(home), str(real)} <= set(regula._CACHE)
    rules = {"permissions": {"deny": ["mcp__a__b"]}}
    (real / ".claude" / "settings.json").write_text(json.dumps(rules))
    env.cwd = "~"
    turn(regula, task)
    env.cwd = "~"
    asked = silent(ops)
    got = pre(regula, "mcp__a__b", {"q": 1}, task)
    assert got and "rule mcp__a__b" in got["message"], (got, asked)


def test_over_ssh_an_asked_tilde_is_the_physical_home_though_only_the_link_name_was_read(
    regula, hermes, monkeypatch, ssh_shell
):
    real, home = linked_home(hermes, monkeypatch)
    denying(real)
    env, _, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, hermes.moved)
    beside = f"beside-{hermes.tag}"
    hermes.tt.record_session_cwd(beside, str(home))
    try:
        turn(regula, beside)  # a recorded folder is read under the name it was recorded with
    finally:
        hermes.tt.clear_session_cwd(beside)
    env.cwd = str(home)
    regula._abs(task, "~")
    assert str(home) in regula._CACHE and str(real) not in regula._CACHE
    env.cwd = "~"
    assert regula._stands(task) == str(home)
    env.cwd = "~"
    assert regula._stands(task, True) == str(real)


@pytest.mark.parametrize("physical", [True, False], ids=["three-lines", "two-lines"])
@pytest.mark.parametrize("cwd", ["~", "~/sub"])
def test_over_ssh_one_trip_tells_both_names_of_the_home_when_the_host_gives_them(
    regula, hermes, monkeypatch, ssh_shell, cwd, physical
):
    real, home = linked_home(hermes, monkeypatch)
    (real / "sub").mkdir()
    _, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, hermes.moved)
    run, asked = ops._exec._mock_wraps, []

    def answer(command, *args, **kwargs):
        asked.append(command)
        done = run(command, *args, **kwargs)
        if physical:
            return done
        short = done.stdout.splitlines(keepends=True)
        del short[-2]  # the physical home, the last line between the two marks
        return mock.Mock(exit_code=done.exit_code, stdout="".join(short))

    ops._exec.side_effect = answer
    want = real if cwd == "~" else real / "sub"
    assert regula._abs(task, cwd) == str(want)
    assert len(asked) == 1, asked
    expected = {cwd: str(want), "~": str(home)}
    if physical:
        expected["~/."] = str(real)
    assert {k: v for (t, k), v in regula._RESOLVED.items() if t == task} == expected


def lose_a_turn_at_an_unresolved_tilde(regula, env, ops, task):
    regula._RESOLVED.clear()
    env.cwd = "~"
    asked = silent(ops)
    assert turn(regula, task) is None
    assert asked


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "no-record"])
@pytest.mark.parametrize("owner", ["own", "another"])
def test_over_ssh_a_turn_lost_by_one_session_is_read_again_only_by_sessions_without_a_record(
    regula, hermes, monkeypatch, ssh_shell, owner, recorded
):
    if owner == "another":
        monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")  # a host safe.directory lifts the refusal
    repo = denying(Path(hermes.moved))
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, repo)
    other = f"other-{hermes.tag}"
    if recorded:
        hermes.tt.record_session_cwd(other, str(repo))
    try:
        turn(regula, other)
        harmless_passes(regula, other)
        assert cached(regula, repo)[1].foreign is (owner == "another")
        lose_a_turn_at_an_unresolved_tilde(regula, env, ops, task)
        env.cwd = str(repo)
        got = pre(regula, "read_file", {"path": "harmless.txt"}, other)
        if recorded:
            assert got is None, got
        else:
            assert got and "could not be loaded" in got["message"], got
            ops._exec.side_effect = None
            env.cwd = str(repo)
            harmless_passes(regula, other)
    finally:
        hermes.tt.clear_session_cwd(other)


def test_over_ssh_a_turn_lost_after_a_link_changed_target_reads_the_new_target_again(
    regula, hermes, monkeypatch, ssh_shell
):
    base = Path(hermes.start).parent
    home = base / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    one = denying(base / "one", "Read(./unrelated)")
    two = denying(base / "two", "Read(./other.txt)")
    (home / "sub").symlink_to(one)
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, two)
    turn(regula, task)  # the new target, cached by its full path
    env.cwd = "~/sub"
    turn(regula, task)  # the old target, the last answer for `~/sub`
    (home / "sub").unlink()
    (home / "sub").symlink_to(two)
    env.cwd = "~/sub"
    asked = silent(ops)
    assert turn(regula, task) is None
    assert asked
    add_secret_deny(two)
    ops._exec.side_effect = None
    env.cwd = "~/sub"
    got = pre(regula, "read_file", {"path": "secret.txt"}, task)
    assert got and "Read(./secret.txt)" in got["message"], got


@pytest.mark.parametrize("by", ["a-reload", "a-turn-with-the-same-stamp"])
def test_over_ssh_a_folder_to_read_again_after_a_lost_turn_is_read_again_only_once(
    regula, hermes, monkeypatch, ssh_shell, by
):
    repo = denying(Path(hermes.moved))
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, repo)
    turn(regula, task)
    lose_a_turn_at_an_unresolved_tilde(regula, env, ops, task)
    ops._exec.side_effect = None
    env.cwd = str(repo)
    reads = reads_of(regula, monkeypatch, repo)
    if by == "a-reload":
        harmless_passes(regula, task)
        assert reads() == 1
    else:
        turn(regula, task)
        assert reads() == 0
    before = reads()
    harmless_passes(regula, task)
    assert reads() == before


HOME_RULES = {
    "permissions": {"deny": ["Read(./secret.txt)", "mcp__a__b"]},
    "hooks": {
        "PreToolUse": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "echo '%s'"
                        % json.dumps(
                            {
                                "hookSpecificOutput": {
                                    "permissionDecision": "deny",
                                    "permissionDecisionReason": "deny here",
                                }
                            }
                        ),
                    }
                ]
            }
        ]
    },
}


@pytest.mark.parametrize("host", ["answers", "silent"])
@pytest.mark.parametrize("order", ["physical-first", "link-first"])
@pytest.mark.parametrize("where", HOMES)
def test_over_ssh_the_rules_read_by_one_name_of_the_home_hold_for_the_other(
    regula, hermes, monkeypatch, ssh_shell, where, order, host
):
    real, home = linked_home(hermes, monkeypatch)
    sub = where.removeprefix("~").lstrip("/")
    repo = denying(real / sub)
    settings = repo / ".claude" / "settings.json"
    settings.write_text(json.dumps(HOME_RULES))
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, hermes.moved)
    env.cwd = where
    turn(regula, task)
    trust_under(regula, real.parent)
    settings.write_text("{}")
    regula._CACHE.clear()
    assert (task, "~") in regula._RESOLVED  # the terminal's own `~` is already known
    names = (real / sub, home / sub) if order == "physical-first" else (home / sub, real / sub)
    readers = [f"first-{hermes.tag}", f"then-{hermes.tag}"]
    try:
        for reader, name in zip(readers, names, strict=True):
            hermes.tt.record_session_cwd(reader, str(name))
            turn(regula, reader)
            settings.write_text(json.dumps(HOME_RULES))  # added between the two reads
    finally:
        for reader in readers:
            hermes.tt.clear_session_cwd(reader)
    if host == "silent":
        silent(ops)
    for tool, args, why in (
        ("read_file", {"path": "secret.txt"}, "Read(./secret.txt)"),
        ("mcp__a__b", {"q": 1}, "rule mcp__a__b"),
        ("browser_navigate", {"url": "x"}, "(PreToolUse *)"),
    ):
        env.cwd = where  # no turn since the terminal came back
        got = pre(regula, tool, args, task)
        assert got and got["action"] == "block" and why in got["message"], (tool, got)


def around_the_names(ops, change):
    """`change(command, done)` for the query that asks both names of the home."""
    run, changed = ops._exec._mock_wraps, []

    def answer(command, *args, **kwargs):
        if "cd ~ && pwd" not in command:
            return run(command, *args, **kwargs)
        command, out = change(command)
        done = run(command, *args, **kwargs)
        changed.append(command)
        return mock.Mock(exit_code=done.exit_code, stdout=out(done.stdout))

    ops._exec.side_effect = answer
    return changed


@pytest.mark.parametrize(
    "before, after",
    [("Welcome\n/motd\n", ""), ("", "bye\n"), ("", "/bye\n"), ("Welcome\n", "bye\n/bye\n")],
    ids=["before", "after", "after-a-path", "both"],
)
def test_over_ssh_what_the_login_shell_prints_around_the_names_is_ignored(
    regula, hermes, monkeypatch, ssh_shell, before, after
):
    real, home = linked_home(hermes, monkeypatch)
    denying(real, "Read(./unrelated)")
    repo = denying(real / "sub")
    (repo / ".claude" / "settings.json").write_text(json.dumps(HOME_RULES))
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, hermes.moved)
    env.cwd = "~/sub"
    turn(regula, task)
    trust_under(regula, real.parent)
    regula._CACHE.clear()
    regula._RESOLVED.clear()
    changed = around_the_names(ops, lambda c: (c, lambda out: before + out + after))
    env.cwd = "~/sub"
    turn(regula, task)
    assert changed
    for tool, args, why in (
        ("read_file", {"path": "secret.txt"}, "Read(./secret.txt)"),
        ("mcp__a__b", {"q": 1}, "rule mcp__a__b"),
        ("browser_navigate", {"url": "x"}, "deny here"),
    ):
        env.cwd = "~/sub"
        got = pre(regula, tool, args, task)
        assert got and why in got["message"], (tool, got)


def no_physical_home(command):
    """The last `pwd -P` of the query fails on the host."""
    failed, count = re.subn(r"(cd ~ && pwd && (?:\{ )?)pwd -P", r"\1false", command)
    assert count == 1, command
    return failed, lambda out: out


def test_over_ssh_a_physical_home_that_cannot_be_told_does_not_lose_the_folder(
    regula, hermes, monkeypatch, ssh_shell
):
    _, env, ops, task = at_home(hermes, monkeypatch, ssh_shell, "~")
    changed = around_the_names(ops, no_physical_home)
    turn(regula, task)
    assert changed
    env.cwd = "~"
    harmless_passes(regula, task)
    env.cwd = "~"
    secret_refused(regula, task)


# a second line that looks absolute, and one that does not
@pytest.mark.parametrize("name", ["real\nhome", "real\n/home"], ids=["relative", "absolute"])
@pytest.mark.parametrize(
    "linked, cwd, physical",
    [
        (True, "~", True),
        (True, "~/x", True),
        (False, "~/x", False),
    ],
    ids=["linked-home", "linked-home-link-out", "no-physical-home"],
)
def test_over_ssh_a_line_break_in_the_homes_name_does_not_free_a_denied_file(
    regula, hermes, monkeypatch, ssh_shell, name, linked, cwd, physical
):
    base = Path(hermes.start).parent
    real = base / name
    real.parent.mkdir(exist_ok=True)
    real.mkdir()
    home = base / "user" if linked else real
    if linked:
        home.symlink_to(real)
    monkeypatch.setenv("HOME", str(home))
    # a folder denies only what a call judged in it may refuse: the wrong folder lets it pass
    denying(real, *(("Read(./secret.txt)",) if cwd == "~" else ()), "Read(~/zzz/key)")
    (real / "x").symlink_to(denying(base / "out", "Read(./secret.txt)", "Read(~/zzz/key)"))
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, base / "out")
    if not physical:
        around_the_names(ops, no_physical_home)
    env.cwd = cwd
    turn(regula, task)
    for path in ("~/zzz/key", "secret.txt"):
        env.cwd = cwd
        got = pre(regula, "read_file", {"path": path}, task)
        assert got and got["action"] == "block", (path, got, regula._RESOLVED)
        # with no `pwd -P` of the home, an absolute looking second line cannot be told from one
        if physical or not name.endswith("/home"):
            assert "cannot resolve session cwd" in got["message"], (path, got, regula._RESOLVED)


@pytest.mark.parametrize("failed_by", ["a-lost-turn-of-its-folder", "a-lost-turn-at-a-tilde"])
def test_over_ssh_rules_read_anew_are_no_longer_marked_to_be_read_again(
    regula, hermes, monkeypatch, ssh_shell, failed_by
):
    folder, ops, task = stale_apart(hermes, monkeypatch, ssh_shell)
    env = hermes.life.get_active_env(task)
    turn(regula, task)
    if failed_by == "a-lost-turn-at-a-tilde":
        lose_a_turn_at_an_unresolved_tilde(regula, env, ops, task)
        marks = regula._UNSURE
    else:
        lose_folder(ops, folder)
        assert turn(regula, task) is None
        marks = regula._STALE
    assert str(folder) in marks
    add_secret_deny(folder)
    ops._exec.side_effect = None
    env.cwd = str(folder)
    reads = reads_of(regula, monkeypatch, folder)
    rules_back(regula, task)
    assert reads() == 1
    assert str(folder) not in marks


def test_over_ssh_new_rules_reach_only_the_other_names_of_their_repository(
    regula, hermes, monkeypatch, ssh_shell
):
    real, home = linked_home(hermes, monkeypatch)
    denying(real, "Read(./other.txt)")
    apart = denying(real.parent / "apart", "Read(./other.txt)")
    env, _, task = both_built(hermes, monkeypatch, ssh_shell, real, hermes.moved)
    names = {f"real-{hermes.tag}": real, f"link-{hermes.tag}": home, f"apart-{hermes.tag}": apart}
    physical, link, _ = names
    regula._CACHE.clear()  # the module outlives a test
    try:
        for reader, folder in names.items():
            hermes.tt.record_session_cwd(reader, str(folder))
            turn(regula, reader)
        turn(regula, task)
        before = dict(regula._CACHE)
        assert set(before) == {str(real), str(home), str(apart), f"configured:{real}"}
        add_secret_deny(real)
        turn(regula, link)
        assert regula._CACHE[str(real)] == ("", regula._CACHE[str(home)][1])
        assert regula._CACHE[str(real)][1] != before[str(real)][1]
        for key in (str(apart), f"configured:{real}"):
            assert regula._CACHE[key] is before[key], key
        reads = reads_of(regula, monkeypatch, real)
        turn(regula, physical)
        assert reads() == 1
        assert regula._CACHE[str(real)][0]
    finally:
        for reader in names:
            hermes.tt.clear_session_cwd(reader)


def test_over_ssh_rules_one_name_just_read_are_not_read_again_by_the_other(
    regula, hermes, monkeypatch, ssh_shell
):
    real, home = linked_home(hermes, monkeypatch)
    denying(real, "Read(./other.txt)")
    env, ops, task = both_built(hermes, monkeypatch, ssh_shell, hermes.start, real)
    link = f"link-{hermes.tag}"
    regula._CACHE.clear()  # the module outlives a test
    turn(regula, task)
    lose_a_turn_at_an_unresolved_tilde(regula, env, ops, task)
    assert str(real) in regula._UNSURE
    ops._exec.side_effect = None
    add_secret_deny(real)
    hermes.tt.record_session_cwd(link, str(home))
    try:
        turn(regula, link)
    finally:
        hermes.tt.clear_session_cwd(link)
    env.cwd = str(real)
    reads = reads_of(regula, monkeypatch, real)
    rules_back(regula, task)
    assert reads() == 0
