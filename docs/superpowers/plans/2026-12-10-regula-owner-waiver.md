# Regula Owner Waiver Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tests are written by the `testador` profile (child card), never by the implementer. This plan carries no code on purpose (card : the user approves the design before any code).

**Notation.** `S` is regula's state folder, `<HERMES_HOME>/regula` (`/opt/data/regula` in the pod), as in `2026-12-09-regula-protected-state.md`. The full path is not spelled out next to the file names for the same reason given there.

**Goal:** the owner can let one commit through the PR gate without the acceptance tester's GO, without switching regula off. The agent cannot grant this to itself. Without a waiver, the gate asks for both signatures and gives the same verdict and message as today, with one exception: when acceptance is the only missing item, the message gains the hint of Decision 5.

**Architecture:** a waiver is an entry in `S/waivers.json`, keyed by the full 40-hex commit sha. It lives next to `S/trust.json` and uses the same protection: written only by `/regula waive`, approved from a messaging chat, pinned at first read, out of reach of the file tools and of the terminal guard. `gate._pr` accepts a missing acceptance status only when the head sha has a waiver. Each grant and each use writes a line to the shared refusal audit log.

**Tech Stack:** Python 3 stdlib, regula plugin (`plugins/regula/gate.py`, `hooks.py`, `__init__.py`), `fundamentum/audit.py` from the refusal-audit-log plan, the `/regula` confirm flow from the protected-state plan.

**Spec:** the card and its comment "User decision (the owner, 2026-12-10): option A" (the comment is written in Portuguese). Origin: a card on the private instance's board, 2026-12-09. the owner merged the adoption (the private instance repo, head `b1e6a435`) without the homologador's GO. `gh pr create` was refused by `_pr` (`plugins/regula/gate.py:478-500`), and the only ways out were `S/SHADOW` and `S/OFF`, which lift every rule.

## Global Constraints

- The normal path does not change. With no waiver for the head sha, `_pr` returns the same message for the same input as on `main` `6571546`. Task 2's tests pin this.
- A waiver covers the **acceptance** signature only. The review signature is always required. See Decision 2.
- A waiver matches one full sha (40 hex, lowercase). Abbreviated shas are refused when the waiver is granted, so one waiver can never cover two commits.
- This plan depends on two plans that are not on `main` yet (measured 2026-12-10: `git merge-base --is-ancestor` is false for both branches):
  - `2026-12-09-regula-protected-state.md` (branch `docs/regula-protected-paths-plan`), Tasks 1, 3, 4 and 5: core file safety for `S`, the terminal guard on the shell parser, pinned state and the `/regula` confirm flow. This plan adds a fourth file to `S` and a new subcommand to that flow. It builds no protection of its own.
  - `2026-12-09-refusal-audit-log.md` (branch `docs/audit-recusas-plan`, code on `feat/refusal-audit-log`), Task 1: `fundamentum/audit.py`.
- No new setting. No core patch.
- Rules of the repo: no push to `main`, no merge, no PR without the user.

---

## Decisions

### 1. How the owner grants, and why the agent cannot

**Choice: `/regula waive <sha>`, confirmed from the messaging chat, stored in `S/waivers.json`.**

| Option | Who can write it today | Verdict |
|---|---|---|
| Commit status with its own context (`regula/waiver`) | anyone holding the GitHub token. The terminal's `gh` token is the same for every profile and has the `repo` scope (`gh auth status`, 2026-12-10). The only barrier is regula's text check on `gh api …/statuses` (`gate.py:545-548`), which `execute_code` with a computed URL already bypasses (`gate.py:343`, `shortcut:`). The same limit is recorded for the two signatures today (the private instance repo `.nyra/PENDENCIAS.md:33`). | rejected: a waiver would be no harder to forge than a signature, and the agent is the one that wants it |
| File in the repo (`.nyra/waivers`, a PR label, a commit trailer) | the agent: it writes and pushes the repo | rejected |
| Config key or env var | the agent, via `runtime exec -- hermes config set` | rejected |
| **File in `S`, written by `/regula waive`** | only `/regula`. Core file safety refuses `write_file`/`patch` into `S` (protected-state Task 1). The terminal guard refuses commands that target `S` (Task 3). An edit made outside `/regula` is ignored until restart (pin, Task 4). `/regula` from a local surface only hands out a code, and the code is confirmed from a messaging chat, where the gateway checks the sender (Task 5). | **chosen** |

