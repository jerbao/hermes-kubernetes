"""Result delivery (final_reply, only_a_promise, nudge, failure_detail) and the bot roster.

Each test says what it covers and what breaks it.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest
from test_bot_session_identity import _Ctx, _plugin, _team_with_agent

from agent_mesh.core import PARENT_GUIDANCE, parent_guidance, roster_text
from agent_mesh.host import Host
from agent_mesh.runner import NUDGE_QUERY, Runner, failure_detail, final_reply, only_a_promise

BACKGROUND = "[IMPORTANT: Background process proc_1 completed (exit 0)]"
COMPACTION = "[CONTEXT COMPACTION - earlier turns were summarized]"


def _db(path: Path, rows: list[tuple]) -> Path:
    """rows: (role, content, tool_calls); ids are 1..N in order, session 's'."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, "
        "tool_calls TEXT)"
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, tool_calls) VALUES ('s', ?, ?, ?)", rows
    )
    conn.commit()
    conn.close()
    return path


# ------------------------------------------------------------------ 1. final_reply


def test_final_reply_ignores_assistant_messages_with_tool_calls(tmp_path):
    """Covers: a tool-calling assistant turn is not the answer. Breaks if tool_calls is not checked."""
    db = _db(
        tmp_path / "state.db",
        [
            ("user", "go", None),
            ("assistant", "done", None),
            ("assistant", "calling tool", '[{"id": "1"}]'),
        ],
    )
    assert final_reply(db, "s") == "done"


def test_final_reply_skips_the_acknowledgement_of_a_background_notification(tmp_path):
    """Covers: the real analista-20 case. Breaks if the last assistant message always wins."""
    db = _db(
        tmp_path / "state.db",
        [
            ("user", "go", None),
            ("assistant", "Steps 1 and 2 implemented", None),
            ("user", BACKGROUND, None),
            ("assistant", "This notification only confirms...", None),
        ],
    )
    assert final_reply(db, "s") == "Steps 1 and 2 implemented"


def test_final_reply_keeps_the_ack_when_it_is_the_only_reply(tmp_path):
    """Covers: fallback, a lone reply after a notification is still returned rather than None."""
    db = _db(tmp_path / "state.db", [("user", BACKGROUND, None), ("assistant", "only reply", None)])
    assert final_reply(db, "s") == "only reply"


def test_final_reply_does_not_skip_after_context_compaction(tmp_path):
    """Covers: [CONTEXT COMPACTION is not a notification. Breaks if any synthetic user turn skips."""
    db = _db(
        tmp_path / "state.db",
        [
            ("assistant", "early", None),
            ("user", COMPACTION, None),
            ("assistant", "real answer", None),
        ],
    )
    assert final_reply(db, "s") == "real answer"


def test_final_reply_after_id_drops_old_turns(tmp_path):
    """Covers: only the current turn counts. Breaks if after_id is ignored (old answer leaks)."""
    db = _db(tmp_path / "state.db", [("assistant", "old answer", None), ("user", "again", None)])
    assert final_reply(db, "s", after_id=2) is None
    assert final_reply(db, "s", after_id=0) == "old answer"
    assert final_reply(db, "other") is None


def test_final_reply_missing_db_is_none(tmp_path):
    assert final_reply(tmp_path / "nope.db", "s") is None


# ------------------------------------------------------------------ 3. only_a_promise


@pytest.mark.parametrize(
    "text", ["Let me read the plan...", "Vou rodar os testes", "  I'll check it."]
)
def test_only_a_promise_true(text):
    assert only_a_promise(text)


def test_only_a_promise_false_for_reports_and_empty():
    assert not only_a_promise("")
    assert not only_a_promise("   ")
    assert not only_a_promise(
        "Let me summarize: " + "x" * 500
    )  # long: a report even if it starts so
    assert not only_a_promise("All 5 tests pass.")


# ------------------------------------------------------------------ 5. failure_detail


def test_failure_detail_prefers_provider_error_in_stdout():
    """Covers: the provider's own error beats the stderr banner. Breaks if stderr always wins."""
    out = "working...\nProvider said: HTTP 429 rate-limited"
    assert failure_detail(1, out, "⚠ install out of sync (pnpm...)") == f"exit 1\n{out}"


