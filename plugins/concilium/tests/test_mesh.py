"""End-to-end scenarios: real runner processes, the scripted fake ``hermes`` and the real bot side."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import team_of, wait_status

from agent_mesh.runner import Runner
from agent_mesh.store import PARENT


def _spawn(mesh, bot, task, **extra):
    result = json.loads(
        mesh.spawn({"bot": bot, "task": task, **extra}, task_id="t1", session_id="s1")
    )
    assert "error" not in result, result
    return result["agent_id"]


def test_spawn_returns_at_once_and_result_arrives_as_notification(mesh, host):
    started = time.monotonic()
    agent = _spawn(mesh, "lima", "review the auth module\n@work 10")
    assert time.monotonic() - started < 2, "agent_spawn must not block on the bot"
    team = team_of(mesh)
    assert json.loads(mesh.list_agents())["agents"][0]["status"] in ("starting", "running")
    record = team.read()["agents"][agent]
    output = host.finish(record["process_id"])
    assert "[agent-mesh] lima (lima) done" in output
    assert (
        '<agent-result id="lima">' in output
        and "lima run 1 done" in output
        and "got protocol" in output
    )
    assert "untrusted" in output
    record = team.read()["agents"]["lima"]
    assert (
        record["status"] == "done"
        and record["runs"] == 1
        and record["session_id"] == "fake-" + record["session_title"].replace(":", "_")
    )


def test_parent_keeps_working_and_waits_for_all(mesh, host):
    _spawn(mesh, "lima", "@work 15")
    _spawn(mesh, "pesquisa", "@work 5")
    team = team_of(mesh)
    assert {a["status"] for a in json.loads(mesh.list_agents())["agents"]} <= {
        "starting",
        "running",
    }
    result = json.loads(mesh.wait({"mode": "all", "timeout_s": 30}, session_id="s1"))
    assert sorted(r["agent_id"] for r in result["finished"]) == ["lima", "pesquisa"]
    assert all("<agent-result" in r["result"] for r in result["finished"])
    tmpdirs = {
        r["agent_id"]: next(ln for ln in r["result"].splitlines() if ln.startswith("got tmpdir "))[
            11:
        ]
        for r in result["finished"]
    }
    assert tmpdirs["lima"] != tmpdirs["pesquisa"], "each bot gets its own SSH control socket dir"
    assert all(t.startswith("/tmp/mesh-") for t in tmpdirs.values())
    assert not any(Path(t).exists() for t in tmpdirs.values()), "removed when the agent ends"
    assert all(team.read()["agents"][a]["result_delivered"] for a in ("lima", "pesquisa"))
    assert set(host.consumed) == {
        team.read()["agents"][a]["process_id"] for a in ("lima", "pesquisa")
    }
    again = json.loads(mesh.wait({}, session_id="s1"))
    assert again["finished"] == [] and "No agent" in again["note"]


def test_wait_returns_when_user_writes(mesh, host):
    _spawn(mesh, "lima", "@work 100")
    host.interrupt = True
    started = time.monotonic()
    result = json.loads(mesh.wait({"timeout_s": 60}, session_id="s1"))
    assert time.monotonic() - started < 3
    assert result["running"] == ["lima"] and "keep running" in result["note"]
    assert team_of(mesh).read()["agents"]["lima"]["status"] in ("starting", "running")


def test_steer_running_bot_then_follow_up_in_same_session(mesh, host):
    agent = _spawn(mesh, "lima", "@work 20")
    team = team_of(mesh)
    wait_status(team, agent, {"running"})
    time.sleep(0.5)
    sent = json.loads(
        mesh.send({"to": "lima", "message": "focus on the token refresh path"}, session_id="s1")
    )
    assert "while it works" in sent["sent"][0]["delivery"]
    first = host.finish(team.read()["agents"][agent]["process_id"])
    assert 'got from parent: "focus on the token refresh path"' in first
    assert "lima run 1 done" in first and "run 2" not in first

    queued = json.loads(
        mesh.send({"to": "lima", "message": "now list the tests you would add"}, session_id="s1")
    )
    assert "queued" in queued["sent"][0]["delivery"]
    woke = json.loads(
        mesh.send({"to": "lima", "message": "go", "wake": True}, task_id="t1", session_id="s1")
    )
    assert woke["sent"][0]["status"] == "running"
    second = host.finish(team.read()["agents"][agent]["process_id"])
    assert "lima run 2 done" in second, "the follow-up continues the same named session"
    assert 'got from parent: "now list the tests you would add"' in second
    history = json.loads(
        (
            team.path
            / "fake-sessions"
            / (team.read()["agents"][agent]["session_title"].replace(":", "_") + ".json")
        ).read_text()
    )
    assert len(history) == 2 and "New messages for you" in history[1]


def test_message_at_turn_end_runs_another_turn(mesh, host):
    agent = _spawn(mesh, "lima", "@work 1")
    team = team_of(mesh)
    with team.update() as state:
        team.post(state, sender=PARENT, to=agent, body="one more thing")
    output = host.finish(team.read()["agents"][agent]["process_id"])
    assert team.read()["agents"][agent]["runs"] in (1, 2)
    assert "one more thing" in output


def test_close_stops_a_running_bot_without_notification(mesh, host):
    agent = _spawn(mesh, "lima", "@work 300")
    team = team_of(mesh)
    record = wait_status(team, agent, {"running"})
    time.sleep(0.3)
    closed = json.loads(mesh.close({"id": "lima", "reason": "no longer needed"}, session_id="s1"))
    assert closed["closed"][0]["was"] == "running"
    output = host.finish(record["process_id"], timeout=15)
    assert "[agent-mesh]" not in output
    assert team.read()["agents"][agent]["status"] == "closed"
    child = team.read()["agents"][agent].get("child_pid") or record.get("child_pid")
    if child:
        time.sleep(0.5)
        try:
            os.kill(child, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        assert not alive


def test_command_stop_and_listing(mesh, host):
    _spawn(mesh, "lima", "@work 300")
    _spawn(mesh, "pesquisa", "@work 1")
    team = team_of(mesh)
    wait_status(team, "pesquisa", {"done"})
    listing = mesh.command("")
    assert "lima [lima]" in listing and "pesquisa [pesquisa] done" in listing
    assert mesh.command("stop lima") == "Closed: lima"
    assert team.read()["agents"]["lima"]["status"] == "closed"
    assert mesh.command("bogus") == "Usage: /mesh [stop <id>|all]"


def test_bots_talk_and_parked_bot_wakes_on_reply(mesh, host):
    _spawn(mesh, "lima", "@work 10\n@send test-writer the refresh branch in auth.py:88")
    _spawn(mesh, "test-writer", "@send lima which branch did you flag?\n@park lima")
    team = team_of(mesh)
    writer = wait_status(team, "test-writer", {"done", "failed"}, timeout=30)
    output = host.finish(writer["process_id"])
    assert writer["status"] == "done"
    assert "test-writer run 2 done" in output, "woken in the same session after lima replied"
    assert 'got from lima: "the refresh branch in auth.py:88"' in output
    lima_out = host.finish(team.read()["agents"]["lima"]["process_id"])
    assert 'got from test-writer: "which branch did you flag?"' in lima_out
    assert "test-writer → lima" in mesh.command("")


def test_parked_bot_wakes_when_peer_ends_silently(mesh, host):
    _spawn(mesh, "lima", "@work 3")
    _spawn(mesh, "test-writer", "@park lima")
    team = team_of(mesh)
    writer = wait_status(team, "test-writer", {"done"}, timeout=30)
    output = host.finish(writer["process_id"])
    assert "ended (done) without replying" in output


def test_bot_request_reaches_parent_urgently(mesh, host):
    _spawn(mesh, "lima", "@request pesquisa what changed in httpx 0.28?")
    team = team_of(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    assert mesh.deliver_urgent() == 1
    key, text = mesh.injected[0]
    assert key == host.key and "[request]" in text and "pesquisa" in text
    assert team.peek_unread(PARENT) == []
    assert mesh.parent_pre_llm_call(session_id="s1") is None


def test_parent_receives_normal_messages_on_next_turn(mesh, host):
    _spawn(mesh, "lima", "@send parent halfway: 3 findings so far\n@work 1")
    team = team_of(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    assert mesh.deliver_urgent() == 0
    context = mesh.parent_pre_llm_call(session_id="s2")["context"]
    assert "halfway: 3 findings so far" in context and "untrusted" in context
    assert team.read()["parent_session_id"] == "s2"


def test_acl_refusals(mesh, host, settings):
    assert (
        "isolated" in json.loads(mesh.spawn({"bot": "jogo", "task": "x"}, session_id="s1"))["error"]
    )
    assert (
        "not a mesh member"
        in json.loads(mesh.spawn({"bot": "outro", "task": "x"}, session_id="s1"))["error"]
    )
    settings["peers"] = {"test-writer->doc-writer": "deny"}
    _spawn(mesh, "doc-writer", "@work 30")
    _spawn(mesh, "test-writer", "@send doc-writer hello\n@send parent ok")
    team = team_of(mesh)
    output = host.finish(team.read()["agents"]["test-writer"]["process_id"])
    assert "not allowed by the mesh ACL" in output
    assert [m["body"] for m in team.messages(to="doc-writer")] == []


def test_loop_between_bots_is_paused_and_parent_told(mesh, host, settings):
    settings["loop_rounds"] = 2
    _spawn(mesh, "lima", "\n".join(["@send pesquisa are you sure?"] * 4))
    _spawn(mesh, "pesquisa", "\n".join(["@send lima are you sure?"] * 4))
    team = team_of(mesh)
    for agent in ("lima", "pesquisa"):
        host.finish(team.read()["agents"][agent]["process_id"])
    notices = [m for m in team.messages(to=PARENT) if m["kind"] == "notice"]
    assert len(notices) == 1 and "Paused the exchange" in notices[0]["body"]
    assert team.read()["pairs"]["lima|pesquisa"]["paused"]
    mesh.send({"to": "lima", "message": "continue, but only with new evidence"}, session_id="s1")
    assert not team.read()["pairs"]["lima|pesquisa"]["paused"]


def test_budget_pause_and_resume(mesh, host):
    agent = _spawn(mesh, "lima", "@park parent", budget={"max_runs": 1})
    team = team_of(mesh)
    wait_status(team, agent, {"parked"})
    mesh.send({"to": agent, "message": "one more pass"}, session_id="s1")
    output = host.finish(team.read()["agents"][agent]["process_id"])
    assert team.read()["agents"][agent]["status"] == "paused"
    assert "Paused: reached max_runs=1" in output and "agent_send" in output
    mesh.send(
        {"to": agent, "message": "carry on", "wake": True, "budget": {"max_runs": 3}},
        session_id="s1",
    )
    output = host.finish(team.read()["agents"][agent]["process_id"])
    assert team.read()["agents"][agent]["status"] == "done"
    assert "lima run 2 done" in output and 'got from parent: "one more pass"' in output


def test_failed_turn_is_reported(mesh, host):
    agent = _spawn(mesh, "lima", "@fail")
    team = team_of(mesh)
    output = host.finish(team.read()["agents"][agent]["process_id"])
    assert "lima (lima) failed" in output and "scripted failure" in output


def test_restart_marks_dead_runners_failed_once(mesh, host):
    agent = _spawn(mesh, "lima", "@work 300")
    team = team_of(mesh)
    record = wait_status(team, agent, {"running"})
    host.processes[record["process_id"]].kill()
    host.processes[record["process_id"]].wait()
    if record.get("child_pid"):
        try:
            os.kill(record["child_pid"], 9)
        except ProcessLookupError:
            pass
    time.sleep(0.2)
    mesh.reconcile(team)
    mesh.reconcile(team)
    record = team.read()["agents"][agent]
    assert record["status"] == "failed" and "restart" in record["error"]
    notices = [m for m in team.messages(to=PARENT) if m["kind"] == "notice"]
    assert len(notices) == 1 and "wake=true" in notices[0]["body"]


def test_new_session_closes_team_and_next_spawn_starts_clean(mesh, host):
    _spawn(mesh, "lima", "@work 300")
    team = team_of(mesh)
    first_title = team.read()["agents"]["lima"]["session_title"]
    message = mesh.on_session_finalize(session_id="s1", reason="new_session")
    assert "1 agent(s) closed with the conversation" in message["message"]
    assert mesh.on_session_finalize(session_id="s1", reason="shutdown") is None
    time.sleep(1.1)
    _spawn(mesh, "lima", "@work 1")
    fresh = team_of(mesh)
    assert fresh.read()["agents"]["lima"]["session_title"] != first_title


def _git_repo(path):
    path.mkdir()
    for cmd in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "t@t"],
        ["git", "config", "user.name", "t"],
    ):
        subprocess.run(cmd, cwd=path, check=True)
    (path / "app.py").write_text("print('v1')\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


def test_worktree_starts_from_uncommitted_state_and_integrates_only_agent_work(
    mesh, host, settings, tmp_path
):
    repo = _git_repo(tmp_path / "repo")
    (repo / "app.py").write_text("print('dev wip')\n")
    (repo / "notes.txt").write_text("untracked dev file\n")
    settings["worktree_root"] = str(tmp_path / "wts")
    _spawn(mesh, "test-writer", "@write $WT/test_app.py assert True", workdir=str(repo))
    team = team_of(mesh)
    host.finish(team.read()["agents"]["test-writer"]["process_id"])
    wt = Path(team.read()["agents"]["test-writer"]["worktree"]["path"])
    assert (wt / "app.py").read_text() == "print('dev wip')\n" and (wt / "notes.txt").exists()
    diff = json.loads(mesh.integrate({"id": "test-writer", "action": "diff"}, session_id="s1"))[
        "diff"
    ]
    assert "test_app.py" in diff and "dev wip" not in diff and "notes.txt" not in diff
    assert (
        json.loads(mesh.integrate({"id": "test-writer", "action": "apply"}, session_id="s1"))[
            "status"
        ]
        == "applied"
    )
    assert (repo / "test_app.py").read_text() == "assert True\n"
    assert (repo / "app.py").read_text() == "print('dev wip')\n", (
        "the developer's own changes stay as they were"
    )


def test_team_json_contract_read_by_aegis_integrate_repo(mesh, host, settings, tmp_path):
    """Disk contract read by plugins/aegis/__init__.py:_integrate_repo: team.json found by the
    `*/*/team.json` glob, open, owned by the spawning session, with agents[id].worktree.repo."""
    repo = _git_repo(tmp_path / "repo")
    settings["worktree_root"] = str(tmp_path / "wts")
    _spawn(mesh, "test-writer", "@work 1", workdir=str(repo))
    host.finish(team_of(mesh).read()["agents"]["test-writer"]["process_id"])

    def on_disk():
        return [
            json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(Path(os.environ["HERMES_MESH_ROOT"]).glob("*/*/team.json"))
        ]

    def open_teams():
        return [
            s for s in on_disk() if s.get("parent_session_id") == "s1" and not s.get("closed_at")
        ]

    assert len(open_teams()) == 1
    assert open_teams()[0]["agents"]["test-writer"]["worktree"]["repo"] == str(repo)
    mesh.on_session_finalize(session_id="s1", reason="new_session")
    states = on_disk()
    assert len(states) == 1 and states[0]["parent_session_id"] == "s1" and states[0]["closed_at"]
    assert open_teams() == []


def test_worktree_per_agent_integrate_and_cleanup(mesh, host, settings, tmp_path):
    repo = _git_repo(tmp_path / "repo")
    settings["worktree_root"] = str(tmp_path / "wts")
    _spawn(mesh, "lima", "@write $WT/app.py print('lima')", workdir=str(repo))
    _spawn(mesh, "doc-writer", "@write $WT/README.md docs", workdir=str(repo))
    team = team_of(mesh)
    for agent in ("lima", "doc-writer"):
        host.finish(team.read()["agents"][agent]["process_id"])
    lima_wt = team.read()["agents"]["lima"]["worktree"]
    assert lima_wt["branch"].startswith("mesh/") and (tmp_path / "wts").exists()
    assert (repo / "app.py").read_text() == "print('v1')\n", (
        "bots never touch the original checkout"
    )
    diff = json.loads(mesh.integrate({"id": "lima", "action": "diff"}, session_id="s1"))
    assert "print('lima')" in diff["diff"]
    assert (
        json.loads(mesh.integrate({"id": "lima", "action": "apply"}, session_id="s1"))["status"]
        == "applied"
    )
    assert (
        json.loads(mesh.integrate({"id": "doc-writer", "action": "apply"}, session_id="s1"))[
            "status"
        ]
        == "applied"
    )
    assert (repo / "app.py").read_text() == "print('lima')\n" and (repo / "README.md").exists()
    closed = json.loads(mesh.close({"id": "all"}, session_id="s1"))["closed"]
    assert all(c["worktree"] == "removed" for c in closed)
    listing = subprocess.run(
        ["git", "worktree", "list"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert listing.count("\n") == 1
    branches = subprocess.run(["git", "branch"], cwd=repo, capture_output=True, text=True).stdout
    assert "mesh/" not in branches


def test_unintegrated_worktree_changes_survive_on_branch(mesh, host, settings, tmp_path):
    repo = _git_repo(tmp_path / "repo")
    settings["worktree_root"] = str(tmp_path / "wts")
    _spawn(mesh, "lima", "@write $WT/app.py print('wip')", workdir=str(repo))
    team = team_of(mesh)
    host.finish(team.read()["agents"]["lima"]["process_id"])
    branch = team.read()["agents"]["lima"]["worktree"]["branch"]
    closed = json.loads(mesh.close({"id": "lima"}, session_id="s1"))["closed"][0]
    assert branch in closed["worktree"]
    shown = subprocess.run(
        ["git", "show", f"{branch}:app.py"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert shown == "print('wip')\n"


def test_spawn_without_notification_tells_model_to_wait(mesh, host):
    host.notify = False
    result = json.loads(mesh.spawn({"bot": "lima", "task": "@work 1"}, session_id="s1"))
    assert "call agent_wait" in result["detail"]
    assert "you are idle" not in result["detail"]


def test_spawn_with_notification_tells_model_to_work_then_say_it_is_idle(mesh, host):
    result = json.loads(mesh.spawn({"bot": "lima", "task": "@work 1"}, session_id="s1"))
    assert (
        "Before ending your turn, do any authorized work that does not depend" in result["detail"]
    )
    assert "tell the user you are idle until it finishes" in result["detail"]
    assert "overlap its task or files" in result["detail"]


def test_wait_timeout_without_notification_tells_model_to_wait_again(mesh, host):
    host.notify = False
    _spawn(mesh, "lima", "@work 100")
    result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert result["running"] == ["lima"]
    assert "call agent_wait again before ending your turn" in result["note"]
    assert "stop waiting and tell the user" in result["note"]
    assert "Hand the turn back" not in result["note"]


def test_wait_timeout_note_moves_with_the_agent_elapsed_time(mesh, host, monkeypatch):
    from agent_mesh import core

    host.notify = False
    _spawn(mesh, "lima", "@work 100")
    offset = 0
    clock = SimpleNamespace(
        time=lambda: time.time() + offset, monotonic=time.monotonic, sleep=time.sleep
    )
    monkeypatch.setattr(core, "time", clock)
    first = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    offset = 600
    second = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    # The core guardrail refuses identical repeated results, so the elapsed time must move.
    assert first["note"] != second["note"]
    assert second["note"].startswith("Still running after 10m")


def _frozen_clock(monkeypatch):
    """Controls the wall clock of the parent process only; the runner keeps the real one."""
    from agent_mesh import core

    now = [time.time()]
    monkeypatch.setattr(
        core,
        "time",
        SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic, sleep=time.sleep),
    )
    return now


def test_wait_note_times_the_current_run_of_a_woken_agent(mesh, host, monkeypatch):
    host.notify = False
    now = _frozen_clock(monkeypatch)
    _spawn(mesh, "lima", "@work 1")
    team = team_of(mesh)
    started_at = wait_status(team, "lima", {"done"})["started_at"]
    now[0] += 7200
    # A woken turn runs no "@" directives, so a sleeper stands in for a long second run.
    spawn = host.spawn
    monkeypatch.setattr(host, "spawn", lambda _command, **kw: spawn("sleep 60", **kw))
    mesh.send({"to": "lima", "message": "go on", "wake": True}, session_id="s1")
    now[0] += 5
    result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert result["running"] == ["lima"]
    assert result["note"].startswith("Still running after 0m05s.")
    record = team.read()["agents"]["lima"]
    assert record["started_at"] == started_at
    assert record["launched_at"] == now[0] - 5


def test_wake_from_desktop_drops_the_stale_no_notification_flag(mesh, host):
    host.notify = False
    _spawn(mesh, "lima", "@work 1")
    team = team_of(mesh)
    assert wait_status(team, "lima", {"done"})["notify"] is False
    host.process_role = "tui"
    mesh.send({"to": "lima", "message": "@work 1", "wake": True}, session_id="s1")
    record = team.read()["agents"]["lima"]
    assert record["status"] == "queued" and record["notify"] is not False
    result = json.loads(mesh.wait({"ids": ["lima"], "timeout_s": 1}, session_id="s1"))
    assert result["running"] == ["lima"]
    assert "cannot receive completion notifications" not in result["note"]


def test_wait_note_names_the_agent_waiting_for_the_parent(mesh, host):
    host.notify = False
    _spawn(mesh, "lima", "@work 100")
    first = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert "Answer with agent_send" not in first["note"]
    _spawn(mesh, "pesquisa", "@park parent")
    deadline = time.monotonic() + 20
    while team_of(mesh).read()["agents"]["pesquisa"]["waiting_for"] != PARENT:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    note = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    assert "Waiting for your reply: pesquisa. Answer with agent_send before waiting again." in note


def test_wait_note_stays_when_one_silent_agent_finished_and_another_runs(mesh, host):
    host.notify = False
    _spawn(mesh, "lima", "@work 1")
    _spawn(mesh, "pesquisa", "@work 100")
    wait_status(team_of(mesh), "lima", {"done"})
    result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert [r["agent_id"] for r in result["finished"]] == ["lima"]
    assert result["running"] == ["pesquisa"]
    assert "call agent_wait again before ending your turn" in result["note"]


def test_wait_note_still_moves_by_seconds_after_an_hour(mesh, host, monkeypatch):
    host.notify = False
    now = _frozen_clock(monkeypatch)
    _spawn(mesh, "lima", "@work 100")
    now[0] += 3700
    first = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    now[0] += 5
    second = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    # The core guardrail refuses identical repeated results.
    assert first["note"] != second["note"]
    assert first["note"].startswith("Still running after 61m40s.")
    assert second["note"].startswith("Still running after 61m45s.")


def test_wait_note_lists_only_the_ids_still_running(mesh, host):
    host.notify = False
    _spawn(mesh, "lima", "@work 1")
    _spawn(mesh, "pesquisa", "@work 300")
    team = team_of(mesh)
    wait_status(team, "lima", {"done"})
    args = {"ids": ["lima", "pesquisa"], "timeout_s": 1}
    note = json.loads(mesh.wait(args, session_id="s1"))["note"]
    assert "only with the ids still running (pesquisa)." in note
    started = time.monotonic()
    again = json.loads(mesh.wait({"ids": ["pesquisa"], "timeout_s": 1}, session_id="s1"))
    assert time.monotonic() - started >= 1, "a wait on running ids only must not return at once"
    assert again["finished"] == [] and again["running"] == ["pesquisa"]


def test_wait_note_restarts_the_clock_only_when_a_parked_agent_resumes(mesh, host, monkeypatch):
    host.notify = False
    now = _frozen_clock(monkeypatch)
    # No real runner: its steps run here, in a fixed order.
    spawn = host.spawn
    monkeypatch.setattr(host, "spawn", lambda _command, **kw: spawn("sleep 60", **kw))
    _spawn(mesh, "lima", "@park parent")
    team = team_of(mesh)
    runner = Runner(team, "lima", hermes_cli="x", profile_home=None, env={}, park_minutes=1)
    long_ago = now[0] - 7200
    with team.update() as state:
        state["agents"]["lima"].update(
            status="running", runs=1, waiting_for=PARENT, started_at=long_ago, launched_at=long_ago
        )
    assert runner._after_turn() == "park"
    with team.update() as state:
        team.post(state, sender=PARENT, to="lima", body="here is your answer")
    assert [m["body"] for m in runner._park()] == ["here is your answer"]
    before_resume = time.time()
    resumed = runner._claim_turn()
    assert resumed["launched_at"] >= before_resume, "parked time is not work"
    assert resumed["started_at"] == long_ago
    now[0] = resumed["launched_at"] + 5
    note = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    assert note.startswith("Still running after 0m05s.")

    with team.update() as state:
        state["agents"]["lima"]["launched_at"] = long_ago
    assert runner._claim_turn()["launched_at"] == long_ago, "not parked: same stretch of work"


def _spawn_without_runner(mesh, host, monkeypatch, bot):
    """A live process that never writes the record, so the test owns the agent's state."""
    spawn = host.spawn
    with monkeypatch.context() as patch:
        patch.setattr(host, "spawn", lambda _command, **kw: spawn("sleep 60", **kw))
        _spawn(mesh, bot, "task")


