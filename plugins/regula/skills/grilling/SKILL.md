---
name: grilling
description: "Use when stress-testing a plan, decision or idea, or on any 'grill' request. Interviews the user in rounds of clarify questions until no decision is left open."
---

# Grilling

Interview the user relentlessly until you share one understanding of the plan.
Map it as a **design tree**: every decision branches into the decisions that
depend on it.

Brainstorming uses this skill for its clarifying questions; it also runs on its
own when the user only wants a plan or idea stress-tested.

## Every question goes through `clarify`

Put decisions to the user **only with the `clarify` tool**, never as options
written in chat (A/B/C lists, tables, "reply 1 or 2"). Options in prose cannot be
picked in the interactive form, and the user has to type the answer back.

- One `clarify` call per round, up to 5 questions.
- Options go only in `choices` (up to 4), never inside the question text. The
  form adds an "Other" row on its own.
- Your recommended answer is the **first** choice; with two or more choices the
  form marks it "(Recommended)" (a lone choice gets no mark, so say it in the
  question). Keep each choice short and self-contained: what happens and
  its cost.
- The question text carries the context the decision needs: why it matters, what
  each path costs, measured facts. Long context goes in one short chat message
  before the call, never the options.
- Open question with no sensible options: omit `choices`.
- More than 5 questions on the frontier: ask the 5 that unblock the most and
  leave the rest for the next round.

## Rounds

The **frontier** is every decision whose prerequisites are already settled: the
questions you can ask *now* without guessing answers you have not heard. Ask the
whole frontier in one round, then wait for the answers.

A question whose answer depends on another question still open in this round
belongs to a later round. Each answer reshapes the tree: settled decisions push
the frontier outward and unblock the questions that hung off them. Recompute the
frontier and ask the next round.

## Facts are yours, decisions are the user's

Never ask the user for something you can look up. When a frontier question needs
a fact from the environment (files, git history, config, tool output, docs),
find it first: read it yourself when it is one or two lookups, or dispatch
`delegate_task` to a read-only exploration subagent when it needs many reads. Put the fact
in the question as context. Only decisions go to the user.

## When the form fails

- `outcome` is `timed_out`, `cancelled` or `undelivered`: restate the same
  questions as a short numbered list in chat, recommended answer first, and
  stop. Silence is never approval.
- An answer with status `skipped` or `unanswered` is an open decision, not
  consent to your recommendation. Ask it again in the next round or name it as
  open.

## Done

The session is done when the frontier is empty: every branch of the tree visited,
every fact looked up, nothing silently assumed. Summarize the decisions in a few
lines and do not act on them until the user confirms the summary.
