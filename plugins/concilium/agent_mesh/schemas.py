"""Tool schemas (registry format: name, description, JSON-schema parameters)."""

from __future__ import annotations

from typing import Any

BUDGET = {
    "type": "object",
    "description": (
        "Per-task limits; omit for the generous defaults. null removes a limit. max_runs: turns "
        "including follow-ups; max_messages: messages the agent may send; max_turns: tool iterations "
        "per turn; max_minutes: wall-clock for the agent's whole life (off by default)."
    ),
    "properties": {
        "max_runs": {"type": ["integer", "null"]},
        "max_messages": {"type": ["integer", "null"]},
        "max_turns": {"type": ["integer", "null"]},
        "max_minutes": {"type": ["number", "null"]},
    },
    "additionalProperties": False,
}


def _schema(
    name: str, description: str, properties: dict[str, Any], required: list[str] | None = None
) -> dict:
    params: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        params["required"] = required
    return {"name": name, "description": description, "parameters": params}


AGENT_SPAWN = _schema(
    "agent_spawn",
    "Start a specialist bot (a Hermes profile with its own SOUL; the members are listed in your system prompt) "
    "as a background agent and return immediately. Not a delegate_task subagent: delegate_task routes are model "
    "choices without a SOUL, never bot names. The agent works in parallel in its own session; its result "
    "arrives later as a new turn starting with [agent-mesh]. Do not wait unless you need the result to "
    "continue. Give it a self-contained task: it does not see this conversation.",
    {
        "bot": {"type": "string", "description": "Profile name of the bot to start."},
        "task": {
            "type": "string",
            "description": "Self-contained task with the context and output you expect.",
        },
        "name": {
            "type": "string",
            "description": "Optional short handle (defaults to the bot name).",
        },
        "workdir": {
            "type": "string",
            "description": (
                "Repository path on the terminal host. By default the agent gets its own git worktree of it."
            ),
        },
        "worktree": {
            "type": "boolean",
            "description": "false = work directly in workdir (read-only tasks).",
            "default": True,
        },
        "reply_to": {
            "type": "string",
            "description": (
                "Agent id that asked for this one via agent_request: its result is also delivered to that agent "
                "(waking it if it parked waiting for you)."
            ),
        },
        "budget": BUDGET,
    },
    ["bot", "task"],
)

AGENT_SEND = _schema(
    "agent_send",
    "Send a message to an agent, a teammate, 'all', or 'parent'. Main assistant: steers an agent (wake=true "
    "resumes a finished/paused/failed one) or raises its budget. Bot: messages teammates or 'parent' "
    "(urgent=true interrupts the main assistant).",
    {
        "to": {
            "type": "string",
            "description": "Agent/teammate id, 'all', or 'parent' (bots only).",
        },
        "message": {"type": "string"},
        "wake": {
            "type": "boolean",
            "default": False,
            "description": "Main assistant only: resume a finished, paused or failed agent now.",
        },
        "budget": BUDGET,
        "urgent": {
            "type": "boolean",
            "default": False,
            "description": "Bot to parent only: interrupt-worthy news the main assistant must see now.",
        },
    },
    ["to", "message"],
)

AGENT_WAIT = _schema(
    "agent_wait",
    "Block until agents finish or send you messages, at most 400 s per call (agents keep running after). Returns "
    "full results; in the main assistant that also stops their completion turn. Returns early when the user "
    "writes. Use only when you need the result now, or when agent_spawn says this session cannot receive "
    "notifications; otherwise keep working and let the completion notification arrive.",
    {
        "ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Agents to wait for; empty = any agent whose result you have not read.",
        },
        "timeout_s": {
            "type": "number",
            "default": 60,
            "description": "Max seconds to block (≤ 400).",
        },
        "mode": {"type": "string", "enum": ["any", "all"], "default": "any"},
    },
)

AGENT_LIST = _schema(
    "agent_list",
    "List agents of this conversation (main assistant) or your teammates (bot).",
    {
        "status": {
            "type": "string",
            "description": "Main assistant only: optional filter (running, parked, done, paused).",
        }
    },
)

AGENT_CLOSE = _schema(
    "agent_close",
    "Stop an agent (or 'all') and remove its worktree. Unintegrated worktree changes are committed to the "
    "agent's mesh/ branch, which is kept.",
    {
        "id": {"type": "string", "description": "Agent id/name, or 'all'."},
        "reason": {"type": "string"},
    },
    ["id"],
)

AGENT_INTEGRATE = _schema(
    "agent_integrate",
    "Review or integrate a finished agent's worktree changes: action=diff shows them, action=apply applies them "
    "to the original repository (3-way, conflicts reported).",
    {
        "id": {"type": "string"},
        "action": {"type": "string", "enum": ["diff", "apply"], "default": "diff"},
    },
    ["id"],
)

AGENT_INBOX = _schema(
    "agent_inbox",
    "Read new messages. wait_s (≤ 120) waits that long for one. To wait for a slow teammate without spending "
    "calls, use wait_for=<id> with park=true and then end your turn: you resume in this session when it answers.",
    {
        "wait_s": {"type": "number", "default": 0},
        "wait_for": {"type": "string", "description": "Teammate id or 'parent'."},
        "park": {"type": "boolean", "default": False},
    },
)

AGENT_REQUEST = _schema(
    "agent_request",
    "Ask the main assistant to start another bot for you (you cannot start bots yourself). It decides.",
    {
        "bot": {"type": "string", "description": "Profile name, e.g. researcher."},
        "reason": {"type": "string"},
        "question": {"type": "string", "description": "Self-contained task for that bot."},
    },
    ["bot", "question"],
)
