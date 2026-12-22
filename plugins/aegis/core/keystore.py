"""The API key, read through the active profile's secret scope. Only ever read: nothing here
writes it, prints it or returns it from ``describe``.
"""

from __future__ import annotations

from typing import Dict, Optional

from ..fundamentum.config import setting

ENV_VAR = "OPENROUTER_API_KEY"


def resolve(name: str = ENV_VAR) -> Optional[str]:
    """The key, or None."""
    try:
        return setting(name)
    except Exception:  # UnscopedSecretError: multiplexed gateway, thread without a profile scope
        return None


def describe(name: str = ENV_VAR) -> Dict[str, object]:
    """Whether the key is there and how long it is. Never the key itself."""
    key = resolve(name)
    return {"present": bool(key), "length": len(key) if key else 0}
