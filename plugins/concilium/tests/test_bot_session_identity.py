"""Bot identity by session title (passos/12-bots-no-gateway.md, Tasks 1-3).

The gateway runs the bot's turn and drops the client's ``HERMES_*`` env, so the only carrier of the
bot's identity is the title of its session, ``mesh:<team.id>:<agent>``, in the profile's
``state.db``. Every test below fails loudly when the plugin keeps reading the environment instead.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_mesh import acl, store
from agent_mesh.core import Mesh
from agent_mesh.host import Host
from agent_mesh.runner import AGENT_ENV, TEAM_ENV, Runner
from agent_mesh.store import PARENT, Team, iter_teams, new_agent_record

ROOT = Path(__file__).resolve().parents[1]

MESH_TOOL_NAMES = {
    "agent_spawn",
    "agent_send",
    "agent_wait",
    "agent_list",
    "agent_close",
    "agent_integrate",
    "agent_inbox",
    "agent_request",
}


class _TitleHost:
    """A host that knows only session titles: what the gateway can read from ``state.db``."""

    def __init__(self, titles: dict[str, str] | None = None):
        self.titles = dict(titles or {})

    def session_title(self, session_id: str | None) -> str | None:
        return self.titles.get(session_id) if session_id else None

    def interrupted(self) -> bool:
        return False

    def is_delegated_child(self) -> bool:
        return False


def _team_with_agent(root: Path, agent_id: str = "lima", bot: str = "lima") -> Team:
    """A team as ``_open_team`` leaves it: a state file, the agent and the ACL of the mesh."""
    team = Team.create("k", root)
    with team.update() as state:
        state["acl"] = acl.normalize({"members": [bot]})
        state["agents"][agent_id] = new_agent_record(
            agent_id=agent_id, bot=bot, task="t", budget={}, workdir=None
        )
    return team


# ------------------------------------------------------------------ 1. Host.session_title


def test_session_title_reads_the_title_of_the_session(tmp_path, monkeypatch):
    """Covers: ``Host.session_title`` reads the title of a session in the profile's ``state.db``.
    Failure path: without it the bot cannot tell which team it runs for."""
    pytest.importorskip("hermes_state")
    from hermes_state import SessionDB

    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    db = SessionDB()
    db.create_session("sid-1", source="cli")
    db.set_session_title("sid-1", "mesh:abcd1234-ef567890:lima")
    db.close()
    assert Host().session_title("sid-1") == "mesh:abcd1234-ef567890:lima"


def test_session_title_is_none_for_an_unknown_session_or_a_missing_database(tmp_path, monkeypatch):
    """Covers: an unknown session, a missing database and ``None`` all yield ``None``.
    Failure path: raising there would break every tool call of a normal (non-mesh) session."""
    pytest.importorskip("hermes_state")

    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    assert Host().session_title("sid-1") is None
    assert Host().session_title(None) is None


# ------------------------------------------------------------------ 2. store.team_by_id


def test_team_by_id_finds_the_team_of_a_session_title(tmp_path):
    """Covers: ``store.team_by_id`` finds ``<root>/<8hex>*/<8hex>/team.json``.
    Failure path: the bot would not find its own team and every tool would refuse."""
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    assert hasattr(store, "team_by_id"), "store.team_by_id is missing"
    found = store.team_by_id(team.id, root)
    assert found is not None and found.path == team.path


def test_team_by_id_is_none_for_an_unknown_team(tmp_path):
    """Covers: a team id that does not exist yields ``None`` (no mailbox to post into).
    Failure path: the bot would post into somebody else's team."""
    root = tmp_path / "mesh"
    _team_with_agent(root)
    assert store.team_by_id("deadbeef-deadbeef", root) is None


def test_team_by_id_is_none_when_two_teams_share_the_prefix(tmp_path):
    """Covers: an ambiguous id yields ``None`` instead of an arbitrary team.
    Failure path: the bot would deliver its messages into the wrong team's mailbox."""
    root = tmp_path / "mesh"
    for suffix in ("11111111", "22222222"):
        path = root / f"aaaaaaaa{suffix}" / "bbbbbbbb"
        path.mkdir(parents=True)
        (path / "team.json").write_text("{}", encoding="utf-8")
    assert store.team_by_id("aaaaaaaa-bbbbbbbb", root) is None


# ------------------------------------------------------------------ 3. Mesh.bot_identity


