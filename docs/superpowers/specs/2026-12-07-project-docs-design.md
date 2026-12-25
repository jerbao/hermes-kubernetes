# Project documentation and project memory

**Status:** implemented in the `regula` plugin (context, ownership, ledger) and the `sequela` plugin
(`documents` role, size caps). Builds on the plugin monorepo (`plugins/`) and the `sequela` spec
(`docs/superpowers/specs/2026-12-07-sequela-design.md`).

## Problem

Measured on one work repository (`cl100k_base`, 118 text files): `docs/` held 1,144,991 tokens.
About 900,000 of them were history, not reference: raw benchmark JSON (613,298 in `reports/`),
agent specs and plans (145,997 in `docs/superpowers/`), handoffs and merge request write-ups. Only
17 pages were in the site navigation. Its `CLAUDE.md` was 53,629 bytes, over the 40,000-character
limit of the regula context loader, so the whole file was dropped every session
(`[truncated at 40000 chars, omitted: CLAUDE.md]`). Two personal repositories keep a
`docs/MEMORIA.md` of 157,624 and 129,925 bytes that mixes decisions, current state and lessons.

Nobody reads a million tokens, and no agent can load them. Documentation has to answer questions,
stay current, and stay small enough to load.

## Goal

1. One layout for project documentation that people and any coding agent can use.
2. Project memory (state, decisions, lessons, pending work) belongs to the project, not to one
   agent or tool, and lives with it.
3. Size and freshness are enforced by code and CI, not by discipline.

Out of scope: rewriting the content of any existing repository (each migration is its own task),
cross-project knowledge (the second brain project owns it), the port of the superpowers skills
(separate spec).

## Admission rules

A file enters the project documentation only if all three hold:

| Question | If the answer is no |
|---|---|
| Will someone need this in three months? | It stays in the merge request or issue |
| Does the code fail to answer it? | Generate it from the code instead (reference) |
| Can we say who updates it when it changes? | It does not enter |

## Layout

Names are English. Content is in the language of the team that owns the repository.

```text
AGENTS.md              entry for any agent: rules, commands, link to the docs index; short
CLAUDE.md              one line: @AGENTS.md (only when the repository wants Claude Code support)
<docs-root>/
  index.md             one line per page (llms.txt v2.1 shape); loaded into agent sessions
  getting-started.md   from clone to a running system
  how-to/              runbooks
  reference/           generated from code (routes, env vars, schemas); never edited by hand
  explanation/         why the system is the way it is (not decisions)
  adr/NNN-<slug>.md    decisions; never edited after acceptance, superseded by a new ADR
  status.md            current state: works, in progress, broken; rewritten, not appended
  lessons.md           symptom -> cause -> what to do; each entry has `source:` paths
  pending.md           deferred work (format below)
  glossary.md          domain terms
```

