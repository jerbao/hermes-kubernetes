from __future__ import annotations

import itertools
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_mesh.core import Mesh  # noqa: E402
from agent_mesh.store import iter_teams  # noqa: E402


class FakeHost:
    """Runs the real runner as a local process; the terminal host is this machine."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.key = "agent:main:whatsapp:dm:test"
        self.processes: dict[str, subprocess.Popen] = {}
        self.outputs: dict[str, str] = {}
        self.consumed: set[str] = set()
        self.interrupt = False
        self.notify = True
        self.process_role = "gateway"
        self.profile = "default"
        self.delegated = False
        self.continuation = True
        # Session title per session id: what the gateway reads from the profile's state.db.
        self.titles: dict[str, str] = {}
        self._ids = itertools.count(1)
        self.cli = tmp / "hermes"
        fake = ROOT / "tests" / "fake_hermes.py"
        self.cli.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {fake} "$@"\n')
        self.cli.chmod(0o755)

    def session_key(self) -> str:
        return self.key

    def session_title(self, session_id: str | None) -> str | None:
        """The title of a session; the gateway reads it from the profile's state.db."""
        return self.titles.get(session_id) if session_id else None

    def profile_home(self, bot: str) -> Path | None:
        home = self.tmp / "profiles" / bot
        home.mkdir(parents=True, exist_ok=True)
        return home

    def role(self) -> str:
        return self.process_role

    def profile_name(self) -> str:
        return self.profile

    def is_delegated_child(self) -> bool:
        return self.delegated

    def is_continuation(self, old: str, new: str) -> bool:
        return self.continuation

    def runner_argv(self, *, team_dir, agent_id, profile_home, park_minutes) -> list[str]:
        return [
            sys.executable,
            "-m",
            "agent_mesh.runner",
            "--team",
            str(team_dir),
            "--agent",
            agent_id,
            "--hermes-cli",
            str(self.cli),
            "--plain-env",
            "--park-minutes",
            str(park_minutes),
            "--profile-home",
            str(profile_home),
        ]

    def runner_command(self, **kwargs) -> str:
        return shlex.join(self.runner_argv(**kwargs))

    def spawn(self, command: str, *, task_id, result_chars) -> dict:
        process_id = f"proc_{next(self._ids)}"
        self.processes[process_id] = subprocess.Popen(
            shlex.split(command),
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return {"process_id": process_id, "notify": self.notify}

    def finish(self, process_id: str, timeout: float = 30) -> str:
        if process_id not in self.outputs:
            out, _ = self.processes[process_id].communicate(timeout=timeout)
            self.outputs[process_id] = out
        return self.outputs[process_id]

    def process_running(self, process_id):
        process = self.processes.get(process_id)
        return None if process is None else process.poll() is None

    def consume_completion(self, process_id, timeout: int = 5) -> None:
        if process_id in self.processes:
            self.finish(process_id, timeout)
            self.consumed.add(process_id)

    def kill(self, process_id) -> None:
        process = self.processes.get(process_id)
        if process is not None and process.poll() is None:
            process.terminate()
            self.consumed.add(process_id)

    def interrupted(self) -> bool:
        return self.interrupt

    def terminal(self, command: str, *, task_id, timeout: int = 120) -> dict:
        # the real terminal runs every command with bash, never /bin/sh
        proc = subprocess.run(
            command, shell=True, executable="bash", capture_output=True, text=True, timeout=timeout
        )
        return {"exit_code": proc.returncode, "output": proc.stdout + proc.stderr}


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    monkeypatch.delenv("HERMES_MESH_AGENT_ID", raising=False)
    monkeypatch.delenv("HERMES_MESH_TEAM_DIR", raising=False)
    # under SSH, `bash -c` reads ~/.bashrc, whose PATH would shadow the fake git of a test
    for name in ("SSH_CLIENT", "SSH2_CLIENT"):
        monkeypatch.delenv(name, raising=False)
    fake = FakeHost(tmp_path)
    yield fake
    for process in fake.processes.values():
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.fixture
def settings():
    return {
        "members": ["lima", "pesquisa", "test-writer", "doc-writer"],
        "isolated": ["jogo"],
        "worktree_root": None,
    }


@pytest.fixture
def mesh(host, settings, tmp_path):
    injected: list[tuple[str, str]] = []

    def inject(text, session_key):
        injected.append((session_key, text))
        return True

    instance = Mesh(host=host, settings=lambda: settings, inject=inject)
    instance.injected = injected
    return instance


def team_of(mesh: Mesh):
    teams = [t for t in iter_teams(mesh.root) if not t.read().get("closed_at")]
    assert len(teams) == 1
    return teams[0]


def wait_status(team, agent_id: str, statuses: set[str], timeout: float = 20) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = team.read()["agents"][agent_id]
        if record["status"] in statuses:
            return record
        time.sleep(0.05)
    raise AssertionError(f"{agent_id} stuck in {team.read()['agents'][agent_id]['status']}")