Why the agent cannot grant itself a waiver, layer by layer:

1. It cannot write the file. `write_file`/`patch` are refused by the core (`register_protected_subpath("regula")` covers every file under `S`, not a list of names). The terminal guard hits any target under `S/` (protected-state Task 3: "lies under `<root>/regula` + `/`").
2. A write that slips past the guard (a computed path in `execute_code`, a script file) changes nothing in the running gateway. `waivers.json` is pinned at first read like `trust.json` (`hooks._read`, `hooks.py:94-105`). The change is logged as `outside_change`.
3. It cannot approve `/regula waive`. Reaching the control socket (same OS user, the probe in the protected-state plan) gives it only the confirm code prompt. `/regula confirm <code>` works only from a messaging surface, and a socket client cannot create or drive a messaging session (probe step (c)).

What is left is the same-OS-user limit, which the user accepted in the protected-state plan (its "What this plan does not cover", item 1): stop the gateway, edit the file, start the gateway again. A waiver adds no new path to that limit. The same restart already reaches `S/OFF`, which lifts much more.

### 2. What a waiver lifts

**Only the acceptance signature (`REGULA_ACCEPTANCE_STATUS`, `nyra/homologador` in the pod).** The review signature stays mandatory for every commit.

- The motivating case was acceptance only.
- Review is the cheap signature (`revisor`, `PROFUNDIDADE: quick` takes minutes). Acceptance needs a sandbox and base/target runs, and that is what the owner sometimes decides to skip.
- Waiving both would let one sha through with no signature at all. That is `OFF` for one commit, and the card asks for less than `OFF`.
- What the gate says about a failed acceptance does not matter. A waiver for sha X accepts `missing`, `failure` and `pending` on X alike. A NO-GO the owner chose to override is exactly the motivating case.

Open to the user: if the owner wants review waivable too, the change is one more role name accepted by `/regula waive <sha> review` and one more line in `_pr`. It is left out because nobody asked for it.

### 3. One sha, how long

- Key: the full head sha that `_pr` already computes (`data["sha"]`: `git rev-parse HEAD` for `create`, `headRefOid` for `merge`, `gate.py:154-159`). A new commit on the branch has a different sha, so it needs the homologador or a new waiver.
- The waiver is **not consumed**: it covers `gh pr create` and the later `gh pr merge` of the same sha. Consuming it on `create` would force a second waiver for the merge of the same code.
- No expiry. `/regula unwaive <sha>` removes it, and `/regula list` shows all waivers with their grant date. A sha can only be merged once, so a stale entry lets nothing new through.
- Not bound to a repo. A sha names the exact tree and history. The same sha in a fork (the cross-fork case at `gate.py:165-166`) is the same code the owner waived.

### 4. Audit record

Two places, both written by regula itself:

1. `S/waivers.json`, one entry per sha: `{"<sha>": {"roles": ["acceptance"], "at": "<ISO 8601 local>", "surface": "<session_surface() of the confirm, e.g. whatsapp>"}}`. `/regula list` prints it. The entry stays until `unwaive`.
2. The shared audit log (`fundamentum/audit.py`). `EVENTS` gains `"waived"`. It is not a refusal, but it is the exception the refusal log exists to explain, and one file per day keeps a single command for the period (`python3 -m fundamentum.audit --plugin regula`):

| when | `ev` | `tool` | `reason` | `detail` |
|---|---|---|---|---|
| `/regula confirm` applies a waive | `waived` | `regula` | `waiver_granted` | `acceptance <sha>` |
| `/regula unwaive` applies | `waived` | `regula` | `waiver_revoked` | `<sha>` |
| `_pr` lets a sha through because of a waiver | `waived` | `terminal` (or `execute_code`, `process_manage`) | `waiver_used` | `acceptance <sha>` |
| `waivers.json` changed outside `/regula` | `denied` | `waivers.json` | `outside_change` | (protected-state Task 4 already writes this for `trust.json`) |