def test_bot_identity_reads_the_session_title(tmp_path, monkeypatch):
    """Covers: ``Mesh.bot_identity`` resolves team and agent from the title of the session.
    Failure path: the bot would not know which mailbox it owns."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    mesh = Mesh(host=_TitleHost({"sid": f"mesh:{team.id}:lima"}), settings=dict)
    identity = mesh.bot_identity("sid")
    assert identity is not None
    agent_id, found = identity
    assert agent_id == "lima" and found.path == team.path


def test_bot_identity_is_none_outside_a_mesh_session(tmp_path, monkeypatch):
    """Covers: a title that is not a mesh title, an unknown team, an unknown agent and an unknown
    session all yield ``None``. Failure path: a normal chat would be treated as a bot."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    mesh = Mesh(
        host=_TitleHost(
            {
                "plain": "a normal chat",
                "no-team": "mesh:00000000-00000000:lima",
                "no-agent": f"mesh:{team.id}:ghost",
            }
        ),
        settings=dict,
    )
    assert mesh.bot_identity("plain") is None
    assert mesh.bot_identity("no-team") is None
    assert mesh.bot_identity("no-agent") is None
    assert mesh.bot_identity("unknown") is None
    assert mesh.bot_identity(None) is None


# ------------------------------------------------------------------ 4. bot tools by session


def test_bot_send_posts_to_the_mailbox_of_its_own_team(tmp_path, monkeypatch):
    """Covers: ``bot_send`` uses the identity of the session it was called from.
    Failure path: the message would be lost or posted into another team's mailbox."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    mesh = Mesh(host=_TitleHost({"sid": f"mesh:{team.id}:lima"}), settings=dict)
    result = json.loads(
        mesh.bot_send({"to": "parent", "message": "found 2 issues so far"}, session_id="sid")
    )
    assert result.get("sent") == [PARENT], result
    assert [m["body"] for m in team.messages(to=PARENT)] == ["found 2 issues so far"]


def test_bot_tools_refuse_outside_a_mesh_session(tmp_path, monkeypatch):
    """Covers: outside a mesh session the bot tools answer with an error and write nothing, and the
    bot hooks stay silent. Failure path: a normal chat would post into some team's mailbox."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    mesh = Mesh(host=_TitleHost({"sid": f"mesh:{team.id}:lima"}), settings=dict)
    args = {"to": "parent", "message": "x", "bot": "pesquisa", "question": "q"}
    for call in (mesh.bot_send, mesh.bot_list, mesh.bot_inbox, mesh.bot_request):
        result = json.loads(call(args, session_id="other"))
        assert "error" in result, call
    assert team.messages() == []
    assert mesh.bot_pre_llm_call(session_id="other") is None
    assert (
        mesh.bot_transform_tool_result(tool_name="terminal", result="ok", session_id="other")
        is None
    )


# ------------------------------------------------------------------ 5. registration


class _Ctx:
    """The plugin context, reduced to what agent-mesh registers."""

    def __init__(self, config: dict | None = None):
        self.config = dict(config or {})
        self.tools: dict[str, object] = {}
        self.hooks: list[tuple[str, object]] = []
        self.commands: list[str] = []
        self.sections: list[str] = []
        self.skills: dict[str, object] = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def register_tool(self, name=None, handler=None, **kwargs):
        self.tools[name] = handler if handler is not None else kwargs.get("func")

    def register_hook(self, name, fn):
        self.hooks.append((name, fn))

    def register_command(self, name, fn=None, **kwargs):
        self.commands.append(name)

    def register_system_prompt_section(self, name, text, **kwargs):
        self.sections.append(name)

    def register_skill(self, name, path, description=""):
        self.skills[name] = path

    def inject_message(self, text, role=None, session_key=None):
        return True


