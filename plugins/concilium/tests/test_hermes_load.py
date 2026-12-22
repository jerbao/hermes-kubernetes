"""Against a real Hermes install: discovery, both registration modes and the host adapter.

Each check runs in a fresh interpreter with its own HERMES_HOME, because Hermes keeps process-wide
plugin and tool registries. Skipped when Hermes is not importable.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytest.importorskip("hermes_cli.plugins")


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "hermes"
    shutil.copytree(
        ROOT,
        home / "plugins" / "concilium",
        ignore=shutil.ignore_patterns(".git", "tests", "passos", "docs", "__pycache__", ".github"),
    )
    (home / "config.yaml").write_text("plugins:\n  enabled: [concilium]\n")
    profile = home / "profiles" / "lima"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("model: {default: test}\n")
    return home


def _run(home: Path, code: str, **env: str) -> dict:
    full_env = {
        **os.environ,
        "HERMES_HOME": str(home),
        "HERMES_MESH_ROOT": str(home / "mesh"),
        **env,
    }
    for name in ("HERMES_MESH_AGENT_ID", "HERMES_MESH_TEAM_DIR"):
        if name not in env:
            full_env.pop(name, None)
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        env=full_env,
        cwd=home,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


LOAD = """
    import json
    from hermes_cli import plugins as pmod
    mgr = pmod.PluginManager()
    mgr.discover_and_load()
    lp = mgr._plugins["concilium"]
    print(json.dumps({"enabled": lp.enabled, "error": lp.error, "tools": sorted(lp.tools_registered),
                      "hooks": sorted(lp.hooks_registered), "commands": sorted(lp.commands_registered),
                      "sections": sorted(mgr._system_prompt_sections)}))
"""


MESH_TOOLS = [
    "agent_close",
    "agent_inbox",
    "agent_integrate",
    "agent_list",
    "agent_request",
    "agent_send",
    "agent_spawn",
    "agent_wait",
]


def test_the_plugin_always_registers_the_eight_mesh_tools(tmp_path):
    """Covers: the plugin registers its eight tools and its hooks in any process.
    Failure path: the bot finds no tool in the gateway ('agent_send' is not a known tool name)."""
    out = _run(_home(tmp_path), LOAD)
    assert out["enabled"], out["error"]
    assert out["tools"] == MESH_TOOLS
    assert {"pre_llm_call", "transform_tool_result"} <= set(out["hooks"])
    assert out["commands"] == ["concilium-review", "mesh"]
    assert "concilium.parent" in out["sections"]


def test_the_mesh_env_does_not_change_the_registration(tmp_path):
    """Covers: the bot side is decided by the session, not by the environment: a process with the
    mesh env registers the same eight tools.
    Failure path: the bot would lose its tools (or the main assistant would lose its own)."""
    home = _home(tmp_path)
    out = _run(
        home, LOAD, HERMES_MESH_AGENT_ID="lima", HERMES_MESH_TEAM_DIR=str(home / "mesh" / "t")
    )
    assert out["enabled"], out["error"]
    assert out["tools"] == MESH_TOOLS
    assert {"pre_llm_call", "transform_tool_result"} <= set(out["hooks"])


def test_host_adapter_and_bot_env_against_real_hermes(tmp_path):
    home = _home(tmp_path)
    out = _run(
        home,
        f"""
        import json, sys
        sys.path.insert(0, {str(ROOT)!r})
        from agent_mesh.host import Host
        from agent_mesh.runner import bot_env
        host = Host()
        env = bot_env(None, {str(home / "profiles" / "lima")!r})
        started = host.spawn("python3 -c \\"print('mesh-ok')\\"", task_id="t1", result_chars=2000)
        host.consume_completion(started.get("process_id"), timeout=20)
        from tools.process_registry import process_registry
        print(json.dumps({{
            "cli": host.hermes_cli(), "src": host.hermes_src(), "key": host.session_key(),
            "lima": str(host.profile_home("lima")), "ghost": host.profile_home("ghost"),
            "env_home": env.get("HERMES_HOME"), "started": started,
            "consumed": process_registry.is_completion_consumed(started.get("process_id", "")),
            "running": host.process_running(started.get("process_id")), "interrupted": host.interrupted(),
            "role": host.role(),
            "command": host.runner_command(team_dir="/x", agent_id="lima", profile_home=None, park_minutes=5),
        }}))
    """,
    )
    assert Path(out["src"], "tools", "bot_relay.py").exists()
    assert out["key"] == "" and out["ghost"] is None and out["lima"].endswith("profiles/lima")
    assert out["started"].get("process_id"), out["started"]
    assert out["consumed"] and out["running"] is False and out["interrupted"] is False
    assert out["role"] == "cli"
    assert "-m agent_mesh.runner" in out["command"] and "--hermes-src" in out["command"]
