import sys
from pathlib import Path
import types

# O diretório "nyra-project" não é nome de módulo válido: o pytest importa o __init__.py do plugin como o
# módulo top-level "__init__", e o `from . import project` dele falha. Um stub evita o import; os testes
# importam project.py direto.
sys.modules.setdefault("__init__", types.ModuleType("__init__"))

# Cada arquivo de teste precisa importar project/permissions/context sozinho, sem depender da ordem de coleta.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
