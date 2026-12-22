"""Profiles for the roles; neutral names, since AEGIS_BOTS is what ties a profile to a role."""

import os

ROLES = {
    "reviewer": "reviewer-bot",
    "tester": "tester-bot",
    "tester-background": "tester-bg-bot",
    "research": "research-bot",
    "acceptance": "acceptance-bot",
    "security": "security-bot",
}
os.environ["AEGIS_BOTS"] = ",".join(f"{r}={p}" for r, p in ROLES.items())

try:
    import agent.secret_scope  # noqa: F401
except ImportError:
    # outside Hermes `setting()` ignores the environment; there the tests' AEGIS_* stand in for the secret scope
    import sys
    import types

    _agent, _scope = types.ModuleType("agent"), types.ModuleType("agent.secret_scope")
    _scope.get_secret = lambda name: os.environ.get(name, "")
    _agent.secret_scope = _scope
    sys.modules.update({"agent": _agent, "agent.secret_scope": _scope})

try:
    import hermes_constants  # noqa: F401
except ImportError:
    # without it switches.home() ignores HERMES_HOME and reads the real ~/.hermes (kill switches, profile names)
    import pathlib
    import sys
    import types

    _hc = types.ModuleType("hermes_constants")
    _hc.get_hermes_home = lambda: pathlib.Path(
        os.environ.get("HERMES_HOME") or pathlib.Path.home() / ".hermes"
    )
    _hc.get_default_hermes_root = lambda: _hc.get_hermes_home()
    sys.modules["hermes_constants"] = _hc