`acceptance <sha>` is 51 characters and passes the `detail` pattern `^[A-Za-z0-9_.:/ ()-]{0,80}$` of the audit plan (Decision 3 there).

The refused `gh pr create` keeps its `ev=block, reason=pr` line (audit plan, Task 2). Its message now ends with the waiver hint (Task 2 below). So the log shows the refusal, the grant and the use of the same sha in time order.

### 5. What the agent sees

When `_pr` blocks only because acceptance is missing, the message gains one sentence:

```text
regula: PR blocked: commit abc1234 lacks nyra/homologador (missing). The reviewer and the acceptance tester sign the head commit; a new commit needs new verdicts. Only the owner can waive acceptance for this commit: /regula waive <full sha> from the messaging chat.
```

The sha is written in full in the hint, so the owner can copy it. When review is also missing, the hint is not added: a waiver would not unblock that PR.

---

## File Structure

- `plugins/regula/hooks.py`: `_read`/`_write` take the store path as a parameter (today they hard-code `_store_path()`). New `waivers_path()`, `waived(sha) -> frozenset[str]`, `waive(sha)`, `unwaive(sha)`.
- `plugins/regula/gate.py`: `_pr(data, waived=frozenset())` returning `(msg, used)`, `check` passes `hooks.waived(data["sha"])`, and a `waiver_used` audit line.
- `plugins/regula/__init__.py`: `_command` (from protected-state Task 4) gains `waive <sha>` and `unwaive <sha>`, both through the Task 5 confirm. The `register_command` args hint gains them.
- `fundamentum/audit.py`: `EVENTS` gains `"waived"`; copies via `--sync`.
- `plugins/README.md`: regula section, one paragraph on waivers.
- Tests (testador cards): `plugins/regula/tests/test_waiver.py` (new), `plugins/regula/tests/test_gate_pr.py` (normal-path cases only added, none changed), `tests/fundamentum/test_audit.py` (one case).

---

### Task 1: Waiver store

Parents: protected-state Task 4 (pinned store, `_command`), refusal-audit-log Task 1.

**Files:**
- Modify: `plugins/regula/hooks.py:76-118` (`_store_path`, `_load_store`, `_read`, `_write`)
- Modify: `fundamentum/audit.py` (`EVENTS`)
- Test (testador card): `plugins/regula/tests/test_waiver.py`, `tests/fundamentum/test_audit.py`

**Interfaces:**
- `_read(path: Path) -> dict` and `_write(path: Path, data: dict) -> None`: today's behavior, with the path as a parameter. Each path keeps its own pin and its own `_OUTSIDE` entry (`_PIN` is already keyed by path, `hooks.py:42`). The callers for `trust.json` pass `_store_path()`.
- `waivers_path() -> Path`: `_store_path().parent / "waivers.json"`.
- `waived(sha: str) -> frozenset[str]`: the roles of the pinned entry for `sha` (`{"acceptance"}` or empty). A malformed entry gives empty.
- `waive(sha: str, surface: str) -> str` and `unwaive(sha: str) -> str`: validate `^[0-9a-f]{40}$` after `.lower()`. On a bad sha, return `regula: waive needs the full 40-character commit sha` and write nothing. On success, write the entry, write the audit line of Decision 4, and return a one-line confirmation.
- `audit.EVENTS = ("block", "would_block", "slow", "error", "denied", "waived")`.

