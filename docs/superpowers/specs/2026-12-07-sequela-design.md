# Sequela: coupling index and rules

**Status:** phase 1 implemented in `plugins/sequela/`; phase 2 (HTTP routes) is not. The private
instance has not adopted the CI check.

## Problem

A change in one component can require a matching change in another component that nothing links to
it. The case that started this: commit `1431681b` in the private instance repo made
`~/mesh-worktrees/bancada` the only scratch folder (`SYSONE_SCRATCH_DIRS`). The agent proposed that
change without noticing that `disk-guard` also deletes throwaway files on the same disk and had to
learn the new folder. It was caught by the user, not by any tool.

The general rule: an action that creates a resource needs its reaction. Garbage needs a collector,
a variable read needs a definition, a route exposed needs a consumer. Today that knowledge lives in
the agent's memory.

## What exists

| Piece | What it links | Limit |
|---|---|---|
| CodeGraph (`@colbymchenry/codegraph` 1.6.0, on the terminal PC) | symbols inside one repo: `calls`, `imports`, `references`, `contains`; `route` nodes for FastAPI and 16 other frameworks | one SQLite per repo; anything outside the repo is an `unresolved_ref` |
| `scripts/checks/couplings.py` + `docs/architecture/couplings.md` (the private instance repo, PR #165) | env vars and paths used by 2+ plugins, SOULs, skills or `scripts/<domain>` | one repo; `reads/writes/deletes` are free text, so no rule can use them |
| `regula` plugin (today `nyra-project`) | loads the agent folder of the current repo into the session; gates commit/push/PR | per project; no knowledge of other repos |
| Second brain plan (private repo) | memories about the person (`memory_relations`) | not about code; has decay and PII handling a derived index must not inherit |

## Goal

1. Every repo describes what it provides and consumes in `docs/architecture/couplings.md`, with
   fixed roles instead of free text.
2. One index joins those files across repos.
3. Rules state which roles must exist together.
4. A violation is shown to the agent in the session right after the action, and blocks the repo's CI.

Out of scope for phase 1: HTTP routes, queues, images, Kubernetes Services, work repos, the
second brain.

## Phase 1 scope

- Repos: this repository (the plugin monorepo: `aegis`, `regula`, `concilium`, `aedilis`,
  `vestigium`, `sequela`) and the private instance that configures it (the private instance repo: profile
  envs, SOULs, skills, `scripts/<domain>`). With the plugins in one repo, most couplings are
  in-repo; the cross-repo pair left is "code here, configuration there", which is exactly the
  originating case (`SYSONE_SCRATCH_DIRS` set in the instance, read by the gate and the cleaner).
  The private instance has not adopted the CI check yet (see "CI check").
- Resource kinds: env var, path.
- Roles: `reads`, `writes`, `generates-disposable`, `cleans`, `defines`.
- Rule: a `generates-disposable` path must have a `cleans` entry that covers both the path and the
  kind of thing generated.

Phase 2: HTTP routes from CodeGraph `route` nodes matched to literal URLs in other repos, plus more
repos through the repo list.

## Acceptance test

Replay of the original case, run against real trees (names as they were at the time):

- the private instance repo at `1431681b^` with only the bancada declared as `generates-disposable`
  (as the agent first proposed) must fail with "no cleaner for `~/mesh-worktrees/bancada` (any entry)".
- The same tree must not count `disk-guard` `ROOTS` (`~/mesh-worktrees`) as a cleaner, because
  `ROOTS` only sweeps build output (`find_builds` in `sweep.py`: git-ignored `target`,
  `node_modules`, `.venv`).
- the private instance repo at `1431681b` (disk-guard `_scratch()` reads `SYSONE_SCRATCH_DIRS`) must pass.

## The file: `docs/architecture/couplings.md`

Same path as today, so the existing check and MR review keep working. Markdown table with fixed
columns, one row per component and resource:

```markdown
| resource | kind | component | role | what | notes |
|---|---|---|---|---|---|
| `~/mesh-worktrees/bancada` | path | aegis | generates-disposable | any | agents delete here without CodeGraph |
| `~/mesh-worktrees/bancada` | path | aedilis | cleans | any, idle > 3 days | via AEGIS_SCRATCH_DIRS |
| `~/mesh-worktrees` | path | aedilis | cleans | build-output | ROOTS, find_builds |
| `AEGIS_SCRATCH_DIRS` | env | aegis | reads | | |
| `AEGIS_SCRATCH_DIRS` | env | profile .env | defines | | |
```

- `role` is one of the phase 1 roles; anything else is a parse error.
- `what` for paths starts with `any` or `build-output` in phase 1 (empty means `any`); text after the
  first comma is a free note. A cleaner covers a generator when its path is equal to or a parent of
  the generator's path and its kind is `any` or equals the generator's.
- `component` is a plugin name, `scripts/<domain>`, `soul:<profile>`, `skill:<name>`, a repo-level
  name for repos without plugins, or `profile .env` / a manifest path for definitions outside code.
- The env names above assume the renamed plugins; the real names come from each plugin's migration.
- The 15 rows in the private instance repo today migrate to this format; the old columns go away.

## Components

### Scanner (per repo)

Generalises `couplings.py`: AST scan of `*.py` for env reads and literal paths, plus Markdown env and
path mentions, as today. Changes:

- Files come from `git ls-files`, not a disk walk. A disk walk of this repository took 70.70 s
  over 31,931 files (untracked `hermes-agent/` and `.build`); it has 127 tracked `.py` outside tests.
- Heuristics flag disposable candidates: `tempfile.mkdtemp`/`mkdir` targets, names containing
  `scratch`, `cache`, `tmp`, `bancada`. A candidate without a row is reported as "declare its role".
- The scanner keys components by plugin name, so a plugin counts once wherever it is installed.

### Index (all repos)

Reads every repo's `couplings.md` and scan result. The repo list comes from `SEQUELA_REPOS`
(read through the profile scope, like every plugin setting), default: only the repository of the
terminal's working directory. The index is derived data: rebuilt from scratch on each run, not
committed, stored under `~/.cache/sequela/` on the terminal host (which `aedilis` already sweeps).

### Rules

One function per rule, input the joined rows, output violations with `file:line` of the row or code
that triggered it. Phase 1 has the disposable-needs-cleaner rule plus the two checks `couplings.py`
already does (undocumented shared resource, stale row).

### CI check

`python3 -m sequela check`, wired into the repo's validate target. This repository runs it as
`PYTHONPATH=plugins python3 -m sequela check` from `make validate`; the size rule needs `tiktoken`.
The private instance repo has no copy of the package and has not adopted the check; to do so, its CI
checks out this repository at a pinned commit and runs
`PYTHONPATH=<checkout>/plugins python3 -m sequela check --repo .`. In CI only the current repo is
available, so the check runs rules that need one repo and the declared rows of others are not read.
Cross-repo rules run in the session and on the terminal host. A generator whose cleaner is declared
only in another repo fails in CI; add a `cleans` row for it to the same `couplings.md`.

### Hermes plugin (session)

`plugins/sequela/` in this repository, built like the other monorepo plugins: its own copy of
`fundamentum` (terminal access, shell tokenizer) from the single source with the drift test,
settings only from env vars with the `SEQUELA_` prefix read through the profile scope, and
`requires_hermes` in `plugin.yaml`. It does not import `regula`; the warning must not depend on
regula's `OFF`/`SHADOW` switches. Where the Hermes config already says how the terminal is reached
(local, docker, ssh, kubernetes), the plugin reads that instead of adding a setting.

- `transform_tool_result` after `write_file`, `patch` and `terminal`: if the touched file, path or
  shell command mentions a resource with a violation, or creates a disposable candidate
  (`mkdir` in a shell command included), append one line to the result:
  `sequela: ~/mesh-worktrees/bancada generates disposable files; cleaned by: nobody`.
- The index is rebuilt outside the hook, in the background, on session start and after a tool call that
  touches `couplings.md`; the hook only reads it, so it stays far under Hermes' 30 s hook limit. A
  changed row is reported on the tool results that follow the rebuild.

## Error handling

- A malformed row or unknown role fails the CI check and is shown in the session; it never silently
  drops the row.
- A missing repo in the repo list is logged once per process and skipped.
- If the index cannot be read, the plugin adds nothing to tool results and logs one warning; it never
  blocks a tool call.

## Testing

- Unit tests for the parser, the coverage rule (path parent + `what`), and the scanner heuristics.
- The acceptance test above runs against fixture trees built from real `couplings.md` rows and the
  real `disk-guard` code at `1431681b^` and `1431681b`, not invented code.
- Plugin tests run in the monorepo CI against the Hermes commit pinned in `upstream.lock.json`.
- Tests are written by the `testador` profile.

## Not covered

- Env names and paths built at run time (variables, `os.path.join`, f-strings), ports and URLs.
- Files created by hand outside any tool call the plugin sees.
- Whether `transform_tool_result` reaches the model in every tool path was not measured; the plan
  must measure it.

## Decisions taken

| Decision | Choice |
|---|---|
| Where the warning appears first | session and CI, both in v1 (CI in this repository only so far) |
| Where the code lives | `plugins/sequela/` in this monorepo; no separate repo, no vendored copy |
| Phase 1 repos | this monorepo and the private instance that configures it |
| Phase 1 kinds | env and paths with fixed roles; HTTP routes in phase 2 |
| Per-repo file | `docs/architecture/couplings.md` (replaces the free-text columns) |
| Relation to regula | independent plugin, no import |
| Configuration | env vars with the `SEQUELA_` prefix, read through the profile scope |
| Relation to the second brain | separate; derived index, no decay, no PII |
