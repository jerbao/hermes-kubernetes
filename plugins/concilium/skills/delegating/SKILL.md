---
name: delegating
description: Use when work splits into tasks for bots or cards. Spawn, integrate and review safely.
---

# Delegating to bots and cards

A bot is a profile with its own SOUL, started with `agent_spawn(bot=...)`. A subagent
(`delegate_task`) has no SOUL, only a model. A Kanban card is work that outlives this conversation.
Pick the bots from the roster in the system prompt; any other name is refused.

## Which one

| Work | Route |
|---|---|
| One small edit you already know | Do it yourself |
| Independent tasks, no shared files | One `agent_spawn` per task, all in the same turn |
| A plan with many steps | One card per task with `parents=[...]`, or one bot per task in order |
| Tests (`tests/`, fixtures) | The tester bot; inside a card, a child card for it |
| Review of a non-trivial diff | `/concilium-review` or, inside a card, `kanban_request_review(reviewer=...)` |
| Change that can break what is not its target when it runs | The acceptance bot after review, before merge |

## The brief

Self-contained: the bot does not see this conversation. Give the goal, where to change, the done
criterion and how to check it. No angle-bracket placeholders. If the brief must list cases and
exceptions, the decision is still open: settle it first.

## Running in parallel

1. List the files each task edits and the interfaces it consumes. Parallel only when both are
   disjoint; a task that consumes another's output waits for its review.
2. Give each bot file ownership in the brief.
3. Before dispatching a plan task, look for work already done (unmerged branches, commit subjects).

## Integrating a result

A bot's summary is a self-report.

1. `agent_integrate(id, 'diff')`, then `git status -s` and `git diff --stat`: commit only this
   task's files, by path.
2. A worktree spawned from a dirty checkout carries a snapshot commit; integrate only the commits
   after it.
3. Check new dependencies and shared seams (one implementation per job, old copy gone).
4. Re-run lint and the tests of every touched package on the integrated tree; paste the counts.
5. Act on the gaps the bot lists now; a test gap goes to the tester bot, not into a caveat.
6. A result whose final text is a stub is not a delivery: check its worktree, then wake it with a
   narrow instruction.

## Fleet

- Status comes from a fresh `agent_list`, never from arithmetic.
- Bots on one provider fail together on its quota; do not wake them before it returns. A kill takes
  uncommitted work: salvage the worktree with a commit before re-dispatching.
- Each bot gets its own build/cache directory.
- Review loop: findings go to `concilium:receiving-code-review`; each fix round gets a re-review
  briefed to break the new code paths, not only to tick off the old findings.
