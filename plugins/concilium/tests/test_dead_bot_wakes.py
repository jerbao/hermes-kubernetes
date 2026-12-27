"""A bot that dies wakes the conversation, driven through the plugin's ``_dispatch_loop``."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import ROOT, wait_status

from agent_mesh.core import INJECT_INTERVAL_S, Mesh
from agent_mesh.store import PARENT, Team, iter_teams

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


def _kill_runner(host, team, agent_id="lima"):
    record = wait_status(team, agent_id, {"running"})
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


def _dead_bot(mesh, host):
    """A bot whose failure notice is posted and not yet injected."""
    _spawn(mesh, "@work 300")
    team = _only_team(mesh)
    _kill_runner(host, team)
    mesh.reconcile(team)
    return team


def _turn(mesh, user_message="good morning"):
    out = mesh.parent_pre_llm_call(session_id="s1", user_message=user_message)
    return out["context"] if out else ""


def test_accepted_injection_without_its_turn_reaches_the_next_one_once(mesh, host):
    _dead_bot(mesh, host)
    assert mesh.deliver_urgent() == 1

    assert _turn(mesh).count("lima failed") == 1
    assert _turn(mesh) == ""


def test_injected_turn_does_not_repeat_the_notice(mesh, host):
    _dead_bot(mesh, host)
    assert mesh.deliver_urgent() == 1
    ((_, text),) = mesh.injected

    assert _turn(mesh, text) == ""
    assert _turn(mesh) == ""


def test_refused_injection_reaches_the_next_turn_once(mesh, host):
    _dead_bot(mesh, host)
    mesh.inject = lambda text, session_key: False
    assert mesh.deliver_urgent() == 0

    assert _turn(mesh).count("lima failed") == 1
    assert _turn(mesh) == ""


@pytest.mark.parametrize(
    "handle",
    [
        lambda mesh: mesh.close({"id": "lima"}, session_id="s1"),
        lambda mesh: mesh.send(
            {"to": "lima", "message": "@work 300", "wake": True}, session_id="s1"
        ),
        lambda mesh: mesh.list_agents(session_id="s1"),
    ],
    ids=["agent_close", "agent_send_wake", "agent_list"],
)
def test_failure_handled_before_the_watcher_wakes_nothing(mesh, host, handle):
    _dead_bot(mesh, host)
    result = json.loads(handle(mesh))
    assert "error" not in result, result

    assert mesh.deliver_urgent() == 0
    assert mesh.injected == []


def test_refused_injection_backs_off_to_16x_and_success_resets_it(mesh, host, monkeypatch):
    interval = 1000
    monkeypatch.setattr("agent_mesh.core.INJECT_INTERVAL_S", interval)
    team = _dead_bot(mesh, host)
    accept, attempts = [False], []
    mesh.inject = lambda text, session_key: attempts.append(text) or accept[0]

    def attempted_after(elapsed):
        with team.update() as state:
            state["last_injection"] = time.time() - elapsed
        before = len(attempts)
        mesh.deliver_urgent()
        return len(attempts) > before

    assert mesh.deliver_urgent() == 0
    for factor in (1, 2, 4, 8, 16, 16):
        assert not attempted_after(factor * interval - 10), factor
        assert attempted_after(factor * interval + 1), factor

    accept[0] = True
    assert attempted_after(16 * interval + 1)

    accept[0] = False
    with team.update() as state:
        team.post(state, sender="lima", to=PARENT, urgent=True, body="again")
    assert attempted_after(interval + 1)
    assert not attempted_after(interval - 10)
    assert attempted_after(interval + 1)


def _as_delegated_child(host, call):
    host.delegated = True
    result = json.loads(call())
    host.delegated = False
    assert "error" not in result, result


def test_delegated_child_list_keeps_the_notice_in_the_next_urgent_batch(mesh, host):
    team = _dead_bot(mesh, host)
    _as_delegated_child(host, lambda: mesh.list_agents(session_id="s1"))
    with team.update() as state:
        team.post(state, sender="pesquisa", to=PARENT, urgent=True, body="found the cause")

    assert mesh.deliver_urgent() == 1

    ((_, text),) = mesh.injected
    assert text.count("lima failed") == 1 and "found the cause" in text


@pytest.mark.parametrize("child", [True, False], ids=["delegated_child", "main_agent"])
def test_only_the_main_agents_wait_marks_the_failure_seen(mesh, host, child):
    team = _dead_bot(mesh, host)
    host.delegated = child
    result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert "error" not in result, result

    assert bool(team.read()["agents"]["lima"].get("failure_seen")) is not child


def test_delegated_child_wait_leaves_the_notice_for_the_main_agent(mesh, host):
    _dead_bot(mesh, host)
    _as_delegated_child(host, lambda: mesh.wait({"timeout_s": 1}, session_id="s1"))

    assert "lima failed" in _turn(mesh)


@pytest.mark.parametrize(
    "handle",
    [
        lambda mesh: mesh.close({"id": "lima"}, session_id="s1"),
        lambda mesh: mesh.wait({"timeout_s": 1}, session_id="s1"),
    ],
    ids=["agent_close", "agent_wait"],
)
def test_failure_handled_after_the_injection_is_not_repeated(mesh, host, handle):
    _dead_bot(mesh, host)
    assert mesh.deliver_urgent() == 1
    result = json.loads(handle(mesh))
    assert "error" not in result, result

    assert "lima failed" not in _turn(mesh)


def test_injection_refused_while_a_turn_runs_delivers_the_notice_once(mesh, host):
    _dead_bot(mesh, host)
    turns = []

    def inject(text, session_key):
        turns.append(_turn(mesh))
        return False

    mesh.inject = inject
    assert mesh.deliver_urgent() == 0
    turns.append(_turn(mesh))

    assert "".join(turns).count("lima failed") == 1, turns


def _catches_sigterm(pid):
    with open(f"/proc/{pid}/status") as status:
        caught = next(line for line in status if line.startswith("SigCgt:"))
    return int(caught.split()[1], 16) & 1 << (signal.SIGTERM - 1)


def _spawn_at(mesh, host, point, extra):
    """A bot whose real runner has reached ``point``; returns its team and runner process."""
    real, queued = host.spawn, []
    if point == "before_first_turn":
        host.spawn = lambda command, **kw: (
            queued.append((command, kw)) or {"process_id": "proc_1", "notify": True}
        )
    _spawn(mesh, "@park parent" if point == "parked" else "@work 300")
    host.spawn = real
    team = _only_team(mesh)
    with team.update() as state:
        state["agents"]["lima"].update(extra)

    if point == "before_first_turn":
        # the held team lock parks the runner in _begin, so the signal lands before _claim_turn
        with team.update():
            ((command, kw),) = queued
            process = host.processes[real(command, **kw)["process_id"]]
            deadline = time.monotonic() + 20
            while not _catches_sigterm(process.pid):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            process.send_signal(signal.SIGTERM)
            time.sleep(0.2)
        return team, process

    record = wait_status(team, "lima", {"parked" if point == "parked" else "running"})
    deadline = time.monotonic() + 20
    # child_pid is recorded before the bot has saved its session, which a resume needs
    while point == "in_turn" and not list(team.path.glob("fake-sessions/*.json")):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return team, host.processes[record["process_id"]]


def _sigterm(mesh, host, point, extra=None):
    team, process = _spawn_at(mesh, host, point, extra or {})
    if point != "before_first_turn":  # that one was signalled while still starting
        process.send_signal(signal.SIGTERM)
    output = host.finish(team.read()["agents"]["lima"]["process_id"])
    return team, process.returncode, output


@pytest.mark.parametrize(
    "extra",
    [{}, {"reply_to": "pesquisa"}, {"delivery": "inject"}],
    ids=["plain", "reply_to", "delivery_inject"],
)
@pytest.mark.parametrize("point", ["in_turn", "parked", "before_first_turn"])
def test_sigtermed_runner_fails_the_bot_and_wakes_once(mesh, host, plugin, point, extra):
    team, code, output = _sigterm(mesh, host, point, extra)

    plugin.dispatch_pass()
    _settle(plugin)

    record = team.read()["agents"]["lima"]
    assert record["status"] == "failed", record
    assert record["runs"] == (0 if point == "before_first_turn" else 1)
    _assert_one_wake(plugin, host.key, "runner stopped")

    plugin.dispatch_pass()
    _settle(plugin)
    assert len(plugin.injected) == 1, plugin.injected
    assert [m["kind"] for m in team.messages() if m["kind"] != "message"] == ["notice"]
    assert (code, output) == (1, "")


@pytest.mark.parametrize("point", ["in_turn", "parked"])
def test_closed_bot_wakes_nothing(mesh, host, plugin, point):
    team, _ = _spawn_at(mesh, host, point, {})
    process_id = team.read()["agents"]["lima"]["process_id"]
    result = json.loads(mesh.close({"id": "lima"}, session_id="s1"))
    assert "error" not in result, result
    host.finish(process_id)

    plugin.dispatch_pass()
    _settle(plugin)

    assert team.read()["agents"]["lima"]["status"] == "closed"
    assert plugin.injected == [] and _notices(team) == []


def test_sigtermed_bot_resumes_on_agent_send_wake(mesh, host, plugin):
    team, _, _ = _sigterm(mesh, host, "in_turn")
    plugin.dispatch_pass()
    _settle(plugin)
    dead = team.read()["agents"]["lima"]
    assert dead["status"] == "failed", dead

    result = json.loads(
        mesh.send({"to": "lima", "message": "continue", "wake": True}, session_id="s1")
    )
    assert "error" not in result, result
    resumed = team.read()["agents"]["lima"]
    assert resumed["process_id"] != dead["process_id"], result
    host.finish(resumed["process_id"])

    record = team.read()["agents"]["lima"]
    assert (record["status"], record["runs"]) == ("done", 2), record
    assert "lima run 2 done" in team.read_result("lima")


def test_turn_resets_the_backoff_for_the_next_dead_bot(mesh, host, monkeypatch):
    monkeypatch.setattr("agent_mesh.core.INJECT_INTERVAL_S", 0)
    team = _dead_bot(mesh, host)
    accept = mesh.inject
    mesh.inject = lambda text, session_key: False
    for _ in range(6):
        assert mesh.deliver_urgent() == 0
    assert "lima failed" in _turn(mesh)

    mesh.send({"to": "lima", "message": "@work 300", "wake": True}, session_id="s1")
    _kill_runner(host, team)
    mesh.reconcile(team)
    interval = 1000
    monkeypatch.setattr("agent_mesh.core.INJECT_INTERVAL_S", interval)
    mesh.inject = accept
    with team.update() as state:
        state["last_injection"] = time.time() - interval - 1

    assert mesh.deliver_urgent() == 1


def test_delegated_child_wait_without_ids_does_not_return_an_agent_twice(mesh, host):
    _spawn(mesh, "@work 1")
    mesh.spawn({"bot": "pesquisa", "task": "@work 300"}, task_id="t1", session_id="s1")
    team = _only_team(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    wait_status(team, "pesquisa", {"running"})
    with team.update() as state:
        team.post(state, sender="pesquisa", to=PARENT, body="halfway there")
    mailbox, read_seq = team.messages(), team.read().get("parent_read_seq", 0)

    def child_wait():
        host.delegated = True
        result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
        host.delegated = False
        assert "error" not in result, result
        return [r["agent_id"] for r in result["finished"]], result["running"]

    assert child_wait() == (["lima"], ["pesquisa"])
    started = time.monotonic()
    assert child_wait() == ([], ["pesquisa"])
    assert time.monotonic() - started >= 1  # it waited for the one still running

    assert not team.read()["agents"]["lima"]["result_delivered"]
    assert team.messages() == mailbox and team.read().get("parent_read_seq", 0) == read_seq
    assert host.consumed == set()

    parent = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert [r["agent_id"] for r in parent["finished"]] == ["lima"]
    assert [m["body"] for m in parent["messages"]] == ["halfway there"]
    assert host.consumed == {team.read()["agents"]["lima"]["process_id"]}


def _tell_the_bot(mesh):
    """Leaves the newest mailbox entry addressed to a bot, past the parent's read cursor."""
    result = json.loads(mesh.send({"to": "lima", "message": "noted"}, session_id="s1"))
    assert "error" not in result, result


