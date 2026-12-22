"""What the code of one repository touches: env names and literal paths, per component.

Ported from the private instance repo's ``scripts/checks/couplings.py`` (2f1f3e46). Files come from ``git ls-files``,
never a disk walk. Not seen: env names or paths built at run time, ports and URLs.
"""

from __future__ import annotations

import ast
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, Optional, Set

STD_ENV = {"HOME", "PATH", "USER", "PWD", "TMPDIR", "LANG", "TERM", "SHELL"}
IGNORED = ("/tmp", "/dev", "/proc", "/usr", "/bin", "/etc")
DEEP = {"opt", "var", "mnt", "srv"}
SKIP_DIRS = {"tests", "__pycache__", ".venv", "node_modules", "fundamentum"}
ENV_READS = (
    "os.getenv",
    "os.environ.get",
    "environ.get",
    "os.environ.setdefault",
    "environ.setdefault",
)
ENVIRON = ("os.environ", "environ")
ENV_RE = re.compile(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+")
PATH_RE = re.compile(r"^(?:/|~/)[\w.@%+=:,/-]+$")
MD_PATH_RE = re.compile(r"`((?:/|~/)[\w.@%+=:,/-]+)`")
MD_ENV_RE = re.compile(r"[$`]\{?([A-Z][A-Z0-9]*_[A-Z0-9_]+)|\b([A-Z][A-Z0-9]*_[A-Z0-9_]+)=")
DISPOSABLE = re.compile(r"scratch|cache|tmp|bancada", re.I)
SUFFIX = re.compile(r"-\d{14}$")

# component -> {"env": {name: "file:line"}, "path": {...}, "disposable": {...}}
Scan = Dict[str, Dict[str, Dict[str, str]]]


def norm(path: str, deeper: Iterable[str] = ()) -> Optional[str]:
    """``/home/<user>/a/b/c`` -> ``~/a/b``, unless a declared path (*deeper*) is a longer prefix."""
    if "..." in path:
        return None
    path = re.sub(r"^/home/[^/]+(?=/|$)", "~", path)
    parts = [p for p in path.split("/") if p]
    if path.startswith("~/"):
        if len(parts) < 2:
            return None
        whole = "/".join(parts)
        found = [d for d in deeper if whole == d or whole.startswith(d + "/")]
        return max(found, key=len) if found else "/".join(parts[:2])
    if not parts or parts[0] not in DEEP:
        return None
    whole = "/" + "/".join(parts)
    found = [d for d in deeper if whole == d or whole.startswith(d + "/")]
    return max(found, key=len) if found else "/" + "/".join(parts[:3])


def _env_name(node: ast.AST) -> Optional[str]:
    arg = None
    if isinstance(node, ast.Call) and node.args:
        first = node.args[0]
        # any helper whose first argument looks like an env name reads it: setting("X"), _paths("X", "")
        named = (
            isinstance(first, ast.Constant)
            and isinstance(first.value, str)
            and ENV_RE.fullmatch(first.value)
        )
        if ast.unparse(node.func) in ENV_READS or named:
            arg = first
    elif isinstance(node, ast.Subscript) and ast.unparse(node.value) in ENVIRON:
        arg = node.slice
    elif (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In, ast.NotIn))
        and ast.unparse(node.comparators[0]) in ENVIRON
    ):
        arg = node.left
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    return None


def scan_py(text: str, where: str, deeper: Iterable[str], out: Dict[str, Dict[str, str]]) -> None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if (name := _env_name(node)) and name not in STD_ENV:
            out["env"].setdefault(name, f"{where}:{node.lineno}")
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and PATH_RE.match(node.value)
        ):
            if p := norm(node.value, deeper):
                out["path"].setdefault(p, f"{where}:{node.lineno}")
                if DISPOSABLE.search(node.value):
                    out["disposable"].setdefault(p, f"{where}:{node.lineno}")


def component(rel: str) -> Optional[str]:
    parts = rel.split("/")
    if SKIP_DIRS & set(parts[:-1]):
        return None
    if parts[0] == "plugins" and len(parts) > 2:
        return parts[1]
    if parts[0] == "customizations" and len(parts) > 4 and parts[2] == "plugins":
        return parts[3]
    if parts[0] == "scripts" and len(parts) > 2:
        return "scripts/" + parts[1]
    if parts[0] == "customizations" and parts[2:] == ["persona", "SOUL.md"]:
        return "soul:" + parts[1]
    if parts[-1] == "SKILL.md" and "skills" in parts:
        return "skill:" + SUFFIX.sub("", parts[-2])
    return None


def coded(name: str) -> bool:
    return ":" not in name


def files(repo: Path) -> list:
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--", "*.py", "*.md"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [f for f in out.split("\0") if f]


def scan(repo: Path, deeper: Iterable[str] = ()) -> Scan:
    deeper = sorted(set(deeper))
    result: Scan = defaultdict(lambda: {"env": {}, "path": {}, "disposable": {}})
    md = {}
    for rel in files(repo):
        comp = component(rel)
        path = repo / rel
        if comp is None or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if rel.endswith(".py") and coded(comp):
            scan_py(text, rel, deeper, result[comp])
        elif rel.endswith(".md") and not coded(comp):
            md.setdefault(comp, []).append((rel, text))
    # markdown counts only for env prefixes and paths that some code also uses (skills quote foreign paths)
    code_paths = {p for c in list(result) for p in result[c]["path"]}
    prefixes = {n.split("_")[0] for c in list(result) for n in result[c]["env"]}
    for comp, texts in md.items():
        for rel, text in texts:
            for n, line in enumerate(text.splitlines(), 1):
                for a, b in MD_ENV_RE.findall(line):
                    name = a or b
                    if name.split("_")[0] in prefixes and name not in STD_ENV:
                        result[comp]["env"].setdefault(name, f"{rel}:{n}")
                for raw in MD_PATH_RE.findall(line):
                    if (p := norm(raw, deeper)) and p in code_paths:
                        result[comp]["path"].setdefault(p, f"{rel}:{n}")
    return dict(result)


def users(found: Scan) -> Dict[str, Set[str]]:
    """resource -> components that touch it."""
    usage: Dict[str, Set[str]] = defaultdict(set)
    for comp, kinds in found.items():
        for name in (*kinds["env"], *kinds["path"]):
            usage[name].add(comp)
    return usage