def _plugin():
    """The plugin entry point, loaded the way Hermes loads it (a package with relative imports)."""
    spec = importlib.util.spec_from_file_location(
        "agent_mesh_plugin", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_register_registers_eight_unique_tools_and_one_hook_of_each_kind(tmp_path, monkeypatch):
    """Covers: the plugin always registers its eight tools (one per name) and exactly one
    ``pre_llm_call`` and one ``transform_tool_result`` hook.
    Failure path: the bot finds no tool in the gateway (``'agent_send' is not a known tool name``)."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    ctx = _Ctx({"members": ["lima"]})
    _plugin().register(ctx)
    assert set(ctx.tools) == MESH_TOOL_NAMES
    assert len(ctx.tools) == 8
    names = [name for name, _ in ctx.hooks]
    assert names.count("pre_llm_call") == 1, names
    assert names.count("transform_tool_result") == 1, names


def test_registered_tools_follow_the_type_of_the_session(tmp_path, monkeypatch):
    """Covers: in a mesh session a tool is the bot side, in any other session it is the main side.
    Failure path: the bot would steer the main assistant's agents, or the main assistant would
    lose its own tools."""
    pytest.importorskip("hermes_state")
    from hermes_state import SessionDB

    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    db = SessionDB()
    db.create_session("bot-session", source="cli")
    db.set_session_title("bot-session", f"mesh:{team.id}:lima")
    db.close()

    ctx = _Ctx({"members": ["lima"]})
    _plugin().register(ctx)

    result = json.loads(
        ctx.tools["agent_send"](
            {"to": "parent", "message": "found 2 issues so far"}, session_id="bot-session"
        )
    )
    assert "error" not in result, result
    assert [m["body"] for m in team.messages(to=PARENT)] == ["found 2 issues so far"]

    for name in ("agent_inbox", "agent_request"):
        assert "error" in json.loads(ctx.tools[name]({}, session_id="plain-session")), name

    for name in ("agent_spawn", "agent_wait", "agent_close", "agent_integrate"):
        args = {"timeout_s": 1} if name == "agent_wait" else {}
        refused = json.loads(ctx.tools[name](args, session_id="bot-session"))
        plain = json.loads(ctx.tools[name](args, session_id="plain-session"))
        assert "error" in refused, name
        assert refused["error"] != plain.get("error"), name
    assert len(list(iter_teams(root))) == 1, "a refused spawn creates no team"


# ------------------------------------------------------------------ 6. runner without project plugins


def test_runner_spawns_the_bot_without_project_plugins_and_without_the_team_cwd(
    tmp_path, monkeypatch
):
    """Covers: the runner's environment has no ``HERMES_ENABLE_PROJECT_PLUGINS``, the child does not
    run inside the team directory, and ``--in``/``-c`` and the mesh env stay.
    Failure path: the bot would depend on a project plugin copy the gateway never loads."""
    root = tmp_path / "mesh"
    team = _team_with_agent(root)
    record = team.read()["agents"]["lima"]
    record["session_title"] = f"mesh:{team.id}:lima"
    runner = Runner(
        team,
        "lima",
        hermes_cli="hermes",
        profile_home=None,
        env={"PATH": "/usr/bin"},
        park_minutes=1,
    )
    captured: dict = {}

    class _Popen:
        def __init__(self, argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            self.pid = 4242
            self.returncode = 0

        def communicate(self, timeout=None):
            return ("", "")

    monkeypatch.setattr(subprocess, "Popen", _Popen)
    runner.run_turn(record, "do it")
    env = captured["kwargs"]["env"]
    assert "HERMES_ENABLE_PROJECT_PLUGINS" not in env
    assert env[AGENT_ENV] == "lima"
    assert env[TEAM_ENV] == str(team.path)
    assert str(team.path) != str(captured["kwargs"].get("cwd") or "")
    argv = captured["argv"]
    assert "--in" in argv and str(team.path) in argv
    assert "-c" in argv and f"mesh:{team.id}:lima" in argv


def test_the_team_never_gets_a_project_plugin_copy(mesh):
    """Covers: opening a team does not copy the plugin into ``<team>/.hermes/plugins``.
    Failure path: the bots would keep depending on a directory the gateway never loads."""
    team = mesh._open_team("s1")
    assert not (team.path / ".hermes").exists()


def test_the_store_has_no_project_copy_helpers():
    """Covers: the store has neither ``install_project_copy`` nor ``RUNTIME_FILES``.
    Failure path: the copy would keep being written (and never loaded)."""
    assert not hasattr(store, "install_project_copy")
    assert not hasattr(store, "RUNTIME_FILES")


# ------------------------------------------------------------------ 7. /concilium-review and skills


def test_review_command_refuses_without_a_reviewer_bot(monkeypatch):
    """Covers: ``/concilium-review`` with no CONCILIUM_REVIEW_BOT tells the user to set it and dispatches nothing."""
    plugin = _plugin()
    monkeypatch.setattr(plugin, "setting", lambda name, default=None: default)
    out = plugin.review_command("owner/repo main..feat")
    assert "CONCILIUM_REVIEW_BOT" in out and "owner/repo" not in out


def test_review_command_names_the_bot_and_the_target(monkeypatch):
    """Covers: with the bot configured the reply cites it and the target; no target asks for one."""
    plugin = _plugin()
    monkeypatch.setattr(
        plugin,
        "setting",
        lambda name, default=None: "revisor" if name == "CONCILIUM_REVIEW_BOT" else default,
    )
    out = plugin.review_command(" owner/repo main..feat ")
    assert "'revisor'" in out and "ALVO: owner/repo main..feat" in out and "concilium:review" in out
    assert "ask the user for the target" in plugin.review_command("")


def test_register_registers_the_three_existing_skills(tmp_path, monkeypatch):
    """Covers: register_skill gets delegating, receiving-code-review and review, each an existing SKILL.md,
    and the ``review`` command is registered next to ``mesh``."""
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    ctx = _Ctx({"members": ["lima"]})
    _plugin().register(ctx)
    assert set(ctx.skills) == {"delegating", "receiving-code-review", "review"}
    for name, path in ctx.skills.items():
        assert Path(path) == ROOT / "skills" / name / "SKILL.md" and Path(path).is_file(), name
    assert ctx.commands == ["mesh", "concilium-review"]