@pytest.mark.parametrize("outcome", ["done", "failed"])
def test_no_unseen_failure_answers_without_reading_the_mailbox(mesh, host, monkeypatch, outcome):
    if outcome == "done":
        _spawn(mesh, "@work 1")
        team = _only_team(mesh)
        host.finish(team.read()["agents"]["lima"]["process_id"])
        mesh.reconcile(team)
    else:  # already shown to the main agent
        team = _dead_bot(mesh, host)
        mesh.list_agents(session_id="s1")
    _tell_the_bot(mesh)
    state = team.read()
    assert state["agents"]["lima"]["status"] == outcome
    assert state["next_seq"] - 1 > state.get("parent_read_seq", 0)

    reads = []
    original = Team.messages
    monkeypatch.setattr(
        Team, "messages", lambda self, **kw: reads.append(kw) or original(self, **kw)
    )

    assert mesh.has_live_agents(or_unread_failure=True) is False
    assert reads == []


def test_unseen_failure_still_wakes_when_the_newest_message_is_for_a_bot(mesh, host):
    _dead_bot(mesh, host)
    _tell_the_bot(mesh)

    assert mesh.has_live_agents(or_unread_failure=True) is True


def _die_inside_inject(mesh, host, arrange=_dead_bot):
    """The process dies after claiming the batch; returns its team and the restarted mesh."""
    team = arrange(mesh, host)

    def die(text, session_key):
        raise _Stop

    restarted = Mesh(host=host, settings=mesh.settings, inject=mesh.inject)
    mesh.inject = die
    with pytest.raises(_Stop):
        mesh.deliver_urgent()
    assert team.read()["parent_read_seq"] == team.messages(to=PARENT)[-1]["seq"]
    return team, restarted


