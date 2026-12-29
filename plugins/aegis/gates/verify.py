"""After a command ran: which source files changed, whatever the command was.

``shell.parse`` reads the command line, and a command line often only names a program
(``python3 fix.py``, ``make fmt``). This looks at the result instead: it fingerprints the
modified and untracked source files of the repo before and after, and reports the difference.
The fingerprints are taken where the command runs (``workspace``). It cannot stop the write; it
can say it happened.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from . import gate
from ..core import client, privacy
from ..fundamentum import shell
from ..fundamentum import terminal as spaces

MAX_FILES = 3000
MAX_HASH_BYTES = 2_000_000

Snapshot = Dict[str, Optional[str]]  # absolute path -> fingerprint (None: missing or unreadable)


def snapshot(
    cwd: str, workspace: Optional[spaces.Workspace] = None, track: Optional[Snapshot] = None
) -> Optional[Snapshot]:
    """Fingerprints of modified and untracked source files, plus the ``track`` paths even when clean,
    or None if cwd is not a usable repo."""
    space = workspace or spaces.LocalWorkspace(cwd)
    try:
        facts = space.inspect(
            gate.request(
                cwd=cwd,
                snapshot=cwd,
                max_files=MAX_FILES,
                max_hash_bytes=MAX_HASH_BYTES,
                track=sorted(track or ()),
            )
        )
    except spaces.ProbeError:
        return None
    return facts.get("snapshot")


def changed(before: Optional[Snapshot], after: Optional[Snapshot]) -> List[str]:
    """Source files whose fingerprint differs, including ones that appeared or went back to clean."""
    if before is None or after is None:
        return []
    # "": not listed, so clean; None: listed, and missing or unreadable
    return sorted(p for p in set(before) | set(after) if before.get(p, "") != after.get(p, ""))


# -- an answer that says the checks pass, after code changed since they last ran -------------

# shortcut: a fixed list of runners, matched on each command the shell line runs (wrappers, `cd` and
# loops followed). A check hidden in a script (`bash run.sh`) or an unlisted runner is not seen, so an
# edit before it stays stale and a later passing claim gets a false flag. Extend the list when one shows up.
# A run under `timeout`, `nohup`, `xargs` or a shell heredoc counts: the check does run there.
_CHECK = re.compile(
    r"(?:\S*/)?(?:"
    r"pytest|py\.test|tox|nox|jest|vitest|mocha|ctest|ruff|eslint|tsc|mypy|basedpyright|pyright|flake8|pylint"
    r"|(?:python[0-9.]*|uv\s+run(?:\s+python[0-9.]*)?)\s+-m\s+(?:pytest|unittest|mypy|basedpyright|ruff|tox)"
    r"|uv\s+run\s+(?:pytest|ruff|mypy|basedpyright|tox)"
    r"|go\s+(?:test|vet|build)|cargo\s+(?:test|clippy|check|build|nextest)"
    r"|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|lint|build|typecheck|check)"
    r"|mvn\w*\s+(?:\S+\s+)*?(?:test|verify)|gradlew?\s+(?:\S+\s+)*?(?:test|check|build)"
    r"|make\s+(?:\S+\s+)*?(?:test|check|lint)[\w-]*|dotnet\s+(?:test|build)|mix\s+test|rspec|phpunit"
    r")\b"
)
# words that make a runner print help or plan without checking anything; `ruff format` rewrites unless --check
_NO_RUN = {"-h", "--help", "--version", "-V", "--dry-run", "--collect-only", "--co"}
_MAKE_NO_RUN = {"-n", "--just-print", "--recon"}  # `pytest -n 4` (xdist) does run


def _runs_checks(words: List[str]) -> bool:
    stops = (
        _NO_RUN - {"-V"} if re.search(r"(?:^|/)mvnw?$", words[0]) else _NO_RUN
    )  # mvn -V: version, then builds
    if not _CHECK.match(" ".join(words)) or stops.intersection(words):
        return False
    if re.search(r"(?:^|/)make$", words[0]) and _MAKE_NO_RUN.intersection(words):
        return False
    tool = next((w for w in words if re.fullmatch(r"(?:\S*/)?ruff(?:@\S+)?", w)), None)
    return not (
        tool and words[words.index(tool) + 1 :][:1] == ["format"] and "--check" not in words
    )


CLAIMS_PASS = client.noul(
    "Does assistant_answer state that tests, lint, type checks or a build pass, succeed or are green now?",
    {
        "true": "assistant_answer reports the checks as passing or the code as verified by them",
        "false": "assistant_answer reports a failure, says checks were not run, plans to run them, or does not "
        "talk about checks at all",
    },
)
CLAIM_CUT = 0.7
FLAG = (
    "\n\n⚠️ Aegis: this answer says the checks pass, but code changed after they last ran; "
    "run them again before relying on it."
)


def checks(plan: shell.Plan) -> List[shell.Run]:
    """The commands of ``plan`` that run tests, lint, type checks or a build."""
    found = []
    for run in plan.runs:
        if any(_runs_checks(words) for words in (run.line, [run.tool, *run.args])):
            found.append(run)
    return found


def is_check(command: str) -> bool:
    return bool(checks(shell.parse(command)))


def claims_checks_pass(
    answer: str, *, ask: Any = client.ask, timeout: float = 6.0
) -> Tuple[Optional[float], float]:
    """p that ``answer`` says the checks pass; None when unknown or sensitive."""
    if not answer or not answer.strip() or privacy.is_sensitive(answer):
        return None, 0.0
    from .research import MAX_TEXT, _ask

    return _ask(
        {"assistant_answer": privacy.redact(answer, limit=MAX_TEXT)}, CLAIMS_PASS, ask, timeout
    )