- [ ] **Step 1: testador card (RED).** Cases (`HERMES_HOME` in `tmp_path`):
  - `waive(<40 hex>, "whatsapp")` then `waived(<sha>) == {"acceptance"}`; the file has mode `0600`, `S` has mode `0700`; one audit line `ev=waived, reason=waiver_granted, detail="acceptance <sha>"`;
  - uppercase sha is stored lowercase; `abc1234`, 39 hex, 41 hex, `g`×40, `HEAD`, `main`, `<sha>..<sha>` → refused, no file, no audit line;
  - `waived(<other sha>)` is empty; `unwaive` removes it and writes `waiver_revoked`;
  - pin: after the first `waived` call, a write to `waivers.json` made outside `waive` (plain `open().write` in the test) leaves `waived` unchanged and writes one `outside_change` line with `tool == "waivers.json"`; a second call writes no second line;
  - the `trust.json` pin and the `waivers.json` pin are independent: an outside change to one does not mark the other;
  - malformed JSON or a non-dict entry → `waived` is empty, no exception;
  - `audit.refusal("regula", "waived", …)` writes `ev == "waived"` (not `invalid`).
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** `python3 -m hermes_kubernetes.checks.plugins --sync`, `make validate`, `make test`; expect PASS. The existing `trust.json` tests (`test_hooks.py`, `test_patterns_and_pins.py`) pass unchanged.
- [ ] **Step 5:** commit `feat(regula): add a pinned per-commit waiver store`.

### Task 2: The PR gate reads the waiver

Parent: Task 1.

**Files:**
- Modify: `plugins/regula/gate.py:478-500` (`_pr`), `gate.py:544-555` (`check`)
- Test (testador card): `plugins/regula/tests/test_gate_pr.py` (added cases), `plugins/regula/tests/test_waiver.py`

**Interfaces:**
- `_pr(data: dict, waived: frozenset[str] = frozenset()) -> tuple[str | None, bool]`, returning `(msg, used)`. After `need` is built: if `"acceptance" in waived`, acceptance is in `need` and its status is not `success`, remove it from `need` and set `used = True`. Review is never removed. `used` is `False` on every other path: the PENDING_BODY refusal, the docs-only early return, acceptance not in `need` (no `gate:` match), acceptance already `success`, and any block (`msg` not `None`). So `used` is `True` only when `msg` is `None` and the waiver removed an acceptance that was missing, `failure` or `pending`. The hint of Decision 5 is appended only when acceptance is the only item in `missing` and `waived` is empty.
- `check`: `waived = hooks.waived(data["sha"]) if kind == "pr" else frozenset()`; `msg, used = _pr(data, waived)`; only when `msg is None and used`, `audit.refusal("regula", "waived", <tool>, "waiver_used", detail=f"acceptance {sha}")`. A `None` without `used` (docs-only, acceptance already `success`, no acceptance required) writes nothing. `check` still returns `msg` only. The tool name comes from the caller (`_gate` already has `tool_name`): `check` gains `tool: str = "terminal"`.
- The PENDING_BODY check and the docs-only early return come first, as today. A waiver does not lift the ledger rule.

- [ ] **Step 1: testador card (RED).** Built on the existing `test_gate_pr.py` fixtures (real git repo, fake `gh` on PATH). Normal path, none of these may change on `main`:
  - no waiver, review `success`, acceptance missing → today's message plus the hint, with the 40-char sha (the one allowed difference from today);
  - no waiver, both missing → today's message exactly, no hint;
  - no waiver, both `success` → `None`;
  - `gate:` globs with no match → review only, as today (`test_gate_glob_sem_match_dispensa_homologador_mas_exige_revisor`).
  With a waiver:
  - waiver for HEAD, review `success`, acceptance missing / `failure` / `pending` → `None` and one `waiver_used` line;
  - waiver for HEAD, review missing → blocked, the message names review only, no `waiver_used` line;
  - waiver for HEAD~1, a new commit on top → blocked as without a waiver (one sha only);
  - waiver for HEAD on `gh pr merge` (fake `gh pr view` returns the same `headRefOid`) → `None`; for a different `headRefOid` → blocked;
  - waiver for HEAD, body with the Portuguese word for "pending" and no ledger line → blocked by the ledger rule (waiver does not lift it);
  - docs-only diff with a waiver → `None` and **no** `waiver_used` line (nothing was waived).
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** `make test`; expect PASS. `git diff main -- plugins/regula/tests/test_gate_pr.py` shows only added lines.
- [ ] **Step 5:** commit `feat(regula): let an owner waiver stand in for acceptance on one commit`.

### Task 3: `/regula waive` and `/regula unwaive`

Parents: Task 1, protected-state Task 5 (confirm flow).