def _let_the_injection_interval_pass(team):
    with team.update() as state:
        state["last_injection"] = time.time() - INJECT_INTERVAL_S - 1


def test_crash_inside_inject_is_injected_once_by_the_restarted_process(mesh, host):
    team, restarted = _die_inside_inject(mesh, host)

    assert restarted.has_live_agents(or_unread_failure=True) is True
    _let_the_injection_interval_pass(team)
    assert restarted.deliver_urgent() == 1
    _let_the_injection_interval_pass(team)
    assert restarted.deliver_urgent() == 0

    ((_, text),) = mesh.injected
    assert text.count("lima failed") == 1


def test_turn_after_a_crash_inside_inject_takes_the_notice_for_good(mesh, host):
    team, restarted = _die_inside_inject(mesh, host)

    assert _turn(restarted).count("lima failed") == 1
    _let_the_injection_interval_pass(team)
    assert restarted.deliver_urgent() == 0
    assert mesh.injected == []
    assert _turn(restarted) == ""


def test_bot_that_dies_again_after_a_resume_reports_only_the_last_death(mesh, host):
    team = _dead_bot(mesh, host)
    result = json.loads(
        mesh.send({"to": "lima", "message": "@work 300", "wake": True}, session_id="s1")
    )
    assert "error" not in result, result
    _kill_runner(host, team)
    mesh.reconcile(team)

    assert mesh.deliver_urgent() == 1

    ((_, text),) = mesh.injected
    assert text.count("lima failed") == 1, text
    assert _turn(mesh, text) == ""