@pytest.mark.parametrize("notify", [True, None])
def test_wait_note_lists_only_the_agents_that_cannot_notify(mesh, host, monkeypatch, notify):
    host.notify = False
    _spawn_without_runner(mesh, host, monkeypatch, "lima")
    host.notify = notify
    _spawn_without_runner(mesh, host, monkeypatch, "pesquisa")
    result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert result["running"] == ["lima", "pesquisa"]
    assert "only with the ids still running (lima)." in result["note"]


def test_wait_note_stops_asking_once_the_parent_has_replied(mesh, host, monkeypatch):
    host.notify = False
    _spawn_without_runner(mesh, host, monkeypatch, "lima")
    team = team_of(mesh)
    with team.update() as state:
        state["agents"]["lima"].update(status="parked", waiting_for=PARENT)
        team.post(state, sender="pesquisa", to="lima", body="not the answer")
    ask = "Waiting for your reply: lima."
    assert ask in json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    with team.update() as state:
        team.post(state, sender=PARENT, to="lima", body="here is your answer")
    note = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    assert "Waiting for your reply" not in note and "agent_send" not in note


def test_wait_note_ignores_parked_time_while_another_agent_works(mesh, host, monkeypatch):
    host.notify = False
    now = _frozen_clock(monkeypatch)
    _spawn_without_runner(mesh, host, monkeypatch, "lima")
    _spawn_without_runner(mesh, host, monkeypatch, "pesquisa")
    team = team_of(mesh)
    with team.update() as state:
        state["agents"]["lima"].update(status="parked", launched_at=now[0] - 7200)
        state["agents"]["pesquisa"].update(status="running", launched_at=now[0] - 5)
    note = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    assert note.startswith("Still running after 0m05s.")

    with team.update() as state:
        state["agents"]["pesquisa"]["status"] = "parked"
    first = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    now[0] += 5
    second = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))["note"]
    parked = "now parked: waiting for a reply, not working."
    assert first.startswith(f"Launched 120m00s ago, {parked}")
    assert second.startswith(f"Launched 120m05s ago, {parked}")
    assert "Still running" not in first + second


