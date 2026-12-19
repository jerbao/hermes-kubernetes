"""Profiles for the roles; neutral names, since AEGIS_BOTS is what ties a profile to a role."""
import os
import sys
import types
from unittest import mock

ROLES = {"reviewer": "reviewer-bot", "tester": "tester-bot", "tester-background": "tester-bg-bot",
         "research": "research-bot", "acceptance": "acceptance-bot", "security": "security-bot"}
os.environ["AEGIS_BOTS"] = ",".join(f"{r}={p}" for r, p in ROLES.items())


def stub_secret_scope(case):
    """agent.secret_scope reading os.environ, so AEGIS_* settings resolve with or without Hermes importable."""
    try:
        import agent.secret_scope  # noqa: F401
        return      # real Hermes importable: keep it, hermes_cli needs the real agent package
    except ImportError:
        pass
    scope = types.ModuleType("agent.secret_scope")
    scope.get_secret = lambda name, default=None: os.environ.get(name, default)
    agent = types.ModuleType("agent")
    agent.secret_scope = scope
    p = mock.patch.dict(sys.modules, {"agent": agent, "agent.secret_scope": scope})
    p.start()
    case.addCleanup(p.stop)