def test_reconcile_interrupted_by_a_failed_post_leaves_one_notice_per_bot(mesh, host, monkeypatch):
    _spawn(mesh, "@work 300")
    mesh.spawn({"bot": "pesquisa", "task": "@work 300"}, task_id="t1", session_id="s1")
    team = _only_team(mesh)
    for agent_id in ("lima", "pesquisa"):
        _kill_runner(host, team, agent_id)
    post, calls = Team.post, []

    def fail_second(self, state, **kw):
        calls.append(kw["sender"])
        if len(calls) == 2:
            raise OSError("disk full")
        return post(self, state, **kw)

    monkeypatch.setattr(Team, "post", fail_second)
    with pytest.raises(OSError, match="disk full"):
        mesh.reconcile(team)
    mesh.reconcile(team)

    notices = _notices(team)
    assert sorted(m["from"] for m in notices) == ["lima", "pesquisa"], notices
    assert len({m["seq"] for m in notices}) == 2, notices


def _mixed_batch(mesh, host):
    """A failure notice and another bot's urgent message, both waiting for the same injection."""
    team = _dead_bot(mesh, host)
    with team.update() as state:
        team.post(state, sender="pesquisa", to=PARENT, urgent=True, body="found the cause")
    return team


def _assert_each_once(delivered):
    everything = "".join(delivered)
    assert everything.count("lima failed") == 1, delivered
    assert everything.count("found the cause") == 1, delivered


def _crash_then_turn_then_injection(mesh, host):
    """Returns the team, the restarted mesh, what the user's turn got and the injected text."""
    team, restarted = _die_inside_inject(mesh, host, _mixed_batch)
    turn = _turn(restarted)
    _let_the_injection_interval_pass(team)
    assert restarted.deliver_urgent() == 1
    ((_, text),) = mesh.injected
    return team, restarted, turn, text


def test_mixed_batch_after_a_crash_and_a_turn_delivers_each_message_once(mesh, host):
    _, restarted, turn, text = _crash_then_turn_then_injection(mesh, host)

    _assert_each_once([turn, text])
    assert _turn(restarted, text) == ""
    assert _turn(restarted) == ""


def test_mixed_batch_refused_while_a_turn_runs_delivers_each_message_once(mesh, host):
    _mixed_batch(mesh, host)
    turns = []

    def inject(text, session_key):
        turns.append(_turn(mesh))
        return False

    mesh.inject = inject
    assert mesh.deliver_urgent() == 0
    turns.append(_turn(mesh))

    _assert_each_once(turns)
    assert _turn(mesh) == ""


def test_accepted_mixed_batch_is_not_repeated_by_its_turn(mesh, host):
    _mixed_batch(mesh, host)
    assert mesh.deliver_urgent() == 1
    ((_, text),) = mesh.injected
    _assert_each_once([text])

    assert _turn(mesh, text) == ""
    assert _turn(mesh) == ""


def test_bot_that_dies_again_after_a_crashed_mixed_batch_reports_the_new_death(mesh, host):
    team, restarted, _, first = _crash_then_turn_then_injection(mesh, host)
    assert _turn(restarted, first) == ""
    result = json.loads(
        restarted.send({"to": "lima", "message": "@work 300", "wake": True}, session_id="s1")
    )
    assert "error" not in result, result
    _kill_runner(host, team)
    restarted.reconcile(team)
    _let_the_injection_interval_pass(team)

    assert restarted.deliver_urgent() == 1

    _, (_, text) = mesh.injected
    assert text.count("lima failed") == 1 and "found the cause" not in text, text
    assert _turn(restarted, text) == ""
    assert _turn(restarted) == ""


