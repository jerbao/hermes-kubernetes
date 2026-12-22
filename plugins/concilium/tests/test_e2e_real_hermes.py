"""One agent through the real chain: runner → ``hermes -p lima chat`` → plugin in bot mode → scripted model.

Uses Hermes' own loopback model server (``tests/fakes/fake_llm_provider.py`` in the Hermes checkout).
Skipped when Hermes or its test fakes are not available.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from conftest import FakeHost, team_of

from agent_mesh.core import Mesh
from agent_mesh.host import Host
from agent_mesh.store import PARENT, iter_teams

hermes_cli = pytest.importorskip("hermes_cli")
ROOT = Path(__file__).resolve().parents[1]
FAKES = Path(hermes_cli.__file__).resolve().parents[1] / "tests" / "fakes" / "fake_llm_provider.py"
if not FAKES.exists():
    pytest.skip("Hermes test fakes not available", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("hermes_fake_llm", FAKES)
fake_llm = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = fake_llm  # dataclasses resolve the defining module through sys.modules
_spec.loader.exec_module(fake_llm)


class _VenvHost(Host):
    # The checkout's published launcher may pin another interpreter; prefer this venv's entry point,
    # else the checkout's launcher (what Host resolves), else there is no CLI to run.
    def hermes_cli(self) -> str:
        venv = Path(sys.executable).parent / "hermes"
        cli = str(venv) if venv.is_file() else super().hermes_cli()
        if not Path(cli).is_file():
            pytest.skip(
                "no hermes CLI: neither the venv entry point nor the checkout's .hermes/bin/hermes exists"
            )
        # The CLI may still write cache/ failure markers as it exits; the probe only reads the exit code.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
            probe = subprocess.run(
                [cli, "status"],
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "HERMES_HOME": home},
            )
        if probe.returncode != 0:
            pytest.skip(
                f"hermes CLI does not start in this environment: {probe.stderr.strip().splitlines()[-1:]}"
            )
        return cli


class RealHermesHost(FakeHost):
    """Local runner process like FakeHost, but with the real hermes CLI and the real bot environment."""

    def __init__(self, tmp: Path, root: Path):
        super().__init__(tmp)
        self.root = root

    def profile_home(self, bot: str):
        home = self.root / "profiles" / bot
        return home if home.is_dir() else None

    def runner_argv(self, **kwargs) -> list[str]:
        return _VenvHost().runner_argv(**kwargs)


def install_plugin(profile_home: Path) -> Path:
    """Install this plugin build as a user plugin of the profile: the gateway never loads the
    project's ``.hermes/plugins``, so the bot finds the plugin in its own profile."""
    dest = profile_home / "plugins" / "concilium"
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "plugin.yaml", dest / "plugin.yaml")
    shutil.copy2(ROOT / "__init__.py", dest / "__init__.py")
    shutil.copytree(
        ROOT / "agent_mesh",
        dest / "agent_mesh",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for sub in ("fundamentum", "skills"):
        shutil.copytree(
            ROOT / sub, dest / sub, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__")
        )
    return dest


def gateway_states(tmp_path) -> list[Path]:
    return [
        p
        for p in (
            tmp_path / "home" / "gateway_state.json",
            tmp_path / "home" / "profiles" / "lima" / "gateway_state.json",
        )
        if p.exists()
    ]


@pytest.fixture
def stop_gateway(tmp_path):
    """The bot turn leaves a ``gateway run --idle-exit`` of this test's home alive for 600 s; stop only that one."""
    yield
    for state in gateway_states(tmp_path):
        try:
            pid = json.loads(state.read_text())["pid"]
            os.kill(pid, signal.SIGTERM)
        except (OSError, ValueError, KeyError, TypeError):
            continue  # already exited or unreadable state
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def test_agent_runs_real_hermes_turn_with_plugin_in_bot_mode(tmp_path, monkeypatch, stop_gateway):
    root = tmp_path / "home"
    script = [
        # Default config defers plugin tools behind the tool_search bridge.
        fake_llm.ToolCall(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "agent_send",
                        "arguments": {"to": "parent", "message": "found 2 issues so far"},
                    }
                ]
            },
        ),
        # Bots never start bots: the tool is registered, but inside a mesh session it refuses.
        fake_llm.ToolCall(
            "tool_call",
            {
                "calls": [
                    {
                        "name": "agent_spawn",
                        "arguments": {"bot": "pesquisa", "task": "start another bot"},
                    }
                ]
            },
        ),
        fake_llm.Text("final: 2 issues in auth.py"),
    ]
    with fake_llm.FakeLLMServer(script) as server:
        fake_llm.write_hermes_home(root, server.base_url)
        # The bot profile enables the plugin and carries it as a user plugin of the profile.
        lima = fake_llm.write_hermes_home(
            root / "profiles" / "lima",
            server.base_url,
            extra_config="plugins:\n  enabled: [concilium]\n  isolation: in_process\n",
        )
        install_plugin(lima)
        monkeypatch.delenv("HERMES_UNMANAGED_GATEWAY_DISABLED", raising=False)
        monkeypatch.setenv("HERMES_HOME", str(root))
        monkeypatch.setenv("HERMES_MESH_ROOT", str(root / "mesh"))
        host = RealHermesHost(tmp_path, root)
        mesh = Mesh(host=host, settings=lambda: {"members": ["lima"]})
        spawned = json.loads(
            mesh.spawn(
                {"bot": "lima", "task": "Review auth.py for token bugs."},
                task_id="t1",
                session_id="s1",
            )
        )
        assert "error" not in spawned, spawned
        team = team_of(mesh)
        output = host.finish(team.read()["agents"]["lima"]["process_id"], timeout=180)

        record = team.read()["agents"]["lima"]
        assert record["status"] == "done", record.get("error")
        assert gateway_states(tmp_path), (
            "the bot turn left no gateway_state.json under the test home or the lima profile"
        )
        assert "final: 2 issues in auth.py" in output and "[agent-mesh] lima (lima) done" in output
        tool_reply = [m for m in server.main_requests()[-1]["messages"] if m["role"] == "tool"]
        assert [m["body"] for m in team.messages(to=PARENT)] == ["found 2 issues so far"], (
            tool_reply
        )
        assert record["session_id"] and record["input_tokens"] > 0

        # The bot found its tools (the bridge knows them) and agent_spawn refused instead of
        # starting another bot.
        results = [m["content"] for m in tool_reply]
        assert not any("not a known tool name" in body for body in results), results
        assert any("error" in body for body in results), results
        assert [a for t in iter_teams(mesh.root) for a in t.read()["agents"]] == ["lima"]

        first = server.main_requests()[0]
        offered = json.dumps(first.get("tools", []))
        assert all(
            name in offered for name in ("agent_send", "agent_inbox", "agent_request", "agent_list")
        )
        user_text = json.dumps(first["messages"][-1])
        assert "You are agent 'lima'" in user_text and "Review auth.py for token bugs." in user_text
        assert "tool_call(calls=" in user_text
