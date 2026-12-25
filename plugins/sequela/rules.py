"""Rules over the declared rows and the scan; each returns violations with the row's or code's file:line."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from .rows import Row, Violation
from .scan import Scan, coded, users

VIA = re.compile(r"\bvia\s+([A-Z][A-Z0-9]*_[A-Z0-9_]+)")
REVIEWED = re.compile(r"^\s*reviewed:\s*([0-9a-f]{7,40})\b", re.M)
CAPS = {"index.md": 2000}
CAP = 8000


def _kind(what: str) -> str:
    return what.split(",")[0].strip() or "any"


def _covers(cleaner: str, path: str) -> bool:
    return path == cleaner or path.startswith(cleaner.rstrip("/") + "/")


def _real_cleaner(row: Row, found: Scan) -> bool:
    """A ``via ENV`` cleaner counts only if the scan shows its component reads ENV."""
    names = VIA.findall(f"{row.what} {row.notes}")
    return all(n in found.get(row.component, {}).get("env", {}) for n in names)


def real_cleaners(rows: List[Row], found: Scan) -> List[Row]:
    return [r for r in rows if r.role == "cleans" and r.kind == "path" and _real_cleaner(r, found)]


def disposable_needs_cleaner(
    rows: List[Row], found: Scan, elsewhere: Sequence[Row] = ()
) -> List[Violation]:
    out = []
    cleaners = [*real_cleaners(rows, found), *elsewhere]
    for gen in (r for r in rows if r.role == "generates-disposable"):
        want = _kind(gen.what)
        if not any(
            _covers(c.resource, gen.resource) and _kind(c.what) in ("any", want) for c in cleaners
        ):
            out.append(
                Violation(
                    gen.file, gen.line, f"no cleaner for {gen.resource} ({want})", gen.resource
                )
            )
    return out


def unread_via(rows: List[Row], found: Scan) -> List[Violation]:
    return [
        Violation(
            r.file, r.line, f"{r.component} does not read {n}; this row cleans nothing", r.resource
        )
        for r in rows
        if r.role == "cleans" and coded(r.component) and r.component in found
        for n in VIA.findall(f"{r.what} {r.notes}")
        if n not in found[r.component]["env"]
    ]


def stale(rows: List[Row], found: Scan) -> List[Violation]:
    """A row for a code component whose resource that component no longer touches."""
    out = []
    for r in rows:
        if r.role in ("documents", "defines", "cleans", "generates-disposable") or not coded(
            r.component
        ):
            continue
        if r.component in found and r.resource not in found[r.component][r.kind]:
            out.append(
                Violation(
                    r.file, r.line, f"stale: {r.component} no longer uses {r.resource}", r.resource
                )
            )
    return out


def undocumented(rows: List[Row], found: Scan) -> List[Violation]:
    declared = {r.resource for r in rows}
    out = []
    for name, comps in sorted(users(found).items()):
        if len(comps) > 1 and any(map(coded, comps)) and name not in declared:
            where = next(
                found[c]["env"].get(name) or found[c]["path"].get(name)
                for c in sorted(comps)
                if coded(c)
            )
            file, _, line = where.rpartition(":")
            out.append(
                Violation(
                    file,
                    int(line),
                    f"undocumented: {name} used by {', '.join(sorted(comps))}",
                    name,
                )
            )
    for comp, kinds in sorted(found.items()):
        for name, where in sorted(kinds["disposable"].items()):
            if name not in declared:  # the spec: a candidate without any row
                file, _, line = where.rpartition(":")
                out.append(
                    Violation(file, int(line), f"{name} looks disposable: declare its role", name)
                )
    return out


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def _anchor(repo: Path, page: str) -> Optional[str]:
    """The newer of the page's last commit and its ``reviewed:`` commit."""
    last = _git(repo, "log", "-1", "--follow", "--format=%H", "--", page)
    if not last:
        return None
    text = (
        (repo / page).read_text(encoding="utf-8", errors="replace")
        if (repo / page).is_file()
        else ""
    )
    m = REVIEWED.search(text)
    reviewed = _git(repo, "rev-parse", "--verify", "--quiet", m.group(1) + "^{commit}") if m else ""
    newer = (
        reviewed
        and subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", last, reviewed],
            capture_output=True,
        ).returncode
        == 0
    )
    if newer:
        return reviewed
    return last


def documents(rows: List[Row], repo: Path) -> List[Violation]:
    pages: Dict[str, List[Row]] = {}
    for r in rows:
        if r.role == "documents":
            pages.setdefault(r.component, []).append(r)
    out = []
    for page, prows in sorted(pages.items()):
        anchor = _anchor(repo, page)
        if not anchor:
            continue
        paths = sorted({r.resource for r in prows})
        change = _git(repo, "log", "-1", "--format=%h", f"{anchor}..HEAD", "--", *paths)
        if change:
            hit = _git(repo, "diff", "--name-only", f"{anchor}", change, "--", *paths).splitlines()
            first = next(
                (
                    r
                    for r in prows
                    if any(
                        h == r.resource or h.startswith(r.resource.rstrip("/") + "/") for h in hit
                    )
                ),
                prows[0],
            )
            out.append(
                Violation(
                    first.file,
                    first.line,
                    f"{page} is stale: {first.resource} changed in {change} after {anchor[:7]}; "
                    f"update the page or add 'reviewed: <commit>'",
                    first.resource,
                )
            )
    return out


def size(repo: Path, docs_root: str = "docs") -> List[Violation]:
    root = repo / docs_root
    if not root.is_dir():
        return []
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
    except Exception as exc:
        return [
            Violation(
                docs_root,
                0,
                f"size rule needs tiktoken (requirements-dev.txt): {type(exc).__name__}",
            )
        ]
    out = []
    for page in sorted(root.rglob("*.md")):
        rel = page.relative_to(repo).as_posix()
        if "/superpowers/" in f"/{rel}":  # specs and plans are not docs-root pages
            continue
        if page.name == "pending.md":  # append-only: resolved lines are never deleted
            continue
        cap = CAPS.get(page.name, CAP)
        tokens = len(
            enc.encode(page.read_text(encoding="utf-8", errors="replace"), disallowed_special=())
        )
        if tokens > cap:
            out.append(Violation(rel, 1, f"{tokens} tokens, cap {cap}", rel))
    return out


RULES: List[Callable[[List[Row], Scan], List[Violation]]] = [
    unread_via,
    stale,
    undocumented,
]