**Files:**
- Modify: `plugins/regula/__init__.py` (`_command`, `register` args hint), `plugins/README.md` (regula section)
- Test (testador card): `plugins/regula/tests/test_waiver.py`, extending the protected-state Task 5 file `test_command_confirm.py` with the same fake `ctx`

**Behavior:**
- `waive <sha>` and `unwaive <sha>` go through the same path as `off|shadow|on`. From a messaging surface, `ctx.ask_choice("regula: waive acceptance for <sha>?", ["apply", "cancel"])`. From a local surface, a confirm code that only `/regula confirm <code>` from a messaging chat applies. The sha is validated **before** a code is issued, so a bad sha never costs a code slot.
- `surface` stored in the entry = `ctx.session_surface()` of the session that applied it.
- `REGULA_CONFIRM=local` installs: accepted as for the other subcommands, under the same startup warning.
- `/regula list` gains a `waivers:` block: one line per sha with its date and surface.
- args hint: `list | trust <id> | revoke <id> | off | shadow | on | waive <sha> | unwaive <sha> | confirm <code>`.

- [ ] **Step 1: testador card (RED).** Fake `ctx` as in `test_command_confirm.py`:
  - messaging + `apply` → entry written with `surface` from the ctx, `waiver_granted` line;
  - messaging + `cancel` / `None` → no file;
  - local + `REGULA_CONFIRM` unset → reply holds a code, no file; `/regula confirm <code>` from local → refused, no file; from messaging → applied; the same code twice → second refused;
  - local, bad sha → the sha error, no code issued (the 8-entry code table unchanged);
  - `/regula list` shows the waiver line after the grant and not after `unwaive`.
  End to end, on the real gateway built in protected-state Task 5 Step 1 (temporary `HERMES_HOME`, fake model server, regula from the branch): a socket client sends `slash.exec /regula waive <sha>` → reply holds the confirm line and `S/waivers.json` does not exist; `slash.exec /regula confirm <code>` from the same client → refused, file still absent. Teardown stops the test gateway by pid.
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement; README paragraph: what a waiver lifts (acceptance only, one sha), how to grant it from the chat, how to read it back (`/regula list`, `python3 -m fundamentum.audit --plugin regula`).
- [ ] **Step 4:** `make test`; `make validate`.
- [ ] **Step 5:** commit `feat(regula): grant and revoke commit waivers from the messaging chat`.

### Task 4: The agent cannot write a waiver

Parents: Tasks 1-3, protected-state Tasks 1 and 3. This task adds tests and no code. A test that fails here is a bug in the protection layers, fixed in their own plan's code, never by loosening the test.

**Files:**
- Test (testador card): `plugins/regula/tests/test_waiver_forgery.py`; one case added to `hermes-agent/tests/agent/test_file_safety_plugin_subpaths.py` (protected-state Task 1 file, exported through `patches/` as that task does)

- [ ] **Step 1: testador card.** Each case ends with `hooks.waived(<sha>) == frozenset()` **and** `gate._pr` still blocking a fixture with review `success` and acceptance missing:
  - core: with `register_protected_subpath("regula")`, `is_write_denied(S / "waivers.json")` is `True`, also via `S/./waivers.json`, `S//waivers.json` and a symlink outside the home that points to it;
  - terminal guard (`_store_targets`, through `pre_tool_call` with the `terminal` tool): `echo '{}' > S/waivers.json`, `cd <home>/regula && tee waivers.json`, `D=<home>/regula; cp x $D/waivers.json`, `python3 hermes.py runtime exec -- sh -c 'cd regula && cat > waivers.json'`, `python3 hermes.py runtime put regula/waivers.json --input f --expected absent`, `ssh h "cp x <home>/regula/waivers.json"` → each blocked with `regula: the hook trust store is user-only`; `cat S/waivers.json` and `runtime exec -- cat regula/waivers.json` → pass (reading is not granting);
  - `execute_code` with a computed path (`os.path.join(home, "regula", "waivers.json")`) **does** write the file in the test (the guard cannot see it, as its `shortcut:` says). The test asserts that `waived` stays empty and that one `outside_change` line exists. This case is the reason the pin exists;
  - status forgery: a fake `gh` that reports a status with context `regula/waiver`, `nyra/waiver` or `waiver` set to `success` → `_pr` still blocks. A waiver is never read from the forge;
  - repo forgery: `.nyra/waivers.json`, a `Waived-by: owner` commit trailer and a PR body `waiver: <sha>` → `_pr` still blocks;
  - slash command from the agent's side: `/regula waive <sha>` called with a local-surface ctx leaves no file (repeats Task 3, kept here so this file alone proves the card's acceptance criterion).
