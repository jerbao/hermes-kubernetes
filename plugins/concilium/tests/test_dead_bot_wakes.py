"""A bot that dies wakes the conversation, driven through the plugin's ``_dispatch_loop``."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import ROOT, wait_status

from agent_mesh.store import PARENT, iter_teams

NAME = "concilium_dead_bot_under_test"


class _Stop(BaseException):
    pass


@pytest.fixture
def plugin(host, settings, monkeypatch):
    """A freshly imported plugin: what a restarted process has, nothing but the disk."""
    spec = importlib.util.spec_from_file_location(
        NAME, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, NAME, module)
    spec.loader.exec_module(module)
    core = sys.modules[f"{NAME}.agent_mesh.core"]
    # with the real spacing a repeated turn would be hidden, not absent
    monkeypatch.setattr(core, "INJECT_INTERVAL_S", 0)
    monkeypatch.setattr(module, "URGENT_POLL_S", 0.01)
    monkeypatch.setattr(module, "WATCHER_IDLE_S", 0.2)

    main, left = threading.current_thread(), [0]

    def sleep(seconds):
        if threading.current_thread() is main:
            if not left[0]:
                raise _Stop
            left[0] -= 1
            return
        time.sleep(seconds)

    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=sleep, monotonic=time.monotonic))

    injected: list[tuple[str, str]] = []

    def inject(text, session_key):
        injected.append((session_key, text))
        return True

    mesh = module.Mesh(host=host, settings=lambda: settings, inject=inject)
    watcher = module._UrgentWatcher(SimpleNamespace(_gateway_injection_allowed=lambda: True), mesh)

    def dispatch_pass():
        left[0] = 1
        with pytest.raises(_Stop):
            module._dispatch_loop(mesh, watcher)

    yield SimpleNamespace(
        core=core, injected=injected, watcher=watcher, dispatch_pass=dispatch_pass
    )
    # a live bot keeps the watcher looping: blind it so the thread returns before the patches go
    mesh.deliver_urgent = lambda: 0
    mesh.has_live_agents = lambda: False
    monkeypatch.setattr(module, "WATCHER_IDLE_S", -1)
    if watcher.thread:
        watcher.thread.join(5)


def _spawn(mesh, task, session_id="s1"):
    result = json.loads(
        mesh.spawn({"bot": "lima", "task": task}, task_id="t1", session_id=session_id)
    )
    assert "error" not in result, result


def _kill_runner(host, team):
    record = wait_status(team, "lima", {"running"})
    process = host.processes[record["process_id"]]
    process.kill()
    process.wait()
    if record.get("child_pid"):
        try:
            os.kill(record["child_pid"], 9)
        except ProcessLookupError:
            pass


def _only_team(mesh):
    (team,) = iter_teams(mesh.root)
    return team


def _settle(plugin):
    """Let the watcher, if one was started, deliver and go idle."""
    if plugin.watcher.thread:
        plugin.watcher.thread.join(10)
        assert not plugin.watcher.thread.is_alive()


def _notices(team):
    return [m for m in team.messages(to=PARENT) if m["kind"] == "notice"]


def _assert_one_wake(plugin, key, reason):
    assert len(plugin.injected) == 1, plugin.injected
    session_key, text = plugin.injected[0]
    assert session_key == key
    assert "lima failed" in text and reason in text


def test_dead_runner_wakes_the_conversation_once(mesh, host, plugin):
    _spawn(mesh, "@work 300")
    team = _only_team(mesh)
    _kill_runner(host, team)

    plugin.dispatch_pass()
    _settle(plugin)
    _assert_one_wake(plugin, host.key, "runner stopped")

    plugin.dispatch_pass()
    _settle(plugin)
    assert len(plugin.injected) == 1 and len(_notices(team)) == 1


def test_bot_that_finished_well_wakes_nothing(mesh, host, plugin):
    _spawn(mesh, "@work 1")
    team = _only_team(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    before = team.read()

    plugin.dispatch_pass()

    assert plugin.watcher.thread is None and plugin.injected == []
    assert team.read() == before and before["agents"]["lima"]["status"] == "done"


def test_queued_bot_the_gateway_never_started_posts_an_urgent_notice(
    mesh, host, plugin, monkeypatch
):
    host.process_role = "tui"
    _spawn(mesh, "@work 1")
    team = _only_team(mesh)
    monkeypatch.setattr(plugin.core, "QUEUE_TIMEOUT_S", -1)

    plugin.dispatch_pass()
    _settle(plugin)

    (notice,) = _notices(team)
    assert notice["urgent"] is True
    _assert_one_wake(plugin, host.key, "gateway did not start it")


def test_restart_after_reconcile_still_wakes(mesh, host, plugin):
    _spawn(mesh, "@work 300")
    team = _only_team(mesh)
    _kill_runner(host, team)
    mesh.reconcile(team)  # the old process records the notice and dies before injecting it
    assert team.read()["agents"]["lima"]["status"] == "failed" and mesh.injected == []

    plugin.dispatch_pass()

    assert plugin.watcher.thread is not None
    _settle(plugin)
    _assert_one_wake(plugin, host.key, "runner stopped")


def test_live_bot_in_one_team_does_not_hide_a_dead_one_in_the_next(mesh, host, plugin):
    keys = {}
    for session_id, key in (("s1", host.key), ("s2", "agent:main:whatsapp:dm:other")):
        host.key = key
        _spawn(mesh, "@work 300", session_id)
    teams = list(iter_teams(mesh.root))  # the order the plugin walks them
    for team in teams:
        keys[team.path] = team.read()["session_key"]
        wait_status(team, "lima", {"running"})
    alive, dead = teams
    _kill_runner(host, dead)

    plugin.dispatch_pass()

    deadline = time.monotonic() + 5
    while not plugin.injected and time.monotonic() < deadline:
        time.sleep(0.02)
    assert dead.read()["agents"]["lima"]["status"] == "failed"
    assert alive.read()["agents"]["lima"]["status"] == "running"
    _assert_one_wake(plugin, keys[dead.path], "runner stopped")
