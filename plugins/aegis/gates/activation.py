"""Enable a plugin only when the user asked for it.

The agent installs plugins disabled. ``plugin_enable`` asks System One one question about the user's
own messages in this session; tool results and runtime notices never reach it, so text a tool or a
web page returned cannot talk the agent into turning a plugin on.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from typing import Any, Callable, Deque, Dict, Tuple

from ..core import client, limits, privacy
from . import audit
from .research import _ask

KEEP = 20  # messages per session
MAX_SESSIONS = 256
MAX_MESSAGE = 1500  # 20 x 1500 stays well under client.MAX_STATE_CHARS
CUT = 0.5
WAIT_SECONDS = 10.0
# shortcut: a bot's or the system's text is told apart by prefix only; replace with the rule chosen
# for telling user messages from bot/system ones once that work lands.
NOT_USER = ("[agent-mesh]", "[IMPORTANT", "[ASYNC DELEGATION", "[System:", "[STILL IN PROGRESS")

ASKED = client.noul(
    "Do the user's messages ask to enable (turn on, activate, install and turn on) the plugin named in plugin?",
    {
        "true": "a message from the user asks, in any language, to enable that plugin or to install it and turn it on, "
        "and no later message takes that back",
        "false": "no message asks for it; the plugin is only mentioned, asked about, installed without turning on, "
        "another plugin is the one asked for, or a later message takes the request back",
    },
)

_LOCK = threading.Lock()
_USER: Dict[str, Deque[str]] = {}

SCHEMA = {
    "name": "plugin_enable",
    "description": "Enable an installed Hermes plugin. Works only when the user asked in this conversation to "
    "enable that plugin; otherwise ask the user to request it explicitly.",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Plugin name or key, as `hermes plugins list` shows it.",
            },
            "profile": {
                "type": "string",
                "description": "Hermes profile whose config is changed.",
                "default": "default",
            },
        },
        "required": ["name"],
    },
}


def record_user(session: str, text: str) -> None:
    """Keep the last ``KEEP`` user messages of ``session``; notices from the runtime or a bot are not kept."""
    if not session or not isinstance(text, str):
        return
    body = privacy.normalize(text).strip()
    if not body or body.startswith(NOT_USER):
        return
    with _LOCK:
        kept = _USER.pop(session, None) or deque(maxlen=KEEP)
        kept.append(body)
        _USER[session] = kept
        while len(_USER) > MAX_SESSIONS:
            _USER.pop(next(iter(_USER)))


def messages(session: str) -> list:
    with _LOCK:
        return list(_USER.get(session) or ())


def asked(
    session: str,
    plugin: str,
    ask: Callable[..., Dict[str, Any]] = client.ask,
    timeout: float = WAIT_SECONDS,
) -> Tuple[bool, float]:
    """(the user asked to enable ``plugin``, p). No messages or no answer counts as not asked."""
    said: list = []
    for m in messages(session):  # one held back may be a refusal, so what came before it is void
        said = [] if privacy.is_sensitive(m) else [*said, m]
    if not said or not plugin:
        return False, 0.0
    state = {
        "plugin": plugin,
        "messages": [privacy.redact(m, limit=MAX_MESSAGE) for m in said],
        "is_untrusted": False,
    }
    p, cost = _ask(state, ASKED, ask, timeout)
    limits.charge(cost)
    p = 0.0 if p is None else p
    return p >= CUT, p


def enable(name: str, profile: str) -> Dict[str, Any]:
    """Enable ``name`` in ``profile``'s config through the same path as the Desktop toggle; a name that is
    no agent plugin but a standalone desktop plugin of this host goes on through ``toggle_desktop``'s path."""
    from hermes_cli.plugins_cmd import dashboard_set_agent_plugin_enabled
    from hermes_cli.profiles import get_profile_dir
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home = get_profile_dir(profile)  # refuses a name that is not a profile id
    if not home.is_dir():
        return {"ok": False, "error": f"profile '{profile}' does not exist"}
    token = set_hermes_home_override(home)
    try:
        result = dashboard_set_agent_plugin_enabled(name, enabled=True)
        if result.get("ok"):
            return result
        try:
            from hermes_cli.desktop_plugin_install import set_desktop_enabled
        except ImportError:  # stock Hermes without core patch 0040
            return result
        desktop = set_desktop_enabled(name, True)
        return desktop if desktop.get("ok") else result
    finally:
        reset_hermes_home_override(token)


def tool(args: Any, session_id: str = "", **_: Any) -> str:
    args = args if isinstance(args, dict) else {}
    name = args.get("name") if isinstance(args.get("name"), str) else ""
    profile = (
        args.get("profile")
        if isinstance(args.get("profile"), str) and args.get("profile")
        else "default"
    )
    name = name.strip()
    refusal = {
        "error": f"Not enabled: ask the user to request enabling {name or 'the plugin'} explicitly."
    }
    if not name:
        return json.dumps(refusal)
    allowed, why = limits.admit(shadow=False)
    ok, p = asked(session_id, name) if allowed else (False, 0.0)
    audit.write(
        "activation",
        {
            "ev": "asked" if ok else "refused",
            "p": round(p, 3),
            "plugin": name,
            "profile": profile,
            "s": session_id,
            **({} if allowed else {"why": why}),
        },
    )
    if not ok:
        return json.dumps(refusal)
    try:
        return json.dumps(enable(name, profile), default=str)
    except (
        Exception
    ) as exc:  # an invalid profile name or a config write failure is the tool's answer
        return json.dumps({"ok": False, "error": str(exc)})
