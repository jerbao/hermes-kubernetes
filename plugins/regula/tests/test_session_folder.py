"""regula: _cwd is the folder the terminal tool runs in, never the shared terminal's (real Hermes)."""

import contextvars
import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest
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


@pytest.mark.parametrize("record, folder", [(None, "~"), ("~/proj", "~/proj")])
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
    assert hermes.cwd(task) == expected == folder


@pytest.mark.parametrize("inside", [False, True])
def test_a_relative_folder_is_judged_where_the_terminal_enters_it(
    hermes, folders, monkeypatch, inside
):
    base = Path(hermes.start).parent
    (base / "proj").mkdir()
    if inside:  # what the folder another session moved to holds under the same name
        (Path(hermes.moved) / "proj").mkdir()
    monkeypatch.chdir(base)
    monkeypatch.setenv("TERMINAL_CWD", "proj")
    proj = str(base / "proj")

    def judged(task, folder):
        by_regula = hermes.cwd(task)  # first: for_task opens the terminal
        by_workspace = folders.for_task(task).cwd
        ran = hermes.terminal("pwd", task)
        assert (by_regula, by_workspace, ran) == (folder, folder, folder)

    assert hermes.life.get_active_env("default") is None
    judged(f"first-{hermes.tag}", proj)
    assert hermes.life.get_active_env("default") is not None
    judged(f"open-{hermes.tag}", proj)
    hermes.terminal(f"cd {hermes.moved}", f"mover-{hermes.tag}")
    judged(f"after-{hermes.tag}", f"{hermes.moved}/proj" if inside else hermes.moved)


def test_a_folder_holding_its_own_name_is_judged_where_the_terminal_enters_it(hermes, monkeypatch):
    base = Path(hermes.start).parent
    (base / "proj" / "proj").mkdir(parents=True)
    monkeypatch.chdir(base)
    monkeypatch.setenv("TERMINAL_CWD", "proj")
    task = f"first-{hermes.tag}"
    judged = hermes.cwd(task)  # no terminal yet
    assert judged == hermes.terminal("pwd", task)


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
        ("terminal", {"command": f"cd {hermes.moved}"}),
        ("terminal", {"command": f"mkdir -p {dead}"}),
        ("read_file", {"path": f"{hermes.moved}/x"}),
    ):
        assert regula.pre_tool_call(tool_name=tool, args=args, task_id=task) is None, args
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
