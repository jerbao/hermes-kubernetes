"""Rows of ``docs/architecture/couplings.md`` (fixed columns) and the ``documents`` rows of ``lessons.md``."""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, NamedTuple, Tuple

COUPLINGS = "docs/architecture/couplings.md"
COLUMNS = ("resource", "kind", "component", "role", "what", "notes")
KINDS = {"env", "path"}
ROLES = {"reads", "writes", "generates-disposable", "cleans", "defines", "documents"}
WHATS = {"any", "build-output"}
_PIPE = re.compile(r"(?<!\\)\|")
_SOURCE = re.compile(r"^\s*(?:[-*]\s*)?source:\s*(.+)$", re.I)


class Row(NamedTuple):
    resource: str
    kind: str
    component: str
    role: str
    what: str
    notes: str
    file: str
    line: int


class Violation(NamedTuple):
    file: str
    line: int
    message: str
    resource: str = ""

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.message}"


def _cells(line: str) -> List[str]:
    body = line.strip()[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [c.strip().replace("\\|", "|") for c in _PIPE.split(body)]


def parse(path: Path, name: str = "") -> Tuple[List[Row], List[Violation]]:
    """Rows of every table headed ``| resource | kind | ...``; a missing file has none."""
    name = name or str(path)
    if not path.is_file():
        return [], []
    rows: List[Row] = []
    bad: List[Violation] = []
    inside = False
    for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip().startswith("|"):
            inside = False
            continue
        cells = _cells(line)
        if cells[0] == "resource":
            inside = True
            if tuple(cells) != COLUMNS:
                bad.append(Violation(name, n, f"header must be | {' | '.join(COLUMNS)} |"))
            continue
        if not inside or not "".join(cells).strip("-: "):
            continue
        if len(cells) != len(COLUMNS):
            bad.append(Violation(name, n, f"{len(cells)} columns, expected {len(COLUMNS)}"))
            continue
        row = Row(cells[0].strip("`"), *cells[1:], file=name, line=n)
        if row.kind not in KINDS:
            bad.append(Violation(name, n, f"unknown kind {row.kind!r}", row.resource))
        elif row.role not in ROLES:
            bad.append(Violation(name, n, f"unknown role {row.role!r}", row.resource))
        elif not row.resource or not row.component:
            bad.append(Violation(name, n, "resource and component are required", row.resource))
        elif (
            row.kind == "path"
            and row.role != "documents"
            and row.what.split(",")[0].strip() not in WHATS | {""}
        ):
            bad.append(
                Violation(
                    name,
                    n,
                    f"what must start with any or build-output, not {row.what!r}",
                    row.resource,
                )
            )
        else:
            rows.append(row)
    return rows, bad


def lessons(path: Path, name: str) -> List[Row]:
    """A ``source: a, b`` line in lessons.md: the page documents those code paths."""
    if not path.is_file():
        return []
    rows = []
    for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if m := _SOURCE.match(line):
            for src in filter(None, (s.strip().strip("`") for s in m.group(1).split(","))):
                rows.append(Row(src.split(":")[0], "path", name, "documents", "", "", name, n))
    return rows
