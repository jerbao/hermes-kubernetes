"""Review pending project paths and source before publication, without printing file contents."""

import sys as _sys
from pathlib import Path as _Path

if __name__ == "__main__" and "__file__" in globals():
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import ast
import json
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[2]
from hermes_kubernetes.project.files import allowed, layout
from hermes_kubernetes.state.versioning import check_content, check_settings, environment_secrets


def main():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).split("\0")

    names = set(git("diff", "--name-only", "-z", "HEAD")) | set(
        git("ls-files", "--others", "--exclude-standard", "-z")
    )
    names.discard("")
    value = layout(root)
    secrets = environment_secrets(root)
    for name in sorted(names):
        if not allowed(name, value):
            raise ValueError("Unclassified path: " + name)
        path = root / name
        if path.is_symlink():
            raise ValueError("Source symlink: " + name)
        if not path.is_file():
            continue
        data = path.read_bytes()
        try:
            check_content(data, secrets)
            check_settings(name, data)
        except ValueError:
            raise ValueError("Content requires private review: " + name) from None
        if path.suffix == ".py":
            ast.parse(data, filename=name)
        elif path.suffix == ".json":
            json.loads(data)
    print(json.dumps({"status": "reviewed", "changed_files": len(names), "paths": sorted(names)}))


if __name__ == "__main__":
    main()
