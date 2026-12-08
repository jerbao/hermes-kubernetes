"""nyra-project: board_notify.spawn_detached grava a saída do filho em HERMES_HOME/logs/board_notify.log. Filho real, `hermes` falso."""

import importlib.util
import sys
import time
import types
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "board_notify.py"
FAKE = "FAKE-HERMES-ERRO"


def _log_com(log: Path, texto: str, vezes: int = 1, prazo: float = 30.0) -> str:
    fim = time.monotonic() + prazo
    while time.monotonic() < fim:
        if log.exists() and log.read_text().count(texto) >= vezes:
            break
        time.sleep(0.1)
    return log.read_text() if log.exists() else ""


def _montar(tmp_path, monkeypatch):
    home = tmp_path / "home"  # sem logs/: spawn_detached é quem cria
    home.mkdir()
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    fake = bin_ / "hermes"
    fake.write_text(f"#!/bin/sh\necho {FAKE} >&2\nexit 3\n")
    fake.chmod(0o755)
    stubs = tmp_path / "stubs"
    (stubs / "hermes_cli").mkdir(parents=True)
    (stubs / "hermes_cli" / "__init__.py").write_text("")
    (stubs / "hermes_cli" / "kanban_db_boards.py").write_text(
        "def read_board_metadata(board):\n    return {}\n"
        "def write_board_metadata(board, description=''):\n    pass\n"
    )
    (stubs / "hermes_constants.py").write_text(
        "import os\nfrom pathlib import Path\n\ndef get_hermes_home():\n    return Path(os.environ['HERMES_HOME'])\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_}:/usr/bin:/bin")
    monkeypatch.setenv("PYTHONPATH", str(stubs))
    # o pai também importa hermes_constants dentro de spawn_detached
    const = types.ModuleType("hermes_constants")
    const.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, "hermes_constants", const)
    spec = importlib.util.spec_from_file_location("board_notify_log_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, home / "logs" / "board_notify.log"


def test_saida_do_filho_que_falha_vai_para_o_log_do_hermes_home(tmp_path, monkeypatch):
    mod, log = _montar(tmp_path, monkeypatch)
    mod.spawn_detached("qb", "t_1", "quadro")
    texto = _log_com(log, "CalledProcessError: ")  # o traceback é a última coisa que o filho escreve
    assert FAKE in texto
    assert "board_notify qb t_1" in texto  # o _background logou o erro com board e card
    assert "CalledProcessError: " in texto  # relançou: o traceback do filho chega ao log


def test_duas_chamadas_anexam_sem_sobrescrever(tmp_path, monkeypatch):
    mod, log = _montar(tmp_path, monkeypatch)
    mod.spawn_detached("qb", "t_1", "quadro")
    _log_com(log, "board_notify qb t_1")
    mod.spawn_detached("qb", "t_2", "quadro")
    texto = _log_com(log, FAKE, vezes=2)
    assert texto.count(FAKE) == 2
    assert texto.index("board_notify qb t_1") < texto.index("board_notify qb t_2")
