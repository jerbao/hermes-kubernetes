"""Keep plugins/ consistent: fundamentum copies, manifests, settings and the pinned Hermes."""

import sys as _sys
from pathlib import Path as _Path

if __name__ == "__main__" and "__file__" in globals():
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import argparse
import ast
import filecmp
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import yaml

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "fundamentum"
# Marks a read of a variable Hermes or a test sets for the process, which no profile configures.
PROCESS_ENV = "# process env"


def plugins(root):
    return sorted(p.parent for p in (Path(root) / "plugins").glob("*/plugin.yaml"))


def _files(directory):
    directory = Path(directory)
    if not directory.is_dir():
        return set()
    return {
        p.relative_to(directory)
        for p in directory.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }


def sync(root):
    for plugin in plugins(root):
        target = plugin / SOURCE
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(Path(root) / SOURCE, target, ignore=shutil.ignore_patterns("__pycache__"))
    return plugins(root)


def drift(root):
    source = Path(root) / SOURCE
    expected = _files(source)
    problems = []
    for plugin in plugins(root):
        copy = plugin / SOURCE
        found = _files(copy)
        for name in sorted(expected ^ found):
            problems.append(f"{copy.relative_to(root) / name}: missing or extra")
        for name in sorted(expected & found):
            if not filecmp.cmp(source / name, copy / name, shallow=False):
                problems.append(f"{copy.relative_to(root) / name}: differs from {SOURCE}/{name}")
    return problems


def manifest_problems(root, plugin):
    manifest = yaml.safe_load((plugin / "plugin.yaml").read_text()) or {}
    name = str(manifest.get("name") or "")
    where = f"plugins/{plugin.name}/plugin.yaml"
    problems = []
    if name != plugin.name:
        problems.append(f"{where}: name must match the directory")
    if not str(manifest.get("requires_hermes") or "").strip():
        problems.append(f"{where}: declare requires_hermes with the tested range")
    if manifest.get("requires_env"):
        problems.append(f"{where}: settings are optional_env entries with a default")
    prefix = re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_"
    for entry in manifest.get("optional_env") or []:
        if not isinstance(entry, dict) or not {"name", "description", "default"} <= entry.keys():
            problems.append(f"{where}: optional_env entries need name, description and default")
        elif not str(entry["name"]).startswith(prefix):
            problems.append(f"{where}: {entry['name']} must start with {prefix}")
    for path in plugin.rglob("*.py"):
        # tests feed settings through os.environ on purpose
        if path.relative_to(plugin).parts[0] in {SOURCE, "tests"}:
            continue
        text = path.read_text()
        lines = text.splitlines()
        for node in ast.walk(ast.parse(text, filename=str(path))):
            # A multiplexed gateway's os.environ may hold another profile's value.
            if (
                isinstance(node, ast.Attribute)
                and node.attr in {"getenv", "environ"}
                and getattr(node.value, "id", "") == "os"
                and PROCESS_ENV not in lines[node.lineno - 1]
            ):
                problems.append(
                    f"{path.relative_to(root)}:{node.lineno}: "
                    f"read settings with fundamentum.config.setting, not os.{node.attr}"
                )
    return problems


def check(root):
    problems = drift(root)
    for plugin in plugins(root):
        problems += manifest_problems(root, plugin)
    if problems:
        raise SystemExit(
            "\n".join(problems + ["Copies: python3 -m hermes_kubernetes.checks.plugins --sync"])
        )
    print(f"Plugins validated: {len(plugins(root))}; {SOURCE} copies identical")


PROBE = """
import sys
from hermes_cli.plugin_validate import validate_plugin_dir
from hermes_cli.plugins_manifest import version_satisfies
from utils import fast_safe_load
plugin, release = sys.argv[1:3]
spec = fast_safe_load(open(plugin + "/plugin.yaml").read())["requires_hermes"]
assert version_satisfies(spec, release), f"{plugin}: requires_hermes {spec!r} excludes {release}"
report = validate_plugin_dir(plugin)
assert report.ok, f"{plugin}: " + "; ".join(report.failures)
"""


# fundamentum.terminal reaches the terminal through Hermes privates; a bump that renames them must fail here.
TERMINAL_PROBE = """
# Hermes installs these aliases at startup (hermes_bootstrap); the old module names resolve through them.
from hermes_agent.compat import install
install()
from fundamentum.terminal import Workspace, for_task
from tools.file_tools import _get_file_ops
assert isinstance(for_task("fundamentum-contract"), Workspace)
assert callable(_get_file_ops("fundamentum-contract")._exec), "file ops lost _exec"

# The remote branch without a real ssh: the real file ops, but Hermes' terminal config says ssh.
import tools.file_tools as file_tools, tools.terminal_tool as terminal_tool
ops, config = _get_file_ops("fundamentum-contract"), terminal_tool._get_env_config
file_tools._get_file_ops = lambda task_id="default": ops
terminal_tool._get_env_config = lambda: {**config(), "env_type": "ssh"}
remote = for_task("fundamentum-contract")
assert remote.remote, "for_task ignored the ssh env_type"
code, out = remote._run("echo fundamentum-ok", 5)
assert (code, out.strip()) == (0, "fundamentum-ok"), "ops._exec contract changed"
"""


def against_source(root, source):
    """Admission checks and each plugin's own tests against the pinned, patched Hermes."""
    source = Path(source).absolute()
    lock = json.loads((Path(root) / "upstream.lock.json").read_text())
    release = lock["release"]["tag"]
    bundled = {p.name for p in (source / "plugins").iterdir()}
    path = os.pathsep.join(filter(None, [str(source), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "PYTHONPATH": path}
    # The checkout's own dependency environment, as its test runner uses.
    python = ["bash", str(source / "scripts/run-in-hermes-env"), "python3"]
    subprocess.run([*python, "-c", TERMINAL_PROBE], cwd=root, env=env, check=True)
    for plugin in plugins(root):
        if plugin.name in bundled:
            raise SystemExit(f"plugins/{plugin.name} collides with a bundled Hermes plugin")
        subprocess.run(
            [*python, "-c", PROBE, str(plugin), release], cwd=source, env=env, check=True
        )
        if (plugin / "tests").is_dir():
            deps = (yaml.safe_load((plugin / "plugin.yaml").read_text()) or {}).get(
                "python_dependencies"
            ) or []
            if deps:
                # The Hermes test environment gets what the plugin declares, as PM gives the pod.
                install = 'exec uv pip install -q --python "$__HERMES_TEST_PYTHON" "$@"'
                subprocess.run(
                    [*python[:-1], "bash", "-c", install, "uv", *deps], env=env, check=True
                )
            # pytest also collects unittest cases, and a plugin's conftest needs it.
            subprocess.run(
                [
                    *python[:-1],
                    "bash",
                    "-c",
                    'exec "$__HERMES_TEST_PYTHON" "$@"',
                    "pytest",
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                ],
                cwd=plugin / "tests",
                env=env,
                check=True,
            )
    print(
        f"Plugins tested against Hermes {release} ({lock['revision'][:12]}): {len(plugins(root))}"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sync", action="store_true", help=f"copy {SOURCE}/ into every plugin")
    p.add_argument("--source", type=Path, help="pinned Hermes checkout to test the plugins against")
    a = p.parse_args()
    if a.sync:
        print(f"Synchronized {SOURCE} into {len(sync(ROOT))} plugins")
    elif a.source:
        against_source(ROOT, a.source)
    else:
        check(ROOT)
