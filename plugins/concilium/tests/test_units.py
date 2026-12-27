from __future__ import annotations

import os
import sys
import threading

import pytest

from agent_mesh import acl, progress
from agent_mesh import runner as runner_mod
from agent_mesh.runner import Runner, initial_query
from agent_mesh.store import PARENT, Team, new_agent_record, unique_agent_id


def test_acl_members_isolated_and_peer_rules():
    rules = acl.normalize(
        {
            "members": ["lima", "pesquisa", "jogo"],
            "isolated": ["jogo"],
            "peers": {"lima->pesquisa": "deny", "bad": "allow"},
        }
    )
    assert rules["members"] == ["lima", "pesquisa"]
    assert acl.spawn_error(rules, "jogo") and "isolated" in acl.spawn_error(rules, "jogo")
    assert "not a mesh member" in acl.spawn_error(rules, "novo")
    assert acl.spawn_error(rules, "lima") is None
    assert acl.can_talk(rules, PARENT, "lima") and acl.can_talk(rules, "lima", PARENT)
    assert not acl.can_talk(rules, "lima", "pesquisa")
    assert acl.can_talk(rules, "pesquisa", "lima")
    assert not acl.can_talk(rules, "jogo", "lima") and not acl.can_talk(rules, PARENT, "jogo")


def test_budget_merge_and_limits():
    budget = progress.merge_budget(
        {"max_runs": 5}, {"max_minutes": 45, "max_messages": None, "junk": 1}
    )
    assert budget == {"max_runs": 5, "max_messages": None, "max_turns": None, "max_minutes": 45.0}
    record = {"budget": budget, "runs": 5, "sent": 10_000, "started_at": 1000.0}
    assert not progress.runs_left(record)
    assert progress.messages_left(record)
    assert progress.seconds_left(record, now=1000.0 + 44 * 60) == 60.0


def _team_with(tmp_path, *agents):
    team = Team(tmp_path / "t")
    with team.update() as state:
        for agent_id in agents:
            state["agents"][agent_id] = new_agent_record(
                agent_id=agent_id, bot=agent_id, task="x", budget={}, workdir=None
            )
    return team


def test_loop_pauses_only_without_progress(tmp_path):
    team = _team_with(tmp_path, "a", "b")
    with team.update() as state:
        reasons = [
            progress.note_bot_message(state, s, r, "can you check the config file again?", None)
            for s, r in [("a", "b"), ("b", "a")] * 3
        ]
    assert reasons[-1] and "no tool work" in reasons[-1]
    with team.update() as state:
        assert progress.resume_pairs(state, "b") == ["a|b"]
        reasons = []
        for _ in range(6):
            state["agents"]["a"]["progress_tools"] += 1
            state["agents"]["b"]["progress_tools"] += 1
            reasons.append(
                progress.note_bot_message(
                    state, "a", "b", "can you check the config file again?", None
                )
            )
            reasons.append(
                progress.note_bot_message(
                    state, "b", "a", "can you check the config file again?", None
                )
            )
    assert not any(reasons), "work between messages is progress"


def test_new_content_is_progress(tmp_path):
    team = _team_with(tmp_path, "a", "b")
    with team.update() as state:
        reasons = [
            progress.note_bot_message(
                state, "a", "b", f"finding {i}: line {i * 37} uses {i}x memory", None
            )
            for i in range(8)
        ]
    assert not any(reasons)


