"""The data folder under a home: ~/.nyra if it exists, else an existing ~/.hermes, else ~/.nyra."""

from pathlib import Path


def data_home(home=None):
    home = Path.home() if home is None else Path(home)
    if (home / ".nyra").is_dir() or not (home / ".hermes").is_dir():
        return home / ".nyra"
    return home / ".hermes"