def _post_urgent(team, body):
    with team.update() as state:
        team.post(state, sender="pesquisa", to=PARENT, urgent=True, body=body)


def _overlapping_injections(mesh, host, *, first_ok, second_ok):
    """A second process claims while the first is still inside inject; the first answers first.

    Returns the team and the texts the gateway accepted.
    """
    team = _dead_bot(mesh, host)
    _post_urgent(team, "first urgent")
    first_in, second_in, first_done = (threading.Event() for _ in range(3))
    accepted = []

    def first(text, session_key):
        first_in.set()
        assert second_in.wait(10)
        if first_ok:
            accepted.append(text)
        return first_ok

    def second(text, session_key):
        second_in.set()
        assert first_done.wait(10)
        if second_ok:
            accepted.append(text)
        return second_ok

    def run_first():
        Mesh(host=host, settings=mesh.settings, inject=first).deliver_urgent()
        first_done.set()

    thread = threading.Thread(target=run_first, daemon=True)
    thread.start()
    assert first_in.wait(10)
    _post_urgent(team, "second urgent")
    _let_the_injection_interval_pass(team)
    Mesh(host=host, settings=mesh.settings, inject=second).deliver_urgent()
    thread.join(10)
    assert not thread.is_alive() and second_in.is_set()
    return team, accepted


def _drain(mesh, team, accepted):
    """Every text that reaches the conversation: accepted injections and what their turns add."""
    _let_the_injection_interval_pass(team)
    mesh.deliver_urgent()
    texts = accepted + [text for _, text in mesh.injected]
    contexts = [_turn(mesh, text) for text in texts]
    return texts + contexts + [_turn(mesh), _turn(mesh)]


def test_refusal_after_an_overlapping_accept_keeps_the_newer_message(mesh, host):
    team, accepted = _overlapping_injections(mesh, host, first_ok=True, second_ok=False)

    delivered = _drain(mesh, team, accepted)

    # only the newer message is pinned: the refused batch also carried the accepted ones, which repeat
    assert "".join(delivered).count("second urgent") == 1, delivered


def test_late_refusal_leaves_the_newer_claim_alone(mesh, host):
    team, accepted = _overlapping_injections(mesh, host, first_ok=False, second_ok=True)

    delivered = _drain(mesh, team, accepted)

    everything = "".join(delivered)
    for text in ("lima failed", "first urgent", "second urgent"):
        assert everything.count(text) == 1, (text, delivered)


def _post_newer(team):
    with team.update() as state:
        team.post(state, sender="pesquisa", to=PARENT, body="newer message")


def _assert_all_three_once(delivered):
    _assert_each_once(delivered)
    assert "".join(delivered).count("newer message") == 1, delivered


def _then_inject_and_drain(mesh, team, delivered, injected):
    """Adds to ``delivered`` whatever the next injection and the later turns bring."""
    _let_the_injection_interval_pass(team)
    mesh.deliver_urgent()
    for _, text in injected:
        delivered += [text, _turn(mesh, text)]
    return delivered + [_turn(mesh), _turn(mesh)]


def test_crash_then_newer_message_and_turn_delivers_all_three_once(mesh, host):
    team, restarted = _die_inside_inject(mesh, host, _mixed_batch)
    _post_newer(team)
    turn = _turn(restarted)

    _assert_all_three_once(_then_inject_and_drain(restarted, team, [turn], mesh.injected))


def test_refusal_after_a_turn_read_a_newer_message_delivers_all_three_once(mesh, host):
    team = _mixed_batch(mesh, host)
    accept, delivered = mesh.inject, []

    def refuse(text, session_key):
        _post_newer(team)
        delivered.append(_turn(mesh))
        return False

    mesh.inject = refuse
    assert mesh.deliver_urgent() == 0
    mesh.inject = accept

    _assert_all_three_once(_then_inject_and_drain(mesh, team, delivered, mesh.injected))


def _plain_urgent_only(mesh, host):
    """No live bot and no pending failure notice: nothing keeps a watcher running."""
    team = _dead_bot(mesh, host)
    _turn(mesh)
    _post_urgent(team, "lone urgent")
    return team


def _age_the_claim(team):
    with team.update() as state:
        state["injecting"]["at"] = time.time() - INJECT_INTERVAL_S - 1


def test_turn_recovers_a_stale_claim_when_no_watcher_is_left(mesh, host):
    team, restarted = _die_inside_inject(mesh, host, _plain_urgent_only)
    assert restarted.has_live_agents(or_unread_failure=True) is False
    _age_the_claim(team)

    assert _turn(restarted).count("lone urgent") == 1
    assert _turn(restarted) == ""


