"""Runner deadline: a turn that outlives max_minutes is cut at the deadline and the agent pauses."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from agent_mesh import acl
from agent_mesh.runner import Runner
from agent_mesh.store import Team, new_agent_record

BUDGET = {"max_runs": 30, "max_messages": 300, "max_turns": None, "max_minutes": 1}


def _runner(tmp_path: Path, left: float, nap: int = 30) -> tuple[Team, Runner]:
    cli = tmp_path / "hermes"
    cli.write_text(f"#!/bin/sh\nexec sleep {nap}\n")
    cli.chmod(0o755)
    team = Team.create("k", tmp_path / "mesh")
    with team.update() as state:
        state["acl"] = acl.normalize({"members": ["lima"]})
        record = new_agent_record(
            agent_id="lima", bot="lima", task="t", budget=BUDGET, workdir=None
        )
        record.update(started_at=time.time() - (60 - left), session_title="mesh:lima")
        state["agents"]["lima"] = record
    return team, Runner(
        team, "lima", hermes_cli=str(cli), profile_home=None, env={}, park_minutes=1
    )


def test_run_turn_terminates_the_child_near_the_deadline(tmp_path):
    team, runner = _runner(tmp_path, left=2)
    start = time.monotonic()
    code, _, _ = runner.run_turn(team.read()["agents"]["lima"], "go")
    assert time.monotonic() - start < 10
    assert code != 0


def test_a_failing_exit_after_the_deadline_is_paused_not_failed(tmp_path, capsys):
    team, runner = _runner(tmp_path, left=2)
    start = time.monotonic()
    assert runner.run() == 0
    assert time.monotonic() - start < 10
    record = team.read()["agents"]["lima"]
    assert record["status"] == "paused"
    assert record["pause_reason"] == "reached max_minutes=1"
    assert record["error"] is None
    assert "Paused: reached max_minutes=1" in capsys.readouterr().out


def test_a_budget_raised_mid_turn_keeps_the_child_running(tmp_path):
    team, runner = _runner(tmp_path, left=2, nap=4)

    def raise_budget():
        time.sleep(0.5)
        with team.update() as state:
            state["agents"]["lima"]["budget"]["max_minutes"] = 10

    threading.Thread(target=raise_budget, daemon=True).start()
    code, _, _ = runner.run_turn(team.read()["agents"]["lima"], "go")
    assert code == 0
