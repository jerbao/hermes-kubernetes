"""concilium: Codex-like background agents for Hermes profiles.

The main conversation gets agent_spawn/send/wait/list/close/integrate and ``/mesh``; a bot started by
the mesh (``HERMES_MESH_AGENT_ID`` set by the runner) gets agent_send/list/inbox/request instead.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from .agent_mesh import dispatch, schemas
from .agent_mesh.acl import normalize as _normalize_acl
from .agent_mesh.core import PARENT_SECTION_MAX_CHARS, Mesh, parent_guidance
from .agent_mesh.host import Host
from .agent_mesh.store import mesh_root
from .fundamentum import audit
from .fundamentum.config import setting

SKILLS_DIR = Path(__file__).resolve().parent / "skills"
SKILLS = {
    "delegating": "Delegate work to bots and cards: spawn, integrate, review.",
    "receiving-code-review": "Review findings are hypotheses until their file:line is checked.",
    "review": "Dispatch a review to the reviewer bot and triage its findings.",
}


def acl_members(settings: dict[str, Any]) -> list[str]:
    return _normalize_acl(settings)["members"]


logger = logging.getLogger(__name__)


def _err(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


TOOLSET = "mesh"
SETTING_KEYS = (
    "members",
    "isolated",
    "peers",
    "budget",
    "loop_rounds",
    "loop_similarity",
    "park_minutes",
    "worktree_root",
    "runner_host",
)
URGENT_POLL_S = 3.0
WATCHER_IDLE_S = 600.0
DISPATCH_POLL_S = 2.0


def review_command(target: str = "") -> str:
    bot = setting("CONCILIUM_REVIEW_BOT")
    if not bot:
        return "concilium: set CONCILIUM_REVIEW_BOT to the reviewer bot's profile name."
    return (
        f"Review requested. Load the skill concilium:review and dispatch it to the bot '{bot}'.\n"
        f"ALVO: {target.strip() or '(none given: ask the user for the target)'}"
    )


def _settings(ctx: Any) -> dict[str, Any]:
    out = {}
    for key in SETTING_KEYS:
        value = ctx.get_config(key)
        if value is not None:
            out[key] = value
    return out


class _UrgentWatcher:
    """Pushes urgent agent messages into the main conversation while agents are alive."""

    def __init__(self, ctx: Any, mesh: Mesh):
        self.ctx = ctx
        self.mesh = mesh
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def ensure(self) -> None:
        allowed = getattr(self.ctx, "_gateway_injection_allowed", None)
        if not callable(allowed) or not allowed():
            return
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return
            try:
                from agent.memory_provider import spawn_context_thread

                self.thread = spawn_context_thread(self._loop, name="agent-mesh-urgent")
            except ImportError:
                self.thread = threading.Thread(
                    target=self._loop, name="agent-mesh-urgent", daemon=True
                )
            self.thread.start()

    def _loop(self) -> None:
        idle_since = None
        while True:
            time.sleep(URGENT_POLL_S)
            try:
                self.mesh.deliver_urgent()
                live = self.mesh.has_live_agents()
            except Exception:
                logger.debug("agent-mesh urgent delivery failed", exc_info=True)
                live = True
            if live:
                idle_since = None
            elif idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since > WATCHER_IDLE_S:
                return


def _dispatch_loop(mesh: Mesh, watcher: _UrgentWatcher) -> None:
    """In the gateway process, start runners the Desktop's dashboard queued on the shared volume; in any
    hosting process, keep the urgent watcher alive while its conversations have agents or an unread
    urgent notice (also after a restart of this process)."""
    running: list = []
    while True:
        time.sleep(DISPATCH_POLL_S)
        try:
            if mesh.host.role() == "gateway":
                running += dispatch.claim_and_start(mesh_root())
            if mesh.has_live_agents() or mesh.has_unread_urgent_notice():
                watcher.ensure()
        except Exception:
            logger.debug("agent-mesh dispatch failed", exc_info=True)
        running = [p for p in running if p.poll() is None]


def register(ctx: Any) -> None:
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":  # process env
        # In the isolated plugin host the terminal, process registry, session context and injection are the
        # host's own copies: agents would start detached from the conversation and never report back.
        raise RuntimeError("concilium needs plugins.isolation: in_process")
    mesh = Mesh(
        host=Host(),
        settings=lambda: _settings(ctx),
        inject=lambda text, session_key: ctx.inject_message(
            text, role="user", session_key=session_key
        ),
    )

    watcher = _UrgentWatcher(ctx, mesh)
    threading.Thread(
        target=_dispatch_loop, args=(mesh, watcher), name="agent-mesh-dispatch", daemon=True
    ).start()

    def is_bot(session_id: str | None) -> bool:
        return mesh.bot_identity(session_id) is not None

    def bot_only(name: str, handler):
        def run(args: dict, session_id: str | None = None, **_: Any) -> str:
            if not is_bot(session_id):
                return _err(f"agent-mesh: {name} only works inside a mesh agent session.")
            return handler(args, session_id=session_id)

        return run

    def parent_only(name: str, handler):
        def run(
            args: dict, task_id: str | None = None, session_id: str | None = None, **_: Any
        ) -> str:
            if is_bot(session_id):
                return _err(
                    f"agent-mesh: {name} belongs to the main assistant; bots never start bots."
                )
            return handler(args, task_id=task_id, session_id=session_id)

        return run

    def spawn(
        args: dict, task_id: str | None = None, session_id: str | None = None, **_: Any
    ) -> str:
        result = mesh.spawn(args, task_id=task_id, session_id=session_id)
        watcher.ensure()
        return result

    def send(
        args: dict, task_id: str | None = None, session_id: str | None = None, **_: Any
    ) -> str:
        if is_bot(session_id):
            return mesh.bot_send(args, session_id=session_id)
        result = mesh.send(args, task_id=task_id, session_id=session_id)
        watcher.ensure()
        return result

    def list_agents(
        args: dict | None = None,
        task_id: str | None = None,
        session_id: str | None = None,
        **_: Any,
    ) -> str:
        if is_bot(session_id):
            return mesh.bot_list(args, session_id=session_id)
        return mesh.list_agents(args, task_id=task_id, session_id=session_id)

    for name, schema, handler, emoji in (
        ("agent_spawn", schemas.AGENT_SPAWN, parent_only("agent_spawn", spawn), "🚀"),
        ("agent_send", schemas.AGENT_SEND, send, "📨"),
        ("agent_wait", schemas.AGENT_WAIT, parent_only("agent_wait", mesh.wait), "⏳"),
        ("agent_list", schemas.AGENT_LIST, list_agents, "👥"),
        ("agent_close", schemas.AGENT_CLOSE, parent_only("agent_close", mesh.close), "🛑"),
        (
            "agent_integrate",
            schemas.AGENT_INTEGRATE,
            parent_only("agent_integrate", mesh.integrate),
            "🔀",
        ),
        ("agent_inbox", schemas.AGENT_INBOX, bot_only("agent_inbox", mesh.bot_inbox), "📥"),
        ("agent_request", schemas.AGENT_REQUEST, bot_only("agent_request", mesh.bot_request), "🙋"),
    ):
        ctx.register_tool(
            name=name,
            toolset=TOOLSET,
            schema=schema,
            handler=handler,
            emoji=emoji,
            description=schema["description"],
        )

    def pre_llm_call(session_id: str | None = None, **kwargs: Any) -> dict | None:
        if is_bot(session_id):
            return mesh.bot_pre_llm_call(session_id=session_id, **kwargs)
        return mesh.parent_pre_llm_call(session_id=session_id, **kwargs)

    def transform_tool_result(session_id: str | None = None, **kwargs: Any) -> str | None:
        if is_bot(session_id):
            return mesh.bot_transform_tool_result(session_id=session_id, **kwargs)
        return None

    tools = {
        "agent_spawn",
        "agent_send",
        "agent_wait",
        "agent_list",
        "agent_close",
        "agent_integrate",
        "agent_inbox",
        "agent_request",
    }

    def post_tool_call(
        tool_name: str = "",
        status: str | None = None,
        session_id: str = "",
        tool_call_id: str = "",
        **_: Any,
    ) -> None:
        # the error text can carry git output, so it stays in state.db, never in the line
        if tool_name in tools and status == "error":
            audit.refusal(
                "concilium", "error", tool_name, "tool_error", session=session_id, call=tool_call_id
            )

    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("post_tool_call", post_tool_call)
    ctx.register_hook("transform_tool_result", transform_tool_result)
    ctx.register_hook("on_session_finalize", mesh.on_session_finalize)
    ctx.register_hook("on_session_reset", mesh.on_session_reset)
    ctx.register_command(
        "mesh",
        mesh.command,
        description="agent-mesh agents: status, cost and messages",
        args_hint="[stop <id>|all]",
    )
    ctx.register_command(
        "concilium-review",
        review_command,
        description="Review a diff, PR or MR with the reviewer bot",
        args_hint="<mr|pr-url|repo base..head>",
    )
    for name, description in SKILLS.items():
        ctx.register_skill(name, SKILLS_DIR / name / "SKILL.md", description=description)
    ctx.register_system_prompt_section(
        "concilium.parent",
        lambda _info: parent_guidance(acl_members(_settings(ctx)), mesh.host.profile_description),
        max_chars=PARENT_SECTION_MAX_CHARS,
    )
