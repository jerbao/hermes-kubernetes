---
name: writing-plans
description: Use when you have a spec or requirements for a multi-step task, before touching code
---

# Writing Plans

## Overview

Write comprehensive implementation plans assuming the engineer has zero context for our codebase and questionable taste. Document everything they need to know: which files to touch for each task, code, testing, docs they might need to check, how to test it. Give them the whole plan as bite-sized tasks. DRY. YAGNI. TDD. Frequent commits.

Assume they are a skilled developer, but know almost nothing about our toolset or problem domain. Assume they don't know good test design very well.

**Announce at start:** "I'm using the writing-plans skill to create the implementation plan."

**Context:** If working in an isolated worktree, it should have been created via the `superpowers:using-git-worktrees` skill at execution time.

**Save plans to:** `<docs-root>/plans/YYYY-MM-DD-<feature-name>.md` (docs root: `docs/` or the agent folder, as regula resolves `pending.md`; deferred items go to `pending.md`, not the plan)
- (User preferences for plan location override this default)

## Scope Check

If the spec covers multiple independent subsystems, it should have been broken into sub-project specs during brainstorming. If it wasn't, suggest breaking this into separate plans — one per subsystem. Each plan should produce working, testable software on its own.

## File Structure

Before defining tasks, map out which files will be created or modified and what each one is responsible for. This is where decomposition decisions get locked in.

- Design units with clear boundaries and well-defined interfaces. Each file should have one clear responsibility.
- You reason best about code you can hold in context at once, and your edits are more reliable when files are focused. Prefer smaller, focused files over large ones that do too much.
- Files that change together should live together. Split by responsibility, not by technical layer.
- In existing codebases, follow established patterns. If the codebase uses large files, don't unilaterally restructure - but if a file you're modifying has grown unwieldy, including a split in the plan is reasonable.

This structure informs the task decomposition. Each task should produce self-contained changes that make sense independently.

## Task Right-Sizing

A task is the smallest unit that carries its own test cycle and is worth a
fresh reviewer's gate. When drawing task boundaries: fold setup,
configuration, scaffolding, and documentation steps into the task whose
deliverable needs them; split only where a reviewer could meaningfully
reject one task while approving its neighbor. Each task ends with an
independently testable deliverable.

## Bite-Sized Task Granularity

**Each step is one action (2-5 minutes):**
- "Write the failing test" - step
- "Run it to make sure it fails" - step
- "Implement the minimal code to make the test pass" - step
- "Run the tests and make sure they pass" - step
- "Commit" - step

## Plan Document Header

**Every plan MUST start with this header:**

```markdown
# [Feature Name] Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** [One sentence describing what this builds]

**Architecture:** [2-3 sentences about approach]

**Tech Stack:** [Key technologies/libraries]

**Spec:** [path to the spec/design doc this plan implements — the plan
argues from the spec, so the spec travels with it; executors read both]

## Global Constraints

[The spec's project-wide requirements — version floors, dependency limits,
naming and copy rules, platform requirements — one line each, with exact
values copied verbatim from the spec. Every task's requirements implicitly
include this section.]

---
```

## Task Structure

````markdown
### Task N: [Component Name]

**Files:**
- Create: `exact/path/to/file.py`
- Modify: `exact/path/to/existing.py:123-145`
- Test: `tests/exact/path/to/test.py`

**Interfaces:**
- Consumes: [what this task uses from earlier tasks — exact signatures]
- Produces: [what later tasks rely on — exact function names, parameter
  and return types. A task's implementer sees only their own task; this
  block is how they learn the names and types neighboring tasks use.]

- [ ] **Step 1: Write the failing test**

```python
def test_specific_behavior():
    result = function(input)
    assert result == expected
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/path/test.py::test_name -v`
Expected: FAIL with "function not defined"

- [ ] **Step 3: Write minimal implementation**

```python
def function(input):
    return expected
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/path/test.py::test_name -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add tests/path/test.py src/path/file.py
git commit -m "feat: add specific feature"
```
````

## No Placeholders

Every step must contain the actual content an engineer needs. These are **plan failures** — never write them:
- "TBD", "TODO", "implement later", "fill in details"
- "Add appropriate error handling" / "add validation" / "handle edge cases"
- "Write tests for the above" (without actual test code)
- "Similar to Task N" (repeat the code — the engineer may be reading tasks out of order)
- Steps that describe what to do without showing how (code blocks required for code steps)
- References to types, functions, or methods not defined in any task

## Self-Review

After writing the complete plan, look at the spec with fresh eyes and check the plan against it. This is a checklist you run yourself — not a subagent dispatch.

**1. Spec coverage:** Skim each section/requirement in the spec. Can you point to a task that implements it? List any gaps.

**2. Placeholder scan:** Search your plan for red flags — any of the patterns from the "No Placeholders" section above. Fix them.

**3. Type consistency:** Do the types, method signatures, and property names you used in later tasks match what you defined in earlier tasks? A function called `clearLayers()` in Task 3 but `clearFullLayers()` in Task 7 is a bug.

If you find issues, fix them inline. No need to re-review — just fix and move on. If you find a spec requirement with no task, add the task.

## Naming and Existing Plans

- Treat placeholder letters in a user's explanation as examples, not approved
  names. Use descriptive terms such as upload limit, rolling window, and
  retention; do not keep repeating the letters or turn them into config keys.
- Extend an existing project plan when it already owns the next phase; avoid
  a second competing plan. Clearly separate planned checks from executed proof.
- When planning from an exploratory prototype, inspect sampling/truncation
  shortcuts before promoting its signatures or measured counts to acceptance
  criteria. Preserve complete context where the feature requires it.