def test_failure_detail_keeps_stderr_without_provider_error():
    assert failure_detail(1, "plain output", "boom on stderr") == "exit 1\nboom on stderr"
    assert failure_detail(7, "", "") == "exit 7"


def test_failure_detail_ignores_http_code_in_the_middle_of_a_diff():
    """Covers: 'HTTP 404' in a diff must not hide the stderr traceback. Breaks if the regex is unanchored."""
    assert (
        failure_detail(1, "code shows HTTP 404 handling in diff\nmais", "Traceback: KeyError real")
        == "exit 1\nTraceback: KeyError real"
    )


def test_failure_detail_only_looks_at_the_last_12_lines():
    """Covers: a 'Provider said:' further up is old output. Breaks if the whole stdout is scanned."""
    out = "Provider said: HTTP 429\n" + "\n".join(f"line {i}" for i in range(12))
    assert failure_detail(1, out, "Traceback: real") == "exit 1\nTraceback: real"
    inside = (
        "\n".join(f"line {i}" for i in range(11)) + "\nProvider said: HTTP 429"
    )  # 12th from the end
    assert failure_detail(1, "old\n" + inside, "Traceback: real") == f"exit 1\n{inside}"


def test_failure_detail_real_provider_giveup_still_wins():
    """Covers: the real stdout tail (rate-limit banner, blank lines) beats the stderr install banner."""
    out = (
        "diff --git a/x b/x\n+ handles HTTP 404\n\n"
        "⚠ cli-proxy-google rate-limited (retry 3/3)\n\nProvider said: HTTP 429 quota\n\n"
        "Limit resets at 2026-11-21 10:00"
    )
    got = failure_detail(1, out, "⚠ install out of sync (pnpm...)")
    assert (
        "Provider said: HTTP 429" in got
        and "rate-limited" in got
        and "install out of sync" not in got
    )


# The Portuguese lines are data: runner._STDERR_NOISE_RE matches the output of a Hermes with the pt locale.
REAL_BANNERS = (
    "⚠ install out of sync (pnpm: not installed or outdated) — run `hermes update`\n"
    '↻ Sessão retomada local-abc "mesh:x" (1 mensagem do usuário, 282 mensagens no total)\n\n'
    "session_id: local-abc"
)


def test_failure_detail_stderr_with_only_banners_is_just_the_exit_line():
    """Covers: the real banner-only stderr no longer fills the error. Breaks if a noise pattern is lost."""
    assert failure_detail(1, "", REAL_BANNERS) == "exit 1"


# Portuguese banners kept on purpose (same reason as REAL_BANNERS).
@pytest.mark.parametrize(
    "banner",
    [
        "⚠ install out of sync (pnpm: not installed or outdated) — x",
        "↻ Sessão retomada local-abc",
        "↻ Resumed session local-abc",
        "session_id: local-abc",
        "Modelo restaurado da sessão: local-abc",
        "Model restored from session: local-abc",
        "Sessão local-abc encontrada, mas sem mensagens...",
        "Session local-abc found but has no messages...",
    ],
)
def test_failure_detail_each_banner_is_noise(banner):
    assert failure_detail(1, "", banner) == "exit 1"


@pytest.mark.parametrize(
    "line",
    [
        "↻ Switched to fallback: gpt-x (openrouter)",
        "↻ Stream interrupted — requesting continuation (1/4)",
        "↻ model stuck on internal reasoning — switching to fallback provider",
        "↻ Model signaled a tool call but sent none",
    ],
)
def test_failure_detail_keeps_real_diagnostic_lines_starting_with_the_resume_arrow(line):
    """Covers: only the session-resumed banners are noise. Breaks if every '↻ ' line is dropped."""
    assert failure_detail(1, "", f"{line}\nsession_id: local-abc") == f"exit 1\n{line}"


def test_failure_detail_traceback_between_banners_is_the_only_survivor():
    """Covers: noise is dropped line by line, not stderr as a whole."""
    banners = REAL_BANNERS.splitlines()
    err = "\n".join([*banners[:2], "Traceback: KeyError real", *banners[2:]])
    assert failure_detail(1, "", err) == "exit 1\nTraceback: KeyError real"


def test_failure_detail_noise_only_stderr_falls_back_to_stdout():
    assert failure_detail(1, "stdout says why", REAL_BANNERS) == "exit 1\nstdout says why"


