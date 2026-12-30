"""The polling loops skip an idle conversation without ever losing something it has to say."""

from __future__ import annotations

import json
import shutil
import time
from types import SimpleNamespace

import pytest
from conftest import team_of, wait_status
from test_dead_bot_wakes import _dead_bot, _kill_runner, _turn

from agent_mesh import core
from agent_mesh.store import PARENT, Team


@pytest.fixture
def clock(monkeypatch):
    """Moves the mesh's clock forward, so a deadline passes with nothing written to disk."""
    ahead = [0.0]
    monkeypatch.setattr(
        core,
        "time",
        SimpleNamespace(
            time=lambda: time.time() + ahead[0], monotonic=time.monotonic, sleep=time.sleep
        ),
    )

    def advance(seconds):
        ahead[0] += seconds

    return advance


def _ok(result):
    assert "error" not in json.loads(result), result


def _idle_team(mesh, host):
    """A conversation whose only bot finished, already seen by both loops."""
    _ok(mesh.spawn({"bot": "lima", "task": "@work 1"}, task_id="t1", session_id="s1"))
    team = team_of(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    assert mesh.deliver_urgent() == 0
    assert mesh.has_live_agents(or_unread_failure=True) is False
    return team


def _post_urgent(team, body):
    with team.update() as state:
        team.post(state, sender="lima", to=PARENT, urgent=True, body=body)


def _spy_reads(monkeypatch):
    reads = []
    for name in ("read", "update", "messages"):
        original = getattr(Team, name)

        def spy(self, *args, _name=name, _original=original, **kwargs):
            reads.append(_name)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Team, name, spy)
    return reads


def _run_second_bot(mesh, team, task="@work 300"):
    """A new spawn, not a wake: the fake bot only obeys a directive that starts a line of its query."""
    _ok(mesh.spawn({"bot": "lima", "task": task}, task_id="t2", session_id="s1"))
    wait_status(team, "lima-2", {"running"})


