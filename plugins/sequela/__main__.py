"""``python3 -m sequela check [--repo DIR]``: exit 1 on any violation in one repository."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Sequence, Tuple

from .rows import COUPLINGS, Row, Violation, lessons, parse
from .rules import RULES, disposable_needs_cleaner, documents, real_cleaners, size
from .scan import Scan, scan

LESSONS = ("docs/lessons.md", ".nyra/lessons.md")


def _load(repo: Path) -> Tuple[List[Row], List[Violation], Scan]:
    rows, bad = parse(repo / COUPLINGS, COUPLINGS)
    for name in LESSONS:
        rows += lessons(repo / name, name)
    found = scan(repo, (r.resource for r in rows if r.kind == "path" and r.role != "documents"))
    return rows, bad, found


def check(repo: Path) -> List[Violation]:
    return _violations(repo, *_load(repo))


def _violations(
    repo: Path, rows: List[Row], bad: List[Violation], found: Scan, elsewhere: Sequence[Row] = ()
) -> List[Violation]:
    """``elsewhere``: cleaners declared by the other indexed repositories."""
    bad = bad + disposable_needs_cleaner(rows, found, elsewhere)
    for rule in RULES:
        bad += rule(rows, found)
    bad += documents(rows, repo)
    bad += size(repo)
    return bad


def index(repos: List[str]) -> dict:
    """What the session hook needs, for every repo that exists: violations and declared cleaners."""
    out = {"violations": [], "cleaners": [], "missing": []}
    loaded = []
    for repo in repos:
        path = Path(repo).expanduser()
        if not (path / ".git").exists():
            out["missing"].append(repo)
            continue
        loaded.append((repo, path, _load(path)))
    # a relative path names a different folder in each repository, so it is not shared
    shared = [
        r
        for _, _, (rows, _, found) in loaded
        for r in real_cleaners(rows, found)
        if r.resource.startswith(("/", "~", "$"))
    ]
    for repo, path, (rows, bad, found) in loaded:
        out["cleaners"] += [r.resource for r in rows if r.role == "cleans"]
        out["violations"] += [
            {
                "repo": repo,
                "resource": v.resource,
                "message": v.message,
                "where": f"{v.file}:{v.line}",
            }
            for v in _violations(path, rows, bad, found, shared)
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