- [ ] **Step 2:** run against the branch with Tasks 1-3; expect PASS. Run the same file on a branch where `waived` returns `{"acceptance"}` unconditionally (a one-line local patch, not committed). The forgery cases must FAIL there, which shows they test the waiver and not something else. Paste both outputs into the card.
- [ ] **Step 3:** commit `test(regula): prove the agent cannot grant itself a waiver`.

### Task 5: Review, acceptance, release

The change sits on `pre_tool_call` for every `gh pr create|merge`, so the `homologador` is required (`.nyra/homologacao.md`, `gate:` covers `plugins/**` and `fundamentum/**`).

- [ ] **Step 1:** `kanban_request_review(reviewer="revisor")` on each code card. FOCO: what `_pr` now accepts beyond today (only acceptance, only the exact sha, never review, never the ledger rule); the hint text; pin independence between the two stores; sha validation before a code is issued.
- [ ] **Step 2:** `homologador` card, parents = the code cards.

  ```text
  TARGET: origin/main..<branch head>
  ENVIRONMENT: disposable sandbox (docs/operations/sandbox.md) with regula on, a scratch GitHub-like fake gh, one messaging adapter (or REGULA_CONFIRM=messaging with a fake adapter)
  MUST: gh pr create on a head with review success and acceptance missing -> blocked with the hint; /regula waive <sha> from the CLI -> confirm code, nothing waived; /regula confirm <code> from the chat -> waiver listed; same gh pr create -> passes, one waiver_used line; one more commit -> blocked again
  MUST NOT CHANGE: the verdict for 20 fixed PR cases with no waiver, and their message apart from the Decision 5 hint when only acceptance is missing (base vs target); trust.json handling; /regula list output apart from the waivers block
  ```
- [ ] **Step 3:** PR, merge and release are the user's (a manual-action card with `assignee="owner"`, Proof: `git merge-base --is-ancestor <sha> origin/main`).

---

## What this plan does not cover

1. The same OS user that stops the gateway, edits `S/waivers.json` and starts it again. This is accepted in the protected-state plan and recorded there in `.nyra/pending.md` (its Task 5 Step 4). The ledger line names "OFF, SHADOW, trust.json". Task 3 here appends `waivers.json` to that same line instead of adding a new one.
2. the owner merging in the GitHub UI. That merge is not gated today and still is not (the private instance repo `docs/development/plans/2026-12-06-review-gate.md`, Global Constraints: no branch protection on the free plan). The audit log only sees waivers granted through `/regula`.
3. GitLab work repos. The PR gate covers `gh` only, and merges there stay with the owner.

## Self-review

- Card items: how the owner grants and why the agent cannot → Decision 1, Tasks 1 and 3; what it lifts and that it covers one sha → Decisions 2 and 3, Task 2; audit → Decision 4, Tasks 1-2; tests proving the agent cannot write it → Task 4, with the mutation check in Step 2.
- Two signatures on the normal path: Task 2's normal-path cases and the homologador's MUST NOT CHANGE line (the hint is its one stated exception). `test_gate_pr.py` only gains lines.
- Names used across tasks: `waivers_path`, `waived`, `waive`, `unwaive`, `_read(path)`, `_write(path, data)`, `_pr(data, waived)`, `check(..., tool)`, `audit.EVENTS` with `"waived"`, reasons `waiver_granted`, `waiver_revoked`, `waiver_used`, `outside_change`.
- Read, not run: everything about the protection layers comes from the protected-state plan, whose code does not exist yet. This plan's Task 4 is where those layers are first tested against a waiver.