@pytest.mark.parametrize(
    "tick",
    [lambda mesh: mesh.has_live_agents(or_unread_failure=True), lambda mesh: mesh.deliver_urgent()],
    ids=["has_live_agents", "deliver_urgent"],
)
def test_idle_conversation_is_not_read_on_the_second_pass(mesh, host, monkeypatch, tick):
    _ok(mesh.spawn({"bot": "lima", "task": "@work 1"}, task_id="t1", session_id="s1"))
    team = team_of(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    assert not tick(mesh)
    reads = _spy_reads(monkeypatch)

    assert not tick(mesh)
    assert reads == []


def test_urgent_written_between_the_read_and_the_mark_goes_out_next_pass(mesh, host, monkeypatch):
    _ok(mesh.spawn({"bot": "lima", "task": "@work 1"}, task_id="t1", session_id="s1"))
    team = team_of(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    original, posted = Team.messages, []

    def messages(self, **kwargs):
        out = original(self, **kwargs)
        if not posted:
            posted.append(True)
            _post_urgent(team, "written mid-pass")
        return out

    monkeypatch.setattr(Team, "messages", messages)
    assert mesh.deliver_urgent() == 0 and posted

    assert mesh.deliver_urgent() == 1
    assert "written mid-pass" in mesh.injected[0][1]


def test_conversation_skipped_for_another_profile_is_served_for_its_own(mesh, host):
    host.profile = "p1"
    team = _idle_team(mesh, host)
    _run_second_bot(mesh, team)
    _post_urgent(team, "for p1")
    host.profile = "p2"
    assert mesh.deliver_urgent() == 0
    assert mesh.has_live_agents() is False

    host.profile = "p1"

    assert mesh.has_live_agents() is True
    assert mesh.deliver_urgent() == 1
    assert "for p1" in mesh.injected[0][1]


FLAKY_CALLS = 6  # more than one pass makes, so every call of it gets to fail


def _fail_once(monkeypatch, host, name, at):
    """``host.<name>()`` answers the real host's error default on its ``at``-th call only."""
    original, calls = getattr(host, name), []

    def flaky():
        calls.append(True)
        return {"role": "cli", "profile_name": "default"}[name] if len(calls) == at else original()

    monkeypatch.setattr(host, name, flaky)
    # disarm: a call the first pass never made must not fail in a later one
    return calls, lambda: monkeypatch.setattr(host, name, original)


@pytest.mark.parametrize("at", range(1, FLAKY_CALLS + 1))
@pytest.mark.parametrize("name", ["role", "profile_name"])
def test_urgent_survives_one_wrong_answer_from_the_host(mesh, host, monkeypatch, name, at):
    host.profile = "p1"  # "default" is the error answer
    team = _idle_team(mesh, host)
    _post_urgent(team, "despite the host")
    calls, disarm = _fail_once(monkeypatch, host, name, at)
    sent = mesh.deliver_urgent()
    assert len(calls) < FLAKY_CALLS
    disarm()

    assert sent + mesh.deliver_urgent() + mesh.deliver_urgent() == 1
    assert "despite the host" in mesh.injected[0][1]


@pytest.mark.parametrize("at", range(1, FLAKY_CALLS + 1))
@pytest.mark.parametrize("name", ["role", "profile_name"])
def test_live_bot_survives_one_wrong_answer_from_the_host(mesh, host, monkeypatch, name, at):
    host.profile = "p1"
    team = _idle_team(mesh, host)
    with team.update() as state:  # no runner: nothing else writes and hides a stale skip
        state["agents"]["lima"].update(status="parked", pid=None, updated_at=time.time())
    calls, disarm = _fail_once(monkeypatch, host, name, at)
    mesh.has_live_agents()
    assert len(calls) < FLAKY_CALLS
    disarm()

    assert mesh.has_live_agents() is True


@pytest.mark.parametrize("at", range(1, FLAKY_CALLS + 1))
@pytest.mark.parametrize("name", ["role", "profile_name"])
def test_unread_failure_survives_one_wrong_answer_from_the_host(mesh, host, monkeypatch, name, at):
    host.profile = "p1"
    _dead_bot(mesh, host)
    calls, disarm = _fail_once(monkeypatch, host, name, at)
    mesh.has_live_agents(or_unread_failure=True)
    assert len(calls) < FLAKY_CALLS
    disarm()

    assert mesh.has_live_agents(or_unread_failure=True) is True


@pytest.mark.parametrize(
    "fields",
    [{"session_key": "session:s1"}, {"owner_profile": "elsewhere"}],
    ids=["session_key", "other_profile"],
)
def test_undeliverable_urgent_is_not_read_on_the_second_pass(mesh, host, monkeypatch, fields):
    team = _idle_team(mesh, host)
    with team.update() as state:
        state.update(fields)
    _post_urgent(team, "nowhere to go")
    assert mesh.deliver_urgent() == 0
    reads = _spy_reads(monkeypatch)

    assert mesh.deliver_urgent() == 0
    assert reads == []


def test_conversation_that_gets_a_deliverable_key_is_served_again(mesh, host):
    team = _idle_team(mesh, host)
    with team.update() as state:
        state["session_key"] = "session:s1"
    _post_urgent(team, "waiting for a chat")
    assert mesh.deliver_urgent() == 0

    with team.update() as state:
        state["session_key"] = host.key

    assert mesh.deliver_urgent() == 1
    assert "waiting for a chat" in mesh.injected[0][1]


def test_conversation_recreated_at_the_same_path_is_seen_again(mesh, host):
    team = _idle_team(mesh, host)
    old = team.read()
    assert any(team.path in known for known in mesh._idle.values())
    shutil.rmtree(team.path)
    assert mesh.deliver_urgent() == 0
    assert mesh.has_live_agents(or_unread_failure=True) is False
    # no public method shows the cleanup
    assert not any(mesh._idle.values())

    with team.update() as state:
        state.update({k: old[k] for k in ("session_key", "host_role", "owner_profile")})
    _post_urgent(team, "born again")

    assert mesh.deliver_urgent() == 1
    assert "born again" in mesh.injected[0][1]


def test_idle_conversation_is_seen_again_when_a_bot_runs(mesh, host):
    team = _idle_team(mesh, host)
    _run_second_bot(mesh, team)

    assert mesh.has_live_agents() is True


def test_idle_conversation_delivers_a_new_urgent_message(mesh, host):
    team = _idle_team(mesh, host)
    _post_urgent(team, "late news")

    assert mesh.deliver_urgent() == 1
    assert "late news" in mesh.injected[0][1]


def test_idle_conversation_delivers_a_failure_recorded_by_another_process(mesh, host):
    team = _idle_team(mesh, host)
    _run_second_bot(mesh, team)
    _kill_runner(host, team, "lima-2")
    core.Mesh(host=host, settings=mesh.settings).reconcile(team)

    assert mesh.has_live_agents(or_unread_failure=True) is True
    assert mesh.deliver_urgent() == 1
    assert "lima-2 failed" in mesh.injected[0][1]


def test_live_bot_stays_visible_after_the_delivery_pass_skips_its_team(mesh, host):
    team = _idle_team(mesh, host)
    _run_second_bot(mesh, team)
    assert mesh.deliver_urgent() == 0
    assert mesh.deliver_urgent() == 0

    assert mesh.has_live_agents() is True


def test_urgent_mail_goes_out_after_the_liveness_pass_skips_its_team(mesh, host):
    team = _idle_team(mesh, host)
    _post_urgent(team, "nobody alive")
    assert mesh.has_live_agents(or_unread_failure=True) is False
    assert mesh.has_live_agents(or_unread_failure=True) is False

    assert mesh.deliver_urgent() == 1
    assert "nobody alive" in mesh.injected[0][1]


def test_urgent_held_by_a_parent_wait_goes_out_when_it_expires(mesh, host, clock):
    team = _idle_team(mesh, host)
    with team.update() as state:
        state["parent_waiting_until"] = time.time() + 60
    _post_urgent(team, "held")
    assert mesh.deliver_urgent() == 0
    assert mesh.deliver_urgent() == 0

    clock(61)

    assert mesh.deliver_urgent() == 1
    assert "held" in mesh.injected[0][1]


def test_urgent_held_by_the_interval_goes_out_when_it_passes(mesh, host, clock):
    team = _idle_team(mesh, host)
    _post_urgent(team, "first")
    assert mesh.deliver_urgent() == 1
    _post_urgent(team, "second")
    assert mesh.deliver_urgent() == 0
    assert mesh.deliver_urgent() == 0

    clock(core.INJECT_INTERVAL_S + 1)

    assert mesh.deliver_urgent() == 1
    assert "second" in mesh.injected[1][1]


def test_refused_injection_is_tried_again_with_nothing_new_on_disk(mesh, host, clock):
    team = _idle_team(mesh, host)
    _post_urgent(team, "refused")
    attempts = []
    mesh.inject = lambda text, session_key: attempts.append(text) or False
    assert mesh.deliver_urgent() == 0
    assert mesh.deliver_urgent() == 0 and len(attempts) == 1

    clock(core.INJECT_INTERVAL_S + 1)

    assert mesh.deliver_urgent() == 0
    assert len(attempts) == 2 and "refused" in attempts[1]


def test_runner_that_dies_between_two_ticks_is_reconciled(mesh, host, tmp_path):
    team = _idle_team(mesh, host)
    # the bot marks that its start-up writes are over, then goes quiet: a later write would hide a stale skip
    ready = tmp_path / "ready"
    _run_second_bot(mesh, team, f"@sh touch {ready} && sleep 20")
    deadline = time.monotonic() + 20
    while not ready.exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert mesh.has_live_agents() is True
    before = team.signature()
    _kill_runner(host, team, "lima-2")
    assert team.signature() == before

    assert mesh.has_live_agents() is False
    assert team.read()["agents"]["lima-2"]["status"] == "failed"


def _notice_taken_by_a_turn(mesh, host):
    team = _dead_bot(mesh, host)
    assert "lima failed" in _turn(mesh)
    return team


def _failed_without_notice(mesh, host):
    team = _idle_team(mesh, host)
    with team.update() as state:
        state["agents"]["lima"]["status"] = "failed"
    return team


def _unread_notice_without_the_failure_field(mesh, host):
    """A notice as written before the field existed, still past the parent's cursor."""
    team = _failed_without_notice(mesh, host)
    with team.update() as state:
        team.post(state, sender="lima", to=PARENT, kind="notice", urgent=True, body="lima failed")
    state = team.read()
    assert state["next_seq"] - 1 > state.get("parent_read_seq", 0)
    return team


def _failed_in_a_session_keyed_conversation(mesh, host):
    team = _dead_bot(mesh, host)
    with team.update() as state:
        state["session_key"] = "session:s1"
    return team


@pytest.mark.parametrize(
    "arrange",
    [
        _notice_taken_by_a_turn,
        _failed_without_notice,
        _unread_notice_without_the_failure_field,
        _failed_in_a_session_keyed_conversation,
    ],
)
def test_failure_with_nothing_to_inject_is_not_read_on_the_second_pass(
    mesh, host, monkeypatch, arrange
):
    team = arrange(mesh, host)
    record = team.read()["agents"]["lima"]
    assert record["status"] == "failed" and not record.get("failure_seen")
    assert mesh.has_live_agents(or_unread_failure=True) is False
    reads = _spy_reads(monkeypatch)

    assert mesh.has_live_agents(or_unread_failure=True) is False
    assert reads == []


def test_unread_failure_skips_the_watcher_and_stays_active_until_delivered(mesh, host, monkeypatch):
    _dead_bot(mesh, host)
    reads = _spy_reads(monkeypatch)

    assert mesh.has_live_agents() is False
    assert "messages" not in reads

    for _ in range(3):
        assert mesh.has_live_agents(or_unread_failure=True) is True

    assert mesh.deliver_urgent() == 1
    assert "lima failed" in mesh.injected[0][1]


def test_unread_failure_reads_the_mailbox_once_per_pass(mesh, host, monkeypatch):
    _dead_bot(mesh, host)
    reads = _spy_reads(monkeypatch)

    assert mesh.has_live_agents(or_unread_failure=True) is True
    assert reads.count("messages") == 1


def test_conversation_idle_after_a_failure_sees_the_next_one(mesh, host):
    team = _notice_taken_by_a_turn(mesh, host)
    assert mesh.has_live_agents(or_unread_failure=True) is False

    _run_second_bot(mesh, team)
    _kill_runner(host, team, "lima-2")
    core.Mesh(host=host, settings=mesh.settings).reconcile(team)

    assert mesh.has_live_agents(or_unread_failure=True) is True
    assert mesh.deliver_urgent() == 1
    assert "lima-2 failed" in mesh.injected[0][1]


def test_conversation_idle_after_a_failure_sees_the_woken_bot(mesh, host):
    _notice_taken_by_a_turn(mesh, host)
    assert mesh.has_live_agents(or_unread_failure=True) is False

    _ok(mesh.send({"to": "lima", "message": "@work 300", "wake": True}, session_id="s1"))

    assert mesh.has_live_agents(or_unread_failure=True) is True
