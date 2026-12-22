"""Every touch on Hermes internals lives here, so a core refactor breaks one file and tests can swap it.

The private imports (``tools.terminal_tool``, ``tools.process_registry``, ``bots.relay``,
``tools.approval``, ``tools.interrupt``) are the same ones ``tools/bot_mode_dm.py`` uses to run a
profile's turn in the background and wake the sender on completion; there is no public plugin API
for that yet.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class Host:
    def session_key(self) -> str:
        try:
            from tools.approval import get_current_session_key

            return get_current_session_key(default="") or ""
        except Exception:
            return ""

    def session_title(self, session_id: str | None) -> str | None:
        """The title of a session in the profile's state.db; None when absent or unreadable."""
        if not session_id:
            return None
        try:
            from persistence_assembly import open_persistence_reader, profile_scope

            with open_persistence_reader(profile_scope().profile_dir) as store:
                return store.sessions.get_title(session_id)
        except Exception:
            return None

    def profile_name(self) -> str:
        try:
            from hermes_cli.profiles import get_active_profile_name

            return get_active_profile_name()
        except Exception:
            return "default"

    def is_delegated_child(self) -> bool:
        """A delegate_task child copies the parent's context (session key included)."""
        try:
            from agent.delegation_context import is_delegated_child_context

            return is_delegated_child_context()
        except Exception:
            return False

    def is_continuation(self, old: str, new: str) -> bool:
        """Whether session ``new`` continues ``old``. Compression ends a session with
        ``end_reason='compression'`` and links the next one to it; a reset (``/new``, idle or daily) links
        it too but ends the old one with another reason. Unknown sessions count as a continuation."""
        try:
            from hermes_constants import get_hermes_home

            conn = sqlite3.connect(
                f"file:{get_hermes_home() / 'state.db'}?mode=ro", uri=True, timeout=5
            )
        except Exception:
            return True
        try:
            current = new
            for _ in range(200):
                row = conn.execute(
                    "SELECT parent_session_id FROM sessions WHERE id = ?", (current,)
                ).fetchone()
                if row is None:
                    return True
                parent = row[0]
                if not parent:
                    return False
                ended = conn.execute(
                    "SELECT end_reason FROM sessions WHERE id = ?", (parent,)
                ).fetchone()
                if ended is not None and ended[0] not in (None, "compression"):
                    return False
                if parent == old:
                    return True
                current = parent
            return True
        except sqlite3.Error:
            return True
        finally:
            conn.close()

    def hermes_cli(self) -> str:
        from bots.relay import _hermes_cli

        return _hermes_cli()

    def hermes_src(self) -> str:
        import bots.relay

        return str(Path(bots.relay.__file__).resolve().parents[1])

    def profile_home(self, bot: str) -> Path | None:
        from hermes_constants import get_default_hermes_root

        home = get_default_hermes_root() / "profiles" / bot
        return home if home.is_dir() else None

    def profile_description(self, bot: str) -> str:
        """``description`` from the profile's profile.yaml; empty when absent or unreadable."""
        home = self.profile_home(bot)
        if home is None:
            return ""
        try:
            from ruamel.yaml import YAML  # what Hermes itself ships; PyYAML is not in its venv

            data = YAML(typ="safe").load((home / "profile.yaml").read_text(encoding="utf-8")) or {}
        except Exception:
            return ""
        return str(data.get("description") or "") if isinstance(data, dict) else ""

    def role(self) -> str:
        """``gateway`` (messaging gateway process), ``tui`` (dashboard serving the Desktop) or ``cli``."""
        try:
            from hermes_cli.plugins import get_plugin_manager

            manager = get_plugin_manager()
        except Exception:
            return "cli"
        if manager.has_gateway_message_injector:
            return "gateway"
        if manager.has_tui_message_injector:
            return "tui"
        return "cli"

    def runner_argv(
        self, *, team_dir: Path, agent_id: str, profile_home: Path | None, park_minutes: float
    ) -> list[str]:
        argv = [
            sys.executable,
            "-m",
            "agent_mesh.runner",
            "--team",
            str(team_dir),
            "--agent",
            agent_id,
            "--hermes-cli",
            self.hermes_cli(),
            "--hermes-src",
            self.hermes_src(),
            "--park-minutes",
            str(park_minutes),
        ]
        if profile_home is not None:
            argv += ["--profile-home", str(profile_home)]
        return argv

    def runner_command(self, **kwargs) -> str:
        return shlex.join(self.runner_argv(**kwargs))

    def spawn(self, command: str, *, task_id: str | None, result_chars: int) -> dict[str, Any]:
        """Start ``command`` beside the gateway (never over SSH) with completion notification.

        Returns ``{"process_id", "notify"}`` or ``{"error"}``. ``notify`` is False when this session
        cannot receive an async completion (one-shot runners, stateless API): the caller must wait.
        """
        import inspect

        from tools.terminal_tool import terminal_tool

        # an agent's reply must wake the parent even with no viewer; older Hermes lacks the flag
        wake = (
            {"_wake_when_unviewed": True}
            if "_wake_when_unviewed" in inspect.signature(terminal_tool).parameters
            else {}
        )
        raw = terminal_tool(
            command,
            background=True,
            notify_on_complete=True,
            task_id=task_id,
            workdir=str(PLUGIN_ROOT),
            _host_local=True,
            _completion_output_chars=result_chars,
            persist_on_release=True,
            **wake,
        )
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {"error": f"unexpected terminal result: {str(raw)[:300]}"}
        if parsed.get("error"):
            return {"error": parsed["error"]}
        if parsed.get("status") == "pending_approval":
            return {
                "error": "the runner command needs terminal approval that nobody in this turn can grant"
            }
        process_id = parsed.get("session_id")
        if not process_id:
            return {"error": "no process id returned"}
        return {"process_id": process_id, "notify": parsed.get("notify_on_complete") is not False}

    def process_running(self, process_id: str | None) -> bool | None:
        if not process_id:
            return None
        from tools.process_registry import process_registry

        status = process_registry.poll(process_id).get("status")
        if status == "not_found":
            return None
        return status == "running"

    def consume_completion(self, process_id: str | None, timeout: int = 5) -> None:
        """Mark the runner's completion as read so it does not also arrive as a new turn."""
        if not process_id:
            return
        from tools.process_registry import process_registry

        process_registry.wait(process_id, timeout=timeout)
        process_registry.read_log(process_id, limit=1)

    def kill(self, process_id: str | None) -> None:
        if not process_id:
            return
        from tools.process_registry import process_registry

        process_registry.kill_process(process_id, source="agent-mesh.close")

    def interrupted(self) -> bool:
        """The user wrote while a tool was blocking: /stop (interrupt) or a queued/steered message."""
        try:
            from tools.interrupt import consume_yield, is_interrupted

            return is_interrupted() or consume_yield(threading.current_thread().ident)
        except Exception:
            return False

    def terminal(self, command: str, *, task_id: str | None, timeout: int = 120) -> dict[str, Any]:
        """Run ``command`` on the configured terminal backend (the LXC over SSH)."""
        from tools.terminal_tool import terminal_tool

        raw = terminal_tool(command, timeout=timeout, task_id=task_id)
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {"exit_code": -1, "output": str(raw)}
        return {
            "exit_code": parsed.get("exit_code", -1 if parsed.get("error") else 0),
            "output": parsed.get("output") or parsed.get("error") or "",
        }
