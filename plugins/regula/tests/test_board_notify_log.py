"""regula: board_notify.spawn_detached writes the child's output to HERMES_HOME/logs/board_notify.log. Real child, fake `hermes`."""

import importlib.util
import sys
import time
import types
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "board_notify.py"
FAKE = "FAKE-HERMES-ERROR"


def _log_with(log: Path, text: str, times: int = 1, deadline: float = 30.0) -> str:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if log.exists() and log.read_text().count(text) >= times:
            break
        time.sleep(0.1)
    return log.read_text() if log.exists() else ""


def _setup(tmp_path, monkeypatch):
    home = tmp_path / "home"  # no logs/: spawn_detached is the one that creates it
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
    # the parent also imports hermes_constants inside spawn_detached
    const = types.ModuleType("hermes_constants")
    const.get_hermes_home = lambda: home
    monkeypatch.setitem(sys.modules, "hermes_constants", const)
    spec = importlib.util.spec_from_file_location("board_notify_log_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, home / "logs" / "board_notify.log"


def test_failing_child_output_goes_to_the_hermes_home_log(tmp_path, monkeypatch):
    mod, log = _setup(tmp_path, monkeypatch)
    mod.spawn_detached("qb", "t_1", "quadro")
    text = _log_with(log, "CalledProcessError: ")  # the traceback is the last thing the child writes
    assert FAKE in text
    assert "board_notify qb t_1" in text  # _background logged the error with board and card
    assert "CalledProcessError: " in text  # re-raised: the child's traceback reaches the log


def test_two_calls_append_without_overwriting(tmp_path, monkeypatch):
    mod, log = _setup(tmp_path, monkeypatch)
    mod.spawn_detached("qb", "t_1", "quadro")
    _log_with(log, "board_notify qb t_1")
    mod.spawn_detached("qb", "t_2", "quadro")
    text = _log_with(log, FAKE, times=2)
    assert text.count(FAKE) == 2
    assert text.index("board_notify qb t_1") < text.index("board_notify qb t_2")