def test_failure_detail_signal_kill_is_named():
    """Covers: a negative code is a signal. Breaks if it prints 'exit -9'."""
    assert failure_detail(-9, "", "").startswith("killed by SIGKILL")
    assert failure_detail(-15, "", "bye") == "killed by SIGTERM\nbye"


# ------------------------------------------------------------------ 2 + 4. Runner


def _runner(tmp_path, monkeypatch, replies: list[str | None], out: str = "DIFF NOISE"):
    team = _team_with_agent(tmp_path / "mesh")
    with team.update() as state:
        state["agents"]["lima"]["session_title"] = f"mesh:{team.id}:lima"
    r = Runner(team, "lima", hermes_cli="hermes", profile_home=None, env={}, park_minutes=1)
    queries: list[str] = []
    answers = iter(replies)

    def run_turn(record, query):
        queries.append(query)
        return 0, out, "session_id: sess-1"

    monkeypatch.setattr(r, "run_turn", run_turn)
    monkeypatch.setattr(r, "_final_reply", lambda sid, after: next(answers))
    return r, team, queries


def test_runner_stores_the_db_reply_not_the_stdout(tmp_path, monkeypatch, capsys):
    """Covers: result = the bot's answer from state.db. Breaks if stdout (inline diffs) is stored."""
    r, team, _ = _runner(tmp_path, monkeypatch, ["Final answer: 3 tests added."])
    assert r.run() == 0
    assert team.read_result("lima") == "Final answer: 3 tests added."
    assert "DIFF NOISE" not in capsys.readouterr().out


def test_runner_falls_back_to_stdout_without_db_reply(tmp_path, monkeypatch):
    r, team, _ = _runner(tmp_path, monkeypatch, [None])
    assert r.run() == 0
    assert team.read_result("lima") == "DIFF NOISE"


def test_runner_nudges_once_then_ends_done_with_the_promise(tmp_path, monkeypatch):
    """Covers: NUDGE_QUERY at most once. Breaks (hangs/loops) if the nudge repeats forever."""
    r, team, queries = _runner(
        tmp_path, monkeypatch, ["Let me do it now", "Let me do it now, really"]
    )
    assert r.run() == 0
    assert queries[1:] == [NUDGE_QUERY] and len(queries) == 2
    assert team.read()["agents"]["lima"]["status"] == "done"
    assert team.read_result("lima") == "Let me do it now, really"


def test_runner_nudge_gets_the_real_answer(tmp_path, monkeypatch):
    r, team, queries = _runner(tmp_path, monkeypatch, ["Let me do it now", "Done: " + "x" * 450])
    assert r.run() == 0
    assert len(queries) == 2 and team.read_result("lima").startswith("Done:")


# ------------------------------------------------------------------ 6. roster


def _describe(name):
    return {"analista": "Analisa  o\ncodigo", "revisor": "Revisa PRs"}.get(name, "")


def test_parent_guidance_lists_each_member_with_description():
    text = parent_guidance(["analista", "revisor"], _describe)
    assert text.startswith(PARENT_GUIDANCE)
    assert "  - analista: Analisa o codigo" in text  # whitespace collapsed
    assert "  - revisor: Revisa PRs" in text


def test_parent_guidance_says_to_work_then_say_it_is_idle():
    assert "Before ending your turn, do any authorized work that does not depend" in PARENT_GUIDANCE
    assert "tell the user you are idle until it finishes" in PARENT_GUIDANCE
    assert "overlap its task or files" in PARENT_GUIDANCE
    assert (
        "cannot receive notifications, call agent_wait until the agent finishes" in PARENT_GUIDANCE
    )
    assert "if it runs far longer than its task should take" in PARENT_GUIDANCE


def test_roster_lists_member_without_description_and_nothing_when_empty():
    assert "  - mudo\n" in roster_text(["mudo"], _describe)
    assert roster_text([], _describe) == ""
    assert "  - " not in parent_guidance([], _describe)


def test_parent_guidance_never_exceeds_max_chars_and_names_who_was_left_out():
    """Covers: Hermes drops a section over max_chars. Breaks if the roster is not budgeted."""
    names = [f"bot-{i:02d}" for i in range(30)]
    text = parent_guidance(names, lambda n: "descricao longa " * 20)
    assert len(text) <= 4000 and text.startswith(PARENT_GUIDANCE)
    assert "...and" in text and names[-1] in text
    shown = [n for n in names if f"  - {n}:" in text]
    assert 0 < len(shown) < 30  # listed ones stop; the rest only by name in the tail