`AGENTS.md` is the cross-tool entry point (stewarded by the Agentic AI Foundation, read by Codex,
Gemini CLI, Cursor, Zed, Aider and others: https://agents.md/). Claude Code reads `AGENTS.md` and
follows `@` imports (https://code.claude.com/docs/en/memory). The index follows llms.txt v2.1
(https://llmstxt.org/): it fits in context and the detail stays behind links.

## Where the files live: `docs/` or `.nyra/`

The location depends on who owns the repository. File names are the same in both places.

| Repository | Docs root | Versioned |
|---|---|---|
| Work (team owns `docs/`) | `docs/` | yes |
| Third-party open source | `.nyra/`, excluded through `.git/info/exclude` | no |
| Personal | `docs/` or `.nyra/`, owner's choice | yes |

Resolution, per file:

1. **Read:** `docs/<name>` first, then `.nyra/<name>`; in a third-party repository the order is
   reversed, so the project's own `docs/` never hides what the agent wrote. Each file resolves on its
   own, so a personal repository may keep `docs/adr/` and `.nyra/pending.md`.
2. **First write:** work repository: `docs/`, asking first (as today). Third-party: `.nyra/` without
   asking, and add `.nyra/` to `.git/info/exclude`, never to `.gitignore` (that would change the
   project's tracked files and leak into pull requests). Personal: ask once; the folder of the first
   file is the choice.
3. Repository ownership comes from the `origin` URL against `REGULA_OWNERS`, a list of `host/owner`
   prefixes read through the profile scope. A match on github.com is personal, a match on any other
   host is work, and no match is third-party. When the list is unset, no repository is third-party.

Git does not carry an excluded `.nyra/` into a new worktree, so every linked worktree uses the
`index.md`, `status.md` and `pending.md` of the main checkout. Rules and settings in that folder are
not shared: a deny rule kept only there does not apply in a linked worktree. That memory has no copy
outside the clone. That is accepted: durable, cross-project knowledge is the second brain's
responsibility. This design is one layer of a layered defense, not the backup of last resort.

## `pending.md` format

Same line format the regula gate checks today:

```text
- [ ] YYYY-MM-DD <file>:<line>: <pending>. limit: <...>. trigger: <...>. origin: <commit or task>. card: t_xxxxxxxx
```

Resolved lines are marked `[x]` with date and commit, never deleted.

## Enforcement

### regula

- Context: inject `AGENTS.md` (and the agent-folder files it already loads) plus the docs-root
  `index.md` and `status.md`. Per-file caps; a file over its cap is cut at the cap with a visible
  note, never dropped whole.
- Ledger: `gate.py` looks for `pending.md` through the resolution above instead of
  `docs/MEMORIA.md` / `<agent>/PENDENCIAS.md`. When the ledger is excluded from Git, the gate
  checks the file on disk instead of the staged diff (an ignored file never appears in
  `git diff --cached`, so today every `shortcut:` would be blocked).
- Migration: the 20 repositories with `.nyra/PENDENCIAS.md` and the 3 with `docs/MEMORIA.md` move
  in one change; the old names are read as a fallback until then.

### sequela

- New role `documents`: a page declares the code it describes. Rule: a change to the code without
  a change to the page fails `sequela check` in CI and shows one line in the session.
- `lessons.md` entries with `source:` produce `documents` rows automatically. A lesson that is still
  valid is confirmed with a `reviewed: <commit>` line in the page instead of a content edit. Only the
  first `reviewed:` line in a page counts.
- Size caps checked in CI: `index.md` about 2,000 tokens, `status.md` and `lessons.md` about 8,000,
  any other page about 8,000. `pending.md` is exempt because its lines are never deleted. The counter
  and exact numbers are fixed in the plan.

### Global agent memory

The profile `MEMORY.md` keeps only what holds in every project (style, limits, environment).
Project facts move to the project's `status.md` or `lessons.md`.

## Migration of existing `MEMORIA.md`

| Section | Goes to |
|---|---|
| `D-xxx` decisions | `adr/` |
| Current state | `status.md` |
| Gotchas and incidents | `lessons.md` |
| Context and architecture | `explanation/` |
| Pending | `pending.md` |

## Testing

- regula: unit tests for path resolution (each repository type), the per-file cap, and the ledger
  check on an excluded file. Written by the `testador` profile.
- sequela: acceptance test with a real repository where a documented module changes without its
  page (fails) and with its page (passes).
- No invented fixtures: test trees come from real repositories at fixed commits.

## Not covered

- Whether tools other than Claude Code follow `@` imports inside `AGENTS.md`. Where they do not,
  the agent still gets the link.
- How much of a repository's reference can be generated (OpenAPI, settings, schemas) was not
  measured; the plan must measure it per repository.

## Decisions taken

| Decision | Choice |
|---|---|
| Project memory owner | the project, readable by any tool, not one agent |
| Docs root | `docs/` or `.nyra/` by repository ownership; same file names |
| Third-party exclusion | `.git/info/exclude`, never `.gitignore` |
| Durability of excluded memory | not this design's job; second brain covers it |
| Specs and plans | in the merge request while open; what survives becomes an ADR |
| Names | English; content in the owning team's language |
| Freshness | sequela `documents` role, deterministic, checked in CI |
