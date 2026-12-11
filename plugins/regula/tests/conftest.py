import sys
from pathlib import Path
import types

# O diretório "regula" não é nome de módulo válido: o pytest importa o __init__.py do plugin como o
# módulo top-level "__init__", e o `from . import project` dele falha. Um stub evita o import; os testes
# importam project.py direto.
sys.modules.setdefault("__init__", types.ModuleType("__init__"))

# Cada arquivo de teste precisa importar project/permissions/context sozinho, sem depender da ordem de coleta.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# fundamentum.config.setting() só lê o env com agent.secret_scope importável; sem o hermes-agent no path devolve o
# default e os testes de REGULA_* via monkeypatch.setenv falham. Stub que lê o env só quando o módulo real falta.
try:
    import agent.secret_scope  # noqa: F401
except ImportError:
    import os
    _scope = types.ModuleType("agent.secret_scope")
    _scope.get_secret = lambda name, default=None: os.environ.get(name, default)
    sys.modules["agent"] = types.ModuleType("agent")
    sys.modules["agent.secret_scope"] = _scope