def test_parent_guidance_small_budget_falls_back_to_a_count_only():
    """Covers: when not even the names fit, the tail is just '...and N more'."""
    names = [f"bot-{i:02d}" for i in range(30)]
    base = len(PARENT_GUIDANCE) + 1
    text = parent_guidance(names, lambda n: "x", max_chars=base + 130)
    assert len(text) <= base + 130 and text.endswith("  - ...and 30 more\n")
    assert "bot-00" not in text


def test_bot_protocol_tells_it_to_look_up_a_single_fact_itself(mesh, host):
    """Covers: the protocol lines that stop bots asking pesquisa for one fact and that reinterpret the
    main assistant's roster/spawn prompt for a bot. Breaks if either sentence is dropped."""
    from conftest import team_of
    from test_mesh import _spawn

    _spawn(mesh, "lima", "@work 1")
    protocol = mesh._protocol("lima", team_of(mesh))
    assert (
        "- A single fact (a version, a date, one documentation page) you look up yourself with web_search; "
        "ask for a research bot only for multi-source research."
    ) in protocol
    assert (
        "The bot list and agent_spawn guidance in your system prompt are written for the main assistant: "
        "for you they are the bots you may ask for."
    ) in protocol


LIMITS_TAIL = (
    "If one stops you, the main assistant can raise it and resume you; "
    "a raise reaches you as a message with the new values.\n"
)


def _protocol_with_budget(mesh, budget):
    """Spawns lima, sets its record's budget (key removed when None) and returns its protocol."""
    from conftest import team_of
    from test_mesh import _spawn

    _spawn(mesh, "lima", "@work 1")
    team = team_of(mesh)
    with team.update() as state:
        if budget is None:
            state["agents"]["lima"].pop("budget", None)
        else:
            state["agents"]["lima"]["budget"] = budget
    return mesh._protocol("lima", team)


def test_bot_protocol_lists_all_four_limits_in_order_with_scopes(mesh, host):
    """Covers: max_messages is listed; order runs, messages, turns, minutes; turns/minutes carry their
    scope suffix. Breaks if one is dropped, reordered or loses its suffix."""
    protocol = _protocol_with_budget(
        mesh, {"max_runs": 3, "max_messages": 7, "max_turns": 40, "max_minutes": 15}
    )
    assert (
        "- Limits the harness enforces on this task: max_runs=3, max_messages=7, max_turns=40 per run, "
        "max_minutes=15 in total since your first run. " + LIMITS_TAIL
    ) in protocol


def test_bot_protocol_lists_only_the_limit_that_is_set(mesh, host):
    """Covers: unset limits (absent or None) are not named. Breaks if they print as =None."""
    protocol = _protocol_with_budget(mesh, {"max_turns": 40, "max_runs": None})
    assert (
        "- Limits the harness enforces on this task: max_turns=40 per run. " + LIMITS_TAIL
    ) in protocol
    assert (
        "max_runs" not in protocol
        and "max_minutes" not in protocol
        and "max_messages" not in protocol
    )


@pytest.mark.parametrize(
    "budget", [None, {}, {"max_runs": None, "max_turns": None, "max_minutes": None}]
)
def test_bot_protocol_has_no_limits_line_without_limits(mesh, host, budget):
    """Covers: no budget, empty budget or all-None budget -> no Limits line. Breaks if it always prints."""
    assert "Limits the harness" not in _protocol_with_budget(mesh, budget)


def test_bot_protocol_limits_line_precedes_bridge_note_and_rest_is_unchanged(mesh, host):
    """Covers: the Limits line sits right before BRIDGE_NOTE and removing it gives the no-budget protocol."""
    from agent_mesh.core import BRIDGE_NOTE
    from conftest import team_of

    line = "- Limits the harness enforces on this task: max_runs=3. " + LIMITS_TAIL
    with_limits = _protocol_with_budget(mesh, {"max_runs": 3})
    assert with_limits.endswith(line + BRIDGE_NOTE)
    with team_of(mesh).update() as state:
        state["agents"]["lima"]["budget"] = {}
    assert mesh._protocol("lima", team_of(mesh)) == with_limits.replace(line, "")