@pytest.mark.parametrize("claim", ["held", "stale", "returned"])
def test_injected_turn_does_not_repeat_its_own_text(mesh, host, claim):
    team = _mixed_batch(mesh, host)
    texts, contexts = [], []

    def inject(text, session_key):
        texts.append(text)
        if claim == "held":
            contexts.append(_turn(mesh, text))
        if claim == "stale":
            raise _Stop
        return claim == "held"

    mesh.inject = inject
    if claim == "stale":
        with pytest.raises(_Stop):
            mesh.deliver_urgent()
        _age_the_claim(team)
    else:
        mesh.deliver_urgent()
    if claim != "held":
        contexts.append(_turn(mesh, texts[0]))

    assert contexts == [""]
    assert _turn(mesh) == ""


def _refused_after_a_turn_read_a_newer_message(mesh, team, *, dies=False):
    """The claimed batch ends behind the cursor: a turn reads a newer message while inject runs."""
    accept = mesh.inject

    def inject(text, session_key):
        _post_newer(team)
        turn = _turn(mesh)
        assert turn.count("newer message") == 1 and "lone urgent" not in turn, turn
        if dies:
            raise _Stop
        return False

    mesh.inject = inject
    if dies:
        with pytest.raises(_Stop):
            mesh.deliver_urgent()
    else:
        assert mesh.deliver_urgent() == 0
    mesh.inject = accept


def _retry(mesh, team):
    """One more pass, past any backoff."""
    with team.update() as state:
        state["last_injection"] = 0
    return mesh.deliver_urgent()


@pytest.mark.parametrize("dies", [False, True], ids=["refused", "process_died"])
def test_urgent_left_behind_the_cursor_is_injected_again(mesh, host, dies):
    team = _plain_urgent_only(mesh, host)
    _refused_after_a_turn_read_a_newer_message(mesh, team, dies=dies)

    assert _retry(mesh, team) == 1

    assert _retry(mesh, team) == 0  # before any turn could clear what was returned
    ((_, text),) = mesh.injected
    assert text.count("lone urgent") == 1 and "newer message" not in text, text
    assert _turn(mesh, text) == ""
    assert _turn(mesh) == ""


def test_returned_message_newer_than_the_last_live_urgent_is_still_injected(mesh, host):
    _spawn(mesh, "@work 300")
    team = _only_team(mesh)
    _post_urgent(team, "lone urgent")
    with team.update() as state:
        team.post(state, sender="pesquisa", to=PARENT, body="quiet note")
    _kill_runner(host, team)
    mesh.reconcile(team)  # the failure notice is the last urgent of the claimed batch
    accept = mesh.inject

    def refuse(text, session_key):
        _post_newer(team)
        team.take_unread(PARENT)
        return False

    mesh.inject = refuse
    assert mesh.deliver_urgent() == 0
    mesh.inject = accept
    mesh.list_agents(session_id="s1")  # handles the failure: its notice is now outdated

    assert _retry(mesh, team) == 1

    ((_, text),) = mesh.injected
    assert text.count("lone urgent") == 1 and text.count("quiet note") == 1, text
    assert "lima failed" not in text and "newer message" not in text, text


def test_urgent_left_behind_the_cursor_reaches_a_user_turn_once(mesh, host):
    team = _plain_urgent_only(mesh, host)
    _refused_after_a_turn_read_a_newer_message(mesh, team)

    turn = _turn(mesh)

    assert turn.count("lone urgent") == 1 and "newer message" not in turn, turn
    assert _turn(mesh) == ""
    assert _retry(mesh, team) == 0


def test_two_more_refusals_keep_the_returned_urgent_and_the_cursor(mesh, host):
    team = _plain_urgent_only(mesh, host)
    _refused_after_a_turn_read_a_newer_message(mesh, team)
    read = team.messages(to=PARENT)[-1]["seq"]  # what that turn read
    accept, refused, cursors = mesh.inject, [], []

    def refuse(text, session_key):
        refused.append(text)
        cursors.append(team.read()["parent_read_seq"])
        return False

    mesh.inject = refuse
    for _ in range(2):
        assert _retry(mesh, team) == 0
        cursors.append(team.read()["parent_read_seq"])
    mesh.inject = accept
    assert _retry(mesh, team) == 1

    ((_, text),) = mesh.injected
    assert len(refused) == 2, refused
    for sent in [*refused, text]:
        assert sent.count("lone urgent") == 1 and "newer message" not in sent, sent
    assert min(cursors) >= read, cursors
    assert team.read()["parent_read_seq"] >= read
    assert _turn(mesh, text) == ""
    assert _turn(mesh) == ""


