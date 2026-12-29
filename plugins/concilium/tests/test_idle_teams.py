"""The polling loops skip an idle conversation without ever losing something it has to say."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest
from conftest import team_of, wait_status
from test_dead_bot_wakes import _kill_runner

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


def _wake(mesh, team):
    _ok(mesh.send({"to": "lima", "message": "@work 300", "wake": True}, session_id="s1"))
    return wait_status(team, "lima", {"running"})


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
    reads = []
    for name in ("read", "update", "messages"):
        original = getattr(Team, name)

        def spy(self, *args, _name=name, _original=original, **kwargs):
            reads.append(_name)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Team, name, spy)

    assert not tick(mesh)
    assert reads == []


def test_idle_conversation_is_seen_again_when_a_bot_runs(mesh, host):
    team = _idle_team(mesh, host)
    _wake(mesh, team)

    assert mesh.has_live_agents() is True


def test_idle_conversation_delivers_a_new_urgent_message(mesh, host):
    team = _idle_team(mesh, host)
    _post_urgent(team, "late news")

    assert mesh.deliver_urgent() == 1
    assert "late news" in mesh.injected[0][1]


def test_idle_conversation_delivers_a_failure_recorded_by_another_process(mesh, host):
    team = _idle_team(mesh, host)
    _wake(mesh, team)
    _kill_runner(host, team)
    core.Mesh(host=host, settings=mesh.settings).reconcile(team)

    assert mesh.has_live_agents(or_unread_failure=True) is True
    assert mesh.deliver_urgent() == 1
    assert "lima failed" in mesh.injected[0][1]


def test_live_bot_stays_visible_after_the_delivery_pass_skips_its_team(mesh, host):
    team = _idle_team(mesh, host)
    _wake(mesh, team)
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


def test_runner_that_dies_between_two_ticks_is_reconciled(mesh, host):
    team = _idle_team(mesh, host)
    _wake(mesh, team)
    # wait out the runner's and the bot's start-up writes, or one of them would hide a stale skip
    deadline = time.monotonic() + 20
    while not list(team.path.glob("fake-sessions/*.json")):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert mesh.has_live_agents() is True
    before = team.signature()
    _kill_runner(host, team)
    assert team.signature() == before

    assert mesh.has_live_agents() is False
    assert team.read()["agents"]["lima"]["status"] == "failed"
