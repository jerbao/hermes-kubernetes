"""``python3 -m sequela check [--repo DIR]``: exit 1 on any violation in one repository."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List

from .rows import Violation, lessons, parse
from .rules import RULES, documents, size
from .scan import scan

COUPLINGS = "docs/architecture/couplings.md"
LESSONS = ("docs/lessons.md", ".nyra/lessons.md")


def check(repo: Path) -> List[Violation]:
    rows, bad = parse(repo / COUPLINGS, COUPLINGS)
    for name in LESSONS:
        rows += lessons(repo / name, name)
    found = scan(repo, (r.resource for r in rows if r.kind == "path" and r.role != "documents"))
    for rule in RULES:
        bad += rule(rows, found)
    bad += documents(rows, repo)
    bad += size(repo)
    return bad


def index(repos: List[str]) -> dict:
    """What the session hook needs, for every repo that exists: violations and declared cleaners."""
    out = {"violations": [], "cleaners": [], "missing": []}
    for repo in repos:
        path = Path(repo).expanduser()
        if not (path / ".git").exists():
            out["missing"].append(repo)
            continue
        rows, _ = parse(path / COUPLINGS, COUPLINGS)
        out["cleaners"] += [r.resource for r in rows if r.role == "cleans"]
        out["violations"] += [
            {
                "repo": repo,
                "resource": v.resource,
                "message": v.message,
                "where": f"{v.file}:{v.line}",
            }
            for v in check(path)
        ]
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="sequela")
    parser.add_argument("command", choices=["check", "index"])
    parser.add_argument("--repo", action="append")
    args = parser.parse_args(argv)
    if args.command == "index":
        print("SEQUELA-INDEX " + json.dumps(index(args.repo or ["."])))
        return 0
    bad = check(Path((args.repo or ["."])[0]).resolve())
    for v in bad:
        print(v)
    if not bad:
        print("sequela ok")
    return int(bool(bad))


if __name__ == "__main__":
    sys.exit(main())
