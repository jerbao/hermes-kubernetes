"""Plugin settings: environment variables read through the active profile's secret scope.

A multiplexed gateway serves several profiles from one process, so ``os.environ`` may hold another
profile's value; ``agent.secret_scope.get_secret`` resolves the one this turn belongs to.
"""

from typing import Optional


def setting(name: str, default: Optional[str] = None) -> Optional[str]:
    """*name*'s value for the active profile, or *default* when unset, blank or outside Hermes."""
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return default
    value = (get_secret(name) or "").strip()
    return value or default