def test_failure_read_from_the_mailbox_during_a_refused_injection_still_wakes(mesh, host):
    team = _dead_bot(mesh, host)
    accept = mesh.inject

    def refuse(text, session_key):
        _post_newer(team)
        team.take_unread(PARENT)
        return False

    mesh.inject = refuse
    assert mesh.deliver_urgent() == 0
    mesh.inject = accept

    assert mesh.has_live_agents(or_unread_failure=True) is True
    assert _retry(mesh, team) == 1
    ((_, text),) = mesh.injected
    assert text.count("lima failed") == 1 and "newer message" not in text, text


def test_accepted_failure_notice_is_not_injected_by_later_passes(mesh, host):
    team = _dead_bot(mesh, host)
    assert mesh.deliver_urgent() == 1

    for _ in range(3):
        assert _retry(mesh, team) == 0

    ((_, text),) = mesh.injected
    assert text.count("lima failed") == 1, text


def test_returned_messages_and_a_new_urgent_share_one_batch(mesh, host):
    team = _plain_urgent_only(mesh, host)
    with team.update() as state:
        # claimed together with the urgent one posted after it
        team.post(state, sender="pesquisa", to=PARENT, body="quiet note")
    _post_urgent(team, "closing urgent")
    _refused_after_a_turn_read_a_newer_message(mesh, team)
    _post_urgent(team, "fresh urgent")

    assert _retry(mesh, team) == 1

    ((_, text),) = mesh.injected
    for body in ("lone urgent", "quiet note", "closing urgent", "fresh urgent"):
        assert text.count(body) == 1, (body, text)
    assert "newer message" not in text, text
    assert _turn(mesh, text) == ""
    assert _turn(mesh) == ""
    assert _retry(mesh, team) == 0


def _refused_while_the_mailbox_is_read(mesh, team):
    """The failure notice ends in "returned": the cursor passes it while inject runs, with no turn."""
    accept = mesh.inject

    def refuse(text, session_key):
        _post_newer(team)
        team.take_unread(PARENT)
        return False

    mesh.inject = refuse
    assert mesh.deliver_urgent() == 0
    mesh.inject = accept
    assert team.read()["returned"]


def _returned_urgent(mesh, host):
    team = _plain_urgent_only(mesh, host)
    _refused_after_a_turn_read_a_newer_message(mesh, team)
    assert team.read()["returned"]
    return team


def _wait(mesh, **args):
    result = json.loads(mesh.wait({"timeout_s": 1, **args}, session_id="s1"))
    assert "error" not in result, result
    return result


def _bodies(result):
    return [m["body"] for m in result["messages"]]


def test_crash_while_reinjecting_a_returned_notice_still_wakes(mesh, host):
    team = _dead_bot(mesh, host)
    _refused_while_the_mailbox_is_read(mesh, team)
    restarted = Mesh(host=host, settings=mesh.settings, inject=mesh.inject)

    def die(text, session_key):
        raise _Stop

    mesh.inject = die
    with pytest.raises(_Stop):
        _retry(mesh, team)

    assert restarted.has_live_agents(or_unread_failure=True) is True
    assert _retry(restarted, team) == 1
    ((_, text),) = mesh.injected
    assert text.count("lima failed") == 1 and "newer message" not in text, text


@pytest.mark.parametrize("mode", ["any", "all"])
def test_returned_urgent_ends_a_wait_on_a_live_bot_once(mesh, host, mode):
    team = _returned_urgent(mesh, host)
    mesh.spawn({"bot": "pesquisa", "task": "@work 300"}, task_id="t1", session_id="s1")
    wait_status(team, "pesquisa", {"running"})

    started = time.monotonic()
    result = _wait(mesh, ids=["pesquisa"], mode=mode, timeout_s=2)

    assert time.monotonic() - started < 2
    assert result["running"] == ["pesquisa"] and _bodies(result) == ["lone urgent"]
    assert _turn(mesh) == ""
    assert _retry(mesh, team) == 0 and mesh.injected == []


def test_wait_drains_a_returned_message_without_moving_the_cursor_back(mesh, host):
    team = _returned_urgent(mesh, host)
    read = team.read()["parent_read_seq"]

    assert _bodies(_wait(mesh)) == ["lone urgent"]

    assert team.read()["parent_read_seq"] == read
    assert team.take_unread(PARENT) == []
    assert _bodies(_wait(mesh)) == [] and _turn(mesh) == ""


def test_wait_returns_returned_and_new_messages_once_each(mesh, host):
    team = _returned_urgent(mesh, host)
    _post_urgent(team, "fresh urgent")

    assert _bodies(_wait(mesh)) == ["lone urgent", "fresh urgent"]

    assert team.read()["parent_read_seq"] == team.messages(to=PARENT)[-1]["seq"]
    assert _bodies(_wait(mesh)) == [] and _turn(mesh) == ""
    assert _retry(mesh, team) == 0


