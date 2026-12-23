"""Regressions of the review backlog: worktrees and the manifest."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

from agent_mesh import worktree

ROOT = Path(__file__).resolve().parents[1]


def git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
    )


def checkout(path):
    path.mkdir(parents=True)
    git(path, "init", "-q")
    (path / "app.py").write_text("a\nb\nc\nd\ne\nf\ng\nh\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return path


def create(host, repo, root):
    return worktree.create(
        host, task_id=None, repo=str(repo), root=str(root), team="t", agent_id="a"
    )


def test_create_works_in_a_repo_path_with_spaces(host, tmp_path):
    repo = checkout(tmp_path / "my repo")
    got = create(host, repo, tmp_path / "work trees")
    assert "error" not in got, got
    assert got["repo"] == str(repo) and (Path(got["path"]) / "app.py").is_file()


def test_apply_over_an_unstaged_edit_of_an_affected_file(host, tmp_path):
    repo = checkout(tmp_path / "repo")
    app = repo / "app.py"
    app.write_text(app.read_text().replace("a\n", "dev\n"))
    tree = create(host, repo, tmp_path / "wts")
    agent = Path(tree["path"]) / "app.py"
    agent.write_text(agent.read_text().replace("h\n", "agent\n"))
    got = worktree.apply(host, task_id=None, worktree=tree)
    assert got["status"] == "applied", got
    assert app.read_text() == "dev\nb\nc\nd\ne\nf\ng\nagent\n"


class Ctx:
    def __init__(self):
        self.commands, self.tools = set(), set()

    def get_config(self, key, default=None):
        return default

    def register_tool(self, name=None, **kwargs):
        self.tools.add(name)

    def register_command(self, name, *args, **kwargs):
        self.commands.add(name)

    def __getattr__(self, name):
        if name.startswith("register_"):
            return lambda *args, **kwargs: None
        raise AttributeError(name)


def test_manifest_commands_are_the_registered_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_MESH_ROOT", str(tmp_path / "mesh"))
    spec = importlib.util.spec_from_file_location(
        "concilium_manifest_under_test",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    ctx = Ctx()
    plugin.register(ctx)
    # The Hermes test environment has no PyYAML.
    manifest = (ROOT / "plugin.yaml").read_text()
    block = re.search(r"^provides_commands:\n((?:[ \t]+- .*\n)+)", manifest, re.M)
    assert block, "provides_commands is not a block list"
    assert set(re.findall(r"- (\S+)", block[1])) == ctx.commands
