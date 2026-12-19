import sys
from pathlib import Path
import types

# The "regula" directory is not a valid module name: pytest imports the plugin's __init__.py as the
# top-level module "__init__", and its `from . import project` fails. A stub avoids the import; the tests
# importam project.py direto.
sys.modules.setdefault("__init__", types.ModuleType("__init__"))

# Each test file must import project/permissions/context on its own, without depending on collection order.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# fundamentum.config.setting() only reads the env with agent.secret_scope importable; without hermes-agent on the path it returns the
# default and the REGULA_* tests via monkeypatch.setenv fail. A stub that reads the env only when the real module is missing.
try:
    import agent.secret_scope  # noqa: F401
except ImportError:
    import os
    _scope = types.ModuleType("agent.secret_scope")
    _scope.get_secret = lambda name, default=None: os.environ.get(name, default)
    sys.modules["agent"] = types.ModuleType("agent")
    sys.modules["agent.secret_scope"] = _scope