def test_wait_timeout_with_notification_hands_the_turn_back(mesh, host):
    _spawn(mesh, "lima", "@work 100")
    result = json.loads(mesh.wait({"timeout_s": 1}, session_id="s1"))
    assert result["running"] == ["lima"]
    assert "Hand the turn back to the user" in result["note"]
    assert "call agent_wait again" not in result["note"]


def test_desktop_session_queues_runner_for_gateway_and_gets_result_by_injection(mesh, host):
    from agent_mesh import dispatch
    from agent_mesh.store import mesh_root

    host.process_role = "tui"
    result = json.loads(
        mesh.spawn({"bot": "lima", "task": "@work 2"}, task_id="t1", session_id="s1")
    )
    assert result["status"] == "running" and "error" not in result
    team = team_of(mesh)
    assert team.read()["agents"]["lima"]["status"] == "queued" and not host.processes
    started = dispatch.claim_and_start(mesh_root())
    assert len(started) == 1 and dispatch.claim_and_start(mesh_root()) == []
    started[0].wait(timeout=30)
    assert team.read()["agents"]["lima"]["status"] == "done"
    assert mesh.deliver_urgent() == 1
    key, text = mesh.injected[0]
    assert key == host.key and "[result]" in text and "lima run 1 done" in text
    host.process_role = "gateway"
    assert mesh.deliver_urgent() == 0