def test_mailbox_cursors_and_concurrent_writers(tmp_path):
    team = _team_with(tmp_path, "a", "b")

    def writer(sender: str) -> None:
        for i in range(50):
            with team.update() as state:
                team.post(state, sender=sender, to=PARENT, body=f"{sender}-{i}")

    threads = [threading.Thread(target=writer, args=(s,)) for s in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    messages = team.take_unread(PARENT)
    assert len(messages) == 100
    assert [m["seq"] for m in messages] == list(range(1, 101))
    assert team.take_unread(PARENT) == []


def test_unique_agent_ids():
    state = {"agents": {"lima": {}, "lima-2": {}}}
    assert unique_agent_id(state, "Lima") == "lima-3"
    assert unique_agent_id(state, "parent") == "parent-2"
    assert unique_agent_id(state, "Revisor de Código!") == "revisor-de-c-digo"


def _runner_with_team(tmp_path) -> tuple[Team, Runner]:
    team = Team(tmp_path / "t")
    return team, Runner(team, "a", hermes_cli="x", profile_home=None, env={}, park_minutes=1)


def test_keep_result_writes_the_first_result_as_is(tmp_path):
    """Covers: first result of an agent (nothing stored yet) is written verbatim.
    Failure path: if ``previous`` were read as non-empty, the fresh result would be polluted with
    the "--- previous result of this agent ---" separator."""
    team, runner = _runner_with_team(tmp_path)
    runner._keep_result("resposta completa do agente")
    assert team.read_result("a") == "resposta completa do agente"


def test_keep_result_keeps_the_previous_answer_when_the_new_one_is_much_shorter(tmp_path):
    """Covers: a resumed run answering with much less than the stored result must not erase it.
    Failure path: without the size guard the long stored answer would be overwritten and lost."""
    team, runner = _runner_with_team(tmp_path)
    previous = "R" * 200
    team.write_result("a", previous)
    runner._keep_result("nova")
    assert team.read_result("a") == f"nova\n\n--- previous result of this agent ---\n{previous}"


def test_keep_result_replaces_the_previous_answer_when_the_new_one_is_comparable(tmp_path):
    """Covers: a new answer of comparable size replaces the stored one, and an identical answer is
    not duplicated. Failure path: keeping both here would leave the agent with a stale answer glued
    to the current one."""
    team, runner = _runner_with_team(tmp_path)
    previous = "R" * 200
    team.write_result("a", previous)
    runner._keep_result("N" * 100)  # exactly half: not "much shorter", so it replaces
    assert team.read_result("a") == "N" * 100
    team.write_result("a", previous)
    runner._keep_result(previous)
    assert team.read_result("a") == previous
    assert "--- previous result of this agent ---" not in team.read_result("a")


def test_keep_result_never_lets_an_empty_reply_erase_the_stored_result(tmp_path):
    """Covers: a turn that produces no output keeps the stored answer (the runner calls
    ``_keep_result(out.strip())`` on every turn, empty output included).
    Failure path: an empty reply wiping the result would lose the agent's only answer."""
    team, runner = _runner_with_team(tmp_path)
    previous = "R" * 200
    team.write_result("a", previous)
    runner._keep_result("")
    assert previous in team.read_result("a")


def _argv_of(tmp_path, **record) -> list[str]:
    _, runner = _runner_with_team(tmp_path)
    base = {
        "bot": "b",
        "session_title": "T",
        "session_id": None,
        "budget": {"max_turns": 7, "max_minutes": 10},
    }
    return runner._argv({**base, **record}, tmp_path / "q.md")


def test_argv_first_run_freezes_the_whole_budget(tmp_path):
    argv = _argv_of(tmp_path)
    assert argv[argv.index("--max-turns") + 1] == "7"
    assert argv[argv.index("--run-budget") + 1] == "600"


def test_argv_first_run_budget_ignores_elapsed_time(tmp_path):
    argv = _argv_of(tmp_path, started_at=1.0)
    assert argv[argv.index("--run-budget") + 1] == "600"


_WORKTREE = {"path": "/w/t", "branch": "b"}


def _query(monkeypatch, scratch, **extra) -> str:
    if scratch is None:
        monkeypatch.delenv("AEGIS_SCRATCH_DIRS", raising=False)
    else:
        monkeypatch.setenv("AEGIS_SCRATCH_DIRS", scratch)
    return initial_query({"id": "ag-1", "task": "do X", **extra})


@pytest.mark.parametrize(
    "extra", [{"worktree": _WORKTREE}, {"workdir": "/w/d"}, {}], ids=["worktree", "workdir", "bare"]
)
def test_initial_query_points_scratch_folder_under_first_dir(monkeypatch, extra):
    lines = [
        ln
        for ln in _query(monkeypatch, "/a/scratch", **extra).splitlines()
        if "/a/scratch/ag-1/" in ln
    ]
    assert len(lines) == 1


def test_initial_query_uses_first_of_several_scratch_dirs(monkeypatch):
    text = _query(monkeypatch, os.pathsep.join(["/a/scratch", "/b/other"]), worktree=_WORKTREE)
    assert "/a/scratch/ag-1/" in text and "/b/other" not in text


@pytest.mark.parametrize("scratch", [None, ""], ids=["unset", "empty"])
@pytest.mark.parametrize(
    "extra", [{"worktree": _WORKTREE}, {"workdir": "/w/d"}], ids=["worktree", "workdir"]
)
def test_initial_query_without_scratch_dirs_adds_no_line(monkeypatch, scratch, extra):
    text = _query(monkeypatch, scratch, **extra)
    assert "ag-1/" not in text and text == _query(monkeypatch, None, **extra)
    assert text.startswith("do X\n\n") and text.endswith("final result for the main assistant.")


def test_argv_known_session_sends_the_current_budget_with_update_limits(tmp_path):
    argv = _argv_of(tmp_path, session_id="sid", budget={"max_turns": 9, "max_minutes": 20})
    assert argv[argv.index("--max-turns") + 1] == "9"
    assert argv[argv.index("--run-budget") + 1] == "1200"
    assert argv[-1] == "--update-limits"


def _assert_host_argv(argv: list[str]) -> None:
    assert argv[:5] == [sys.executable, "-m", "hermes_cli.main", "-p", "b"]


def test_argv_without_hermes_cli_runs_the_host_python(tmp_path):
    runner = Runner(
        Team(tmp_path / "t"), "a", hermes_cli=None, profile_home=None, env={}, park_minutes=1
    )
    _assert_host_argv(runner._argv({"bot": "b", "session_title": "T"}, tmp_path / "q.md"))


def test_argv_with_hermes_cli_still_uses_it(tmp_path):
    assert _argv_of(tmp_path)[0] == "x"


def test_main_without_hermes_cli_flag_builds_the_host_argv(tmp_path, monkeypatch):
    seen = []

    class Spy(Runner):
        def run(self):
            seen.append(self._argv({"bot": "b", "session_title": "T"}, tmp_path / "q.md"))
            return 0

    monkeypatch.setattr(runner_mod, "Runner", Spy)
    assert runner_mod.main(["--team", str(tmp_path / "t"), "--agent", "a", "--plain-env"]) == 0
    _assert_host_argv(seen[0])


def test_argv_without_budget_sends_no_limits(tmp_path):
    argv = _argv_of(tmp_path, session_id="sid", budget={})
    assert not {"--max-turns", "--run-budget", "--update-limits"} & set(argv)


@pytest.mark.parametrize("cut", [1, 2], ids=["first_byte", "second_byte"])
def test_mailbox_line_cut_inside_a_character_keeps_the_whole_messages(tmp_path, cut):
    team = _team_with(tmp_path, "a")
    with team.update() as state:
        for body in ("first", "segundo €"):
            team.post(state, sender="a", to="parent", body=body)
    with open(team.mailbox_file, "ab") as fh:
        fh.write(b'{"seq": 3, "body": "' + "€".encode()[:cut])

    assert [m["body"] for m in team.messages()] == ["first", "segundo €"]


def test_mailbox_body_with_a_unicode_line_separator_comes_back_whole(tmp_path):
    team = _team_with(tmp_path, "a")
    body = "before\u2028after"
    with team.update() as state:
        team.post(state, sender="a", to="parent", body=body)

    assert [m["body"] for m in team.messages()] == [body]


@pytest.mark.parametrize("reader", [PARENT, "lima"])
def test_post_after_a_failed_update_is_read_once(tmp_path, reader):
    team = _team_with(tmp_path, "lima")

    def post(state, body):
        team.post(state, sender="pesquisa", to=reader, body=body)

    with pytest.raises(OSError), team.update() as state:
        post(state, "orphan line")
        raise OSError("disk full")
    assert [m["body"] for m in team.take_unread(reader)] == ["orphan line"]
    with team.update() as state:
        post(state, "next post")

    assert [m["body"] for m in team.take_unread(reader)] == ["next post"]
    assert team.take_unread(reader) == []