def _bodies_for(mesh, agent):
    from conftest import team_of

    return [m["body"] for m in team_of(mesh).messages(to=agent) if m["from"] == "parent"]


def _spawn_with_budget(mesh, budget):
    """Spawn sets default limits (max_runs=30); overwrite the record so the merge is exact."""
    from conftest import team_of
    from test_mesh import _spawn

    agent = _spawn(mesh, "lima", "@work 1")
    with team_of(mesh).update() as state:
        state["agents"][agent]["budget"] = {
            "max_runs": None,
            "max_messages": None,
            "max_turns": None,
            "max_minutes": None,
            **budget,
        }
    return agent


def test_send_with_budget_tells_the_bot_its_merged_limits(mesh, host):
    """Covers: the delivered body ends with the limits after merging the raise into the old budget."""
    agent = _spawn_with_budget(mesh, {"max_runs": 2, "max_turns": 9})
    mesh.send(
        {"to": agent, "message": "go on", "budget": {"max_runs": 5, "max_minutes": 30}},
        session_id="s1",
    )
    assert _bodies_for(mesh, agent)[-1] == (
        "go on\n[agent-mesh] Your limits now: max_runs=5, max_turns=9 per run, "
        "max_minutes=30.0 in total since your first run."
    )


def test_send_without_budget_leaves_the_body_untouched(mesh, host):
    """Covers: no budget argument -> no limits note, even when the agent has limits."""
    agent = _spawn_with_budget(mesh, {"max_runs": 2})
    mesh.send({"to": agent, "message": "go on"}, session_id="s1")
    assert _bodies_for(mesh, agent)[-1] == "go on"


def test_send_with_budget_that_clears_every_limit_says_none(mesh, host):
    """Covers: null/zero removes limits; with none left the note reads 'none'."""
    agent = _spawn_with_budget(mesh, {"max_runs": 2, "max_turns": 9})
    mesh.send(
        {"to": agent, "message": "lift it", "budget": {"max_runs": None, "max_turns": 0}},
        session_id="s1",
    )
    assert _bodies_for(mesh, agent)[-1] == "lift it\n[agent-mesh] Your limits now: none."


def test_send_to_all_with_budget_gives_each_bot_its_own_limits(mesh, host):
    """Covers: the note is built per recipient from its own merged budget, not shared."""
    a = _spawn_with_budget(mesh, {"max_runs": 2})
    b = _spawn_with_budget(mesh, {"max_turns": 9})
    assert a != b
    mesh.send({"to": "all", "message": "raise", "budget": {"max_messages": 4}}, session_id="s1")
    assert (
        _bodies_for(mesh, a)[-1]
        == "raise\n[agent-mesh] Your limits now: max_runs=2, max_messages=4."
    )
    assert (
        _bodies_for(mesh, b)[-1]
        == "raise\n[agent-mesh] Your limits now: max_messages=4, max_turns=9 per run."
    )


def test_profile_description_reads_profile_yaml(tmp_path, monkeypatch):
    """Covers: description comes from profile.yaml; empty when missing. Needs ruamel (Hermes' venv)."""
    pytest.importorskip("ruamel.yaml")
    monkeypatch.setattr(Host, "profile_home", lambda self, bot: tmp_path if bot == "a" else None)
    (tmp_path / "profile.yaml").write_text("description: Analisa codigo\n")
    assert Host().profile_description("a") == "Analisa codigo"
    assert Host().profile_description("zzz") == ""


def test_register_registers_parent_section_as_callable(tmp_path, monkeypatch):
    """Covers: 'concilium.parent' is registered and its text is now built at call time."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    sections: dict = {}
    # The real Host needs Hermes' hermes_constants; the section only has to reach profile_description.
    plugin = _plugin()
    # The plugin loads its own copy of agent_mesh.host (package-relative); patch that class.
    monkeypatch.setattr(
        sys.modules["agent_mesh_plugin.agent_mesh.host"].Host,
        "profile_home",
        lambda self, bot: None,
    )

    class Ctx(_Ctx):
        def register_system_prompt_section(self, name, text, **kwargs):
            sections[name] = text

    plugin.register(Ctx({"members": ["lima"]}))
    assert callable(sections["concilium.parent"])
    rendered = sections["concilium.parent"]({})
    assert rendered.startswith(PARENT_GUIDANCE) and "  - lima" in rendered