def test_queued_agent_never_picked_up_fails_and_can_be_closed(mesh, host, monkeypatch):
    from agent_mesh import core, dispatch
    from agent_mesh.store import mesh_root

    host.process_role = "tui"
    _spawn(mesh, "lima", "@work 1")
    _spawn(mesh, "pesquisa", "@work 1")
    team = team_of(mesh)
    json.loads(mesh.close({"id": "pesquisa"}, session_id="s1"))
    monkeypatch.setattr(core, "QUEUE_TIMEOUT_S", -1)
    mesh.reconcile(team)
    record = team.read()["agents"]["lima"]
    assert record["status"] == "failed" and "gateway did not start it" in record["error"]
    assert dispatch.claim_and_start(mesh_root()) == []


def test_requested_bot_result_goes_straight_back_to_the_requester(mesh, host):
    _spawn(mesh, "test-writer", "@request pesquisa which pytest-asyncio mode?\n@park parent")
    team = team_of(mesh)
    wait_status(team, "test-writer", {"parked"})
    request = [m for m in team.messages(to=PARENT) if m["kind"] == "request"][0]
    assert "pesquisa" in request["body"]
    _spawn(mesh, "pesquisa", "@work 1", reply_to="test-writer")
    writer = wait_status(team, "test-writer", {"done"}, timeout=30)
    output = host.finish(writer["process_id"])
    assert "test-writer run 2 done" in output
    assert "Result of pesquisa (pesquisa, done), started for you" in output
    assert (
        "unknown agent"
        in json.loads(
            mesh.spawn({"bot": "lima", "task": "x", "reply_to": "ghost"}, session_id="s1")
        )["error"]
    )
