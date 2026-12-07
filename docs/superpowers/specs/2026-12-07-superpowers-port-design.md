# Superpowers port into the plugin monorepo

**Status:** draft for review, not implemented. Runs after the monorepo moves `aegis` (today
`sysone`), `regula` (today `nyra-project`) and `concilium` (today `agent-mesh`) into `plugins/`.
Related: `2026-12-07-project-docs-design.md` (where specs, plans and decisions live).

## Problem

The upstream `superpowers` plugin (6.3.0, MIT, Jesse Vincent) is installed next to private copies of
the same skills. Measured in the private instance (`customizations/default/`):

| Skill | Copies besides the plugin | Lines differing from the plugin |
|---|---|---|
| verification-before-completion | `skills/` | 246 |
| subagent-driven-development | `skills/`, `skills/software-development/` | 2, 892 |
| systematic-debugging | `skills/`, `skills/software-development/` | 4, 499 |
| writing-plans | `skills/` | 41 |
| dispatching-parallel-agents | `skills/` | 48 |
| brainstorming, using-git-worktrees, using-superpowers | `skills/` | 8, 2, 4 |
| finishing-a-development-branch, receiving-code-review, requesting-code-review, test-driven-development, writing-skills | `skills/` | identical |

Rules that code can check (verification before claiming done, tests for changed code, review
before merge) live only as skill text. Every session also carries the `using-superpowers`
bootstrap block and the full skill index. Hermes already reports two duplicate skills it cannot
load because name and path collide.

## Rule

What code can check becomes a hook in the plugin that owns the subject. What needs judgement stays
a skill, shipped by that plugin with `ctx.register_skill(name, path)`: namespaced `plugin:skill`,
read-only, and not listed in the system prompt's skill index (Hermes docs,
`website/docs/developer-guide/plugins/index.md`, "Bundle skills"). The owning plugin's recommender
(aegis) says which skill to load.

## Mapping

| Upstream skill | Becomes | Owner |
|---|---|---|
| verification-before-completion | Hook: an answer claiming done/passing with an edit after the last run is flagged (`verify.py`; card t_4d0ce441) | aegis |
| test-driven-development | Hook: changed code without a new or run test routes to `testador` (card t_135e2aab); RED/GREEN steps stay a skill | aegis |
| systematic-debugging | Skill | aegis |
| writing-skills | Skill, merged with `hermes-agent-skill-authoring` into one | aegis |
| brainstorming | Skill; output location per the project docs spec | regula |
| writing-plans | Skill; same location change | regula |
| finishing-a-development-branch | Removed: regula already blocks PR/merge without `nyra/revisor` and `nyra/homologador` | regula |
| using-git-worktrees | Removed: concilium and Kanban create worktrees in code | concilium |
| dispatching-parallel-agents, executing-plans, subagent-driven-development | One skill about `agent_spawn`, cards and bots (testador, revisor, homologador); upstream versions use generic subagents | concilium |
| receiving-code-review | Short skill: a finding is a hypothesis until its `file:line` is checked | concilium |
| requesting-code-review | Removed: replaced by the `revisor` bot and `revisor-review` plugin | none |
| using-superpowers | Removed: aegis's recommender does this; the bootstrap block goes away | none |

## Migration

1. Before porting a skill, diff every private copy against the plugin and keep what the private
   copy adds (the three heavily diverged ones first).
2. Port per owner, in the owner's monorepo card. Each ported skill drops its private copies in the
   same change, so no name exists twice.
3. Remove the `superpowers` plugin and the bootstrap from the private instance in the adoption card
   (monorepo 9/9).
4. Text taken from upstream keeps attribution in `NOTICE` (MIT).

## Testing

- Hooks: unit tests per rule against real transcripts, written by `testador`.
- After removal: `skill_view` of every removed name fails or resolves to the new `plugin:skill`;
  no skill name exists twice (`hermes skills list` shows no collision warning).

## Not covered

- The upstream `SessionStart` hook script is not in the vendored copy (`hooks/` holds only
  `hooks.json` and `hooks-cursor.json`); where the Hermes bootstrap block is injected today was not
  traced. The adoption card must find and remove it.
- Upstream updates after the port are not tracked; the port is a fork of the text.
