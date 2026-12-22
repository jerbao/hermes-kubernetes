"""regula: metadata commands, links and trees aimed at the state folder, through the real pre_tool_call(terminal) path."""

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)
from test_store_guard import MSG, R, T, home, run  # noqa: F401  (home is a fixture)

BLOCKS = [
    "chmod 666 {H}/{R}/{T}",
    "chmod 600 {H}/{R}/OFF",
    "chown nyra {H}/{R}/{T}",
    "chmod -R 777 {H}/{R}",
    "ln -s {H}/{R}/{T} scratch/l && echo x > scratch/l",
    "tar xf x.tar --directory={H}/{R}",
    "tar -xf x.tar -C {H}/{R}",
    "tar -xf x.tar -C {H}/{R}/sub",
    "tar -xfx.tar -C {H}/{R}",
    "tar -xvfx.tar -C {H}/{R}",
    "tar -xzfx.tgz --directory={H}/{R}",
    "tar -xfarchive -C {H}/{R}",
    "unzip x.zip -d {H}/{R}",
    "git clone url {H}/{R}",
    "mkfifo {H}/{R}/OFF",
    "mknod {H}/{R}/OFF p",
    "mkfifo {H}/{R}/SHADOW",
    "cd {H}/{R} && chmod 666 {T}",
    "cd {H}/{R} && mkfifo OFF",
    "cd ~/.hermes/{R} && chmod 666 {T}",
    "D={H}/{R}; chmod 666 $D/{T}",
    "D={H}/{R}; mkfifo $D/OFF",
]
PASSES = [
    "chmod 644 {H}/config.yaml",
    "chmod +x script.sh",
    "ln -s {H}/config.yaml /tmp/c",
    "cat {H}/{R}/{T}",
    "ls {H}/{R}",
    "tar -xf x.tar -C /tmp/other",
    "unzip x.zip -d /tmp/other",
    "git clone url /tmp/other",
    "cd /tmp && chmod 666 x",
    "chmod 644 $HOME/x",
    "tar -fx.tar -c -C {H}/{R}",
    "tar -tvf a -C {H}/{R}",
]


@pytest.mark.parametrize("cmd", BLOCKS)
def test_metadata_links_and_state_trees_are_blocked(hooks, home, cmd):
    cmd = cmd.format(H=home, R=R, T=T)
    assert run(hooks, "terminal", {"command": cmd}) == {"action": "block", "message": MSG}, cmd


@pytest.mark.parametrize("cmd", PASSES)
def test_unrelated_metadata_links_and_reads_pass(hooks, home, cmd):
    cmd = cmd.format(H=home, R=R, T=T)
    assert run(hooks, "terminal", {"command": cmd}) is None, cmd


@pytest.mark.parametrize("path", ["{H}/{R}/{T}", "{H}/{R}/notes.txt"])
def test_read_file_of_state_paths_passes(hooks, home, path):
    assert run(hooks, "read_file", {"path": path.format(H=home, R=R, T=T)}) is None
