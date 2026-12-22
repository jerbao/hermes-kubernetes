"""Who may join the mesh and who may talk to whom.

Read from the main profile's plugin settings and snapshotted into ``team.json`` at spawn, so the bot
processes (other profiles, other configs) enforce the same rules.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .store import PARENT


def normalize(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    settings = settings or {}
    members = sorted({str(m).strip() for m in settings.get("members") or [] if str(m).strip()})
    isolated = sorted({str(m).strip() for m in settings.get("isolated") or [] if str(m).strip()})
    peers: dict[str, str] = {}
    for key, rule in (settings.get("peers") or {}).items():
        sender, _, recipient = str(key).partition("->")
        rule = str(rule).strip().lower()
        if sender.strip() and recipient.strip() and rule in ("allow", "deny"):
            peers[f"{sender.strip()}->{recipient.strip()}"] = rule
    return {
        "members": [m for m in members if m not in isolated],
        "isolated": isolated,
        "peers": peers,
    }


def spawn_error(acl: Mapping[str, Any], bot: str) -> str | None:
    if bot in acl.get("isolated", []):
        return f"'{bot}' is isolated from the mesh and cannot be started here."
    if bot not in acl.get("members", []):
        members = ", ".join(acl.get("members", [])) or "(none configured)"
        return f"'{bot}' is not a mesh member. Members: {members}."
    return None


def can_talk(acl: Mapping[str, Any], sender: str, recipient: str) -> bool:
    """``sender``/``recipient`` are bot profile names or ``parent``."""
    if sender == recipient:
        return False
    if PARENT in (sender, recipient):
        other = recipient if sender == PARENT else sender
        return other in acl.get("members", [])
    if sender not in acl.get("members", []) or recipient not in acl.get("members", []):
        return False
    return acl.get("peers", {}).get(f"{sender}->{recipient}", "allow") == "allow"