## Ground the Plan Before Saving

- Read every path, count, constant, signature and enum variant the plan cites from the repo before saving. A note such as "confirm the variant names before writing" is a placeholder: resolve it and write "checked at file:line". Directories with similar names are the usual trap (a folder named after the data may hold download scripts, while the real fixtures sit under a crate's `tests/fixtures/`); list the folder and validate the files' shape before naming them as test data.
- A plan that moves data to a new store starts with an inventory of every reader of the source: grep the non-test callers in every language of the repo, and list which fields each one needs. Size the record for the union of those fields, and measure it compressed before choosing a reduced format; structured game or config data often compresses so well that the full record costs the same as the reduced one, and a reduced record forces a second migration for the next consumer.
- Put the decisions the user must make (TTLs chosen without measurement, new network access, writes to an unbacked-up database, legacy routes left in place against the spec) in the handoff message as a short numbered list, separate from risks.
- Follow the format and language of the plans already in the repo's plans directory when they differ from the header template above.
- When an approved prototype or mockup is the spec, commit it next to the plan and state in the phase rules that it is the base of every task (layout, colors, texts, behavior), how it is translated (rewritten in the real stack, not copied), that deviations need user approval, and how to open each approved state directly (URL fragments or flags). A single "see prototype" link leaves executors guessing whether it is binding.
- Before citing an artifact in the plan, check it is actually committed: `git check-ignore -v <path>` — repos often ignore `*.png`/captures, and a plan that points at a file that never landed is a broken reference.
- For each feature that depends on unobserved behaviour (a protocol message never seen, a UI flow never captured), write the missing evidence as the task's first step and list what the user must do to produce it in the handoff, instead of planning the implementation as if the fact were known.
- Where test files belong to a delegated test writer, a task carries a numbered behavior contract (one rule per test, the real data to use, a non-vacuity condition, the mutations that must die, the lint and format commands) instead of test code.

## Keeping a Living Plan Current

- A review finding marked "can wait until X exists" is not recorded until it is in the plan: add it as the first step (prerequisite) of the task that introduces X, with the failure mechanism and the test that proves the fix. If X has no task yet, create one. An item only mentioned in a chat reply or an agent report is lost once that conversation ends.
- When review rounds change what a task must guarantee, add a step to that task stating the decided behavior and its tests, and point to where any deferred part now lives, so the plan matches the code that ships.
- **When a review shows the numbers recorded in the plan describe the harness and not the system, correct the plan file itself (a PR), not just the chat.** A plan that says "1.600 characters pass" reads as a fact about the pod to every later reader, and the next session sizes an HPA from it. Rewrite the passage to state the topology the number came from, what it does and does not prove, and what still has to be measured for the pod — then open the plan PR alongside the code PR. The same applies to a limit the code no longer has: delete the sentence instead of annotating it.
- **A plan that renames a migration number must also rename it in the harness that checks the list.** The "1..=N, no gap" check reads the migrations directory, so a branch that adds `011` while another holds `010` leaves a hole and every DB test fails with "wrong migrations applied". When two branches add a migration, the second one renumbers ON REBASE against the current base instead of reserving a number in advance; a reserved number is only safe if the branch holding it merges first. Put the renumbering in the task's steps, not in a chat reply.
- When the owner settles an open rule of a task (thresholds, what counts as an event), rewrite that task with the rule AND the current code it builds on (the exact file/lines that already produce the data, what is still missing), replacing stale references to removed code or languages, instead of appending a note under the old text. Check the last task number of the phase before numbering a new one.
- Plan edits on a docs branch: work in a separate worktree of that branch (`git worktree add <dir> <branch>`) rather than switching the main checkout, which agents and builds may be using.

## Auditing which plan tasks are actually done

A plan's checkboxes are only useful if each one is evidence-backed. When reconciling a plan against the code (or when an agent does it for you), apply these rules:

- **Mark `[x]` only with evidence next to it** — the PR number or the short commit hash, and the file or test that proves it. A box without a reference is an opinion; the next reader cannot tell a merged task from a hopeful one.
- **A half-done step stays `[ ]` with the missing piece named in one line.** Do not mark the step done because the bulk of it landed.
- **Search every repo the work could live in before calling a task open.** Cluster state, HPA settings, manifests and GitOps files usually live in a sibling repo (manifests, infra), not in the code repo. "That repo does not exist" read from the code repo is a false negative, and it silently turns a delivered task into an open one. Check the sibling repos (and the live cluster) before marking anything open, and correct the task text when it names a repo that has moved.
- **When the task text describes code that has since been replaced, rewrite the task** instead of leaving it pointing at a deleted path: the box then describes a contract nobody can verify.
- **Give an auditing agent the repo list, and spot-check its "does not exist" claims yourself.** A single-repo audit produces confidently wrong open boxes; verify each one that names a missing artifact before shipping the plan.

## Execution Handoff

After saving the plan, offer execution choice:

**"Plan complete and saved to `<docs-root>/plans/<filename>.md`. Two execution options:**

**1. Subagent-Driven (recommended)** - I dispatch a fresh subagent per task, review between tasks, fast iteration

**2. Inline Execution** - Execute tasks in this session using executing-plans, batch execution with checkpoints

**Which approach?"**

**If Subagent-Driven chosen:**
- **REQUIRED SUB-SKILL:** Use superpowers:subagent-driven-development
- Fresh subagent per task + two-stage review

**If Inline Execution chosen:**
- **REQUIRED SUB-SKILL:** Use superpowers:executing-plans
- Batch execution with checkpoints for review