def test_delegated_child_wait_leaves_the_returned_message_for_the_main_agent(mesh, host):
    team = _returned_urgent(mesh, host)
    mesh.spawn({"bot": "pesquisa", "task": "@work 300"}, task_id="t1", session_id="s1")
    wait_status(team, "pesquisa", {"running"})
    before = team.read()

    host.delegated = True
    started = time.monotonic()
    assert _bodies(_wait(mesh, ids=["pesquisa"])) == []
    assert time.monotonic() - started >= 1  # the returned urgent did not end the child's wait
    host.delegated = False

    after = team.read()
    for key in ("returned", "parent_read_seq"):
        assert after[key] == before[key], key
    assert _turn(mesh).count("lone urgent") == 1
    assert _turn(mesh) == "" and _retry(mesh, team) == 0


def test_outdated_returned_notice_neither_ends_a_wait_nor_shows_in_it(mesh, host):
    team = _dead_bot(mesh, host)
    _refused_while_the_mailbox_is_read(mesh, team)
    mesh.list_agents(session_id="s1")  # the failure is seen: its returned notice is outdated
    mesh.spawn({"bot": "pesquisa", "task": "@work 300"}, task_id="t1", session_id="s1")
    wait_status(team, "pesquisa", {"running"})
    assert team.read()["returned"]

    started = time.monotonic()
    result = _wait(mesh, ids=["pesquisa"])

    assert time.monotonic() - started >= 1
    assert result["running"] == ["pesquisa"] and _bodies(result) == []


def _claim_left_by_a_dead_process(mesh, host, arrange, at=0):
    """An abandoned (or ``at``-dated) claim next to a live bot to wait on."""
    team, restarted = _die_inside_inject(mesh, host, arrange)
    restarted.spawn({"bot": "pesquisa", "task": "@work 300"}, task_id="t1", session_id="s1")
    wait_status(team, "pesquisa", {"running"})
    with team.update() as state:
        state["injecting"]["at"] = at
    return team, restarted


@pytest.mark.parametrize("mode", ["any", "all"])
@pytest.mark.parametrize(
    "arrange, needle",
    [(_plain_urgent_only, "lone urgent"), (_dead_bot, "lima failed")],
    ids=["urgent", "failure_notice"],
)
def test_wait_recovers_an_abandoned_claim_once(mesh, host, arrange, needle, mode):
    team, restarted = _claim_left_by_a_dead_process(mesh, host, arrange)

    started = time.monotonic()
    result = _wait(restarted, ids=["pesquisa"], mode=mode, timeout_s=2)

    assert time.monotonic() - started < 2
    assert result["running"] == ["pesquisa"]
    (body,) = _bodies(result)
    assert needle in body
    assert _turn(restarted) == ""
    assert _retry(restarted, team) == 0 and mesh.injected == []


def test_wait_leaves_a_recent_claim_alone(mesh, host):
    team, restarted = _claim_left_by_a_dead_process(mesh, host, _plain_urgent_only, at=time.time())
    claim = team.read()["injecting"]

    started = time.monotonic()
    result = _wait(restarted, ids=["pesquisa"])

    assert time.monotonic() - started >= 1
    assert _bodies(result) == []
    assert team.read()["injecting"] == claim


def test_delegated_child_wait_leaves_an_abandoned_claim_for_the_main_agent(mesh, host):
    team, restarted = _claim_left_by_a_dead_process(mesh, host, _plain_urgent_only)
    before = team.read()

    host.delegated = True
    assert _bodies(_wait(restarted, ids=["pesquisa"])) == []
    host.delegated = False

    after = team.read()
    for key in ("injecting", "parent_read_seq", "returned", "unconfirmed"):
        assert after.get(key) == before.get(key), key
    assert _turn(restarted).count("lone urgent") == 1
    assert _turn(restarted) == "" and _retry(restarted, team) == 0


def test_list_counts_a_returned_message_without_consuming_it(mesh, host):
    team = _returned_urgent(mesh, host)
    returned = team.read()["returned"]

    for _ in range(2):
        assert json.loads(mesh.list_agents(session_id="s1"))["unread_messages"] == 1

    assert team.read()["returned"] == returned
    assert _turn(mesh).count("lone urgent") == 1


def test_claim_that_goes_stale_during_a_wait_is_recovered_by_it(mesh, host, monkeypatch):
    team, restarted = _claim_left_by_a_dead_process(mesh, host, _plain_urgent_only, at=time.time())
    looks = []

    def interrupted():
        # asked only after a pass that found nothing: from here on the claim is old enough
        looks.append(team.read()["injecting"])
        monkeypatch.setattr("agent_mesh.core.INJECT_INTERVAL_S", 0)
        return False

    monkeypatch.setattr(host, "interrupted", interrupted)

    started = time.monotonic()
    result = _wait(restarted, ids=["pesquisa"], timeout_s=2)

    assert time.monotonic() - started < 2
    assert len(looks) == 1
    assert _bodies(result) == ["lone urgent"]
    assert _turn(restarted) == ""
