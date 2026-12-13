# Refusal Audit Log Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tests are written by the `testador` profile (child card), never by the implementer. This plan carries no code on purpose (card t_10b55f9b: the user approves the design before any code); each task gives exact names, signatures and test cases.

**Goal:** every refusal by a plugin of this repo (block, shadow "would block", slow hook, tool error, approval the user denied) leaves one JSON line in one shared file per day, in any mode, readable by period with one command.

**Architecture:** one recorder in `fundamentum/audit.py` (copied into each plugin by `--sync`). Each plugin records its own refusals at the one place where they leave it: the hook wrapper for gates (regula `_switched`, aegis `pre_tool_call`), a `post_tool_call` observer filtered to the plugin's own tools for tool plugins (concilium, vestigium). One writer per refusal, so no duplicates and the plugin name is exact. The line holds codes and ids, never the message or the command; the full text stays where Hermes already keeps it (`state.db`, `messages.tool_call_id`).

**Tech Stack:** Python 3 stdlib (`json`, `os`, `time`, `datetime`, `argparse`, `re`), Hermes plugin hooks `pre_tool_call` / `post_tool_call`, `fundamentum` copy mechanism (`python3 -m hermes_kubernetes.checks.plugins --sync`).

**Spec:** card t_10b55f9b (board hermes-kubernetes) and its comment of 2026-12-09 (decision of the user: every refusal, every plugin, any mode; the report tool waits for one week of data).

## Global Constraints

- No message text and no command text in a line. Free text is allowed only in `detail`, and the recorder drops any `detail` that does not match `^[A-Za-z0-9_.:/ ()-]{0,80}$`.
- File: `<root>/audit/refusals-YYYYMMDD.jsonl`, `<root>` = the Hermes root (`/opt/data` in the pod; a profile home `<root>/profiles/<name>` maps to the same root). Day in local time (`TZ=America/Fortaleza`, `deploy/kubernetes/deployment.yaml:54`).
- Retention: 30 days, pruned on write by file mtime (same mechanism as `plugins/aegis/gates/audit.py:27-29`).
- Recording never breaks a tool call: every `OSError` is swallowed, every other exception too (one `logger.debug`).
- One `os.write` per line on a file opened with `O_APPEND`, line < 1 KiB, so concurrent writers (threads, kanban worker processes) never interleave.
- Settings: none. Nothing here needs a choice.
- `requires_hermes` stays as it is in every `plugin.yaml`; `post_tool_call` with `status`, `tool_call_id` and `error_type` already exists in the pinned Hermes (`tools/calls.py:75-97`, `agent/tool_executor.py:677`).
- Rules of the repo: no push to `main`, no merge, no PR without the user.

---

## What was measured (main e7592a3, pod on 2026-12-09)

| Source | Today | Gap |
|---|---|---|
| aegis | `audit.write("gates", {"ev": "block"/"would_block", ...})` at `plugins/aegis/__init__.py:70,101,108`; files `<root>/aegis/gates-*.jsonl`, 7 days | only aegis, mixed with non-refusal events (`stalled`, `wait`) |
| regula | 13 `{"action": "block"}` returns; only `shadow.jsonl` in shadow mode (`plugins/regula/__init__.py:770-780`), and only for load failures | normal-mode blocks leave nothing |
| concilium | `_err(...)` at `plugins/concilium/__init__.py:142,150` and 26 sites in `agent_mesh/core.py` | nothing |
| vestigium | `_out({"error": ...})` at `plugins/vestigium/__init__.py:124,139,143,150,155,161` | nothing |
| aedilis, sequela | no refusal path (aedilis sweeps, sequela only appends a line) | none |
| Hermes core | a `pre_tool_call` block reaches `post_tool_call` with `status="blocked"`, `error_type="plugin_block"` (`agent/tool_executor.py:667-678`, `agent/agent_runtime_helpers.py:2021-2029`); a callback over `plugins.hook_callback_timeout` (30 s) becomes the block `pre_tool_call plugin callback timed out or is still running` (`hermes_cli/plugins_dispatch.py:67,312`) | the core does not say which plugin blocked |

Volume, measured in the pod: the old aegis (`sysone`) wrote at most 334 lines / 87 KB per day to `gates-*.jsonl` (2026-12-08). Thirty days of refusals is a few MB; the PVC has 3.8 GB free.

`state.db` already holds every refusal text (tool messages, `tool_call_id`): in the root profile, 42 messages with `could not evaluate the gate` and 178 with `pre_tool_call plugin callback timed out` since the oldest session. So the log only needs ids to point there.

Deploy note: the pod still runs `sysone`, `nyra-project` and `agent-mesh` (old names; `/opt/data/config.yaml`, `plugins.enabled`). The log starts when the monorepo plugins are live (cards t_92c2d199, t_745a74d3). The old plugins get nothing: they are being replaced.

## Decisions

1. **Where the recorder lives:** `fundamentum/audit.py`. It is the shared code every plugin already carries, so an external install stays self-contained. It does not import `aegis.core.switches`; it copies the 3-line root rule (`switches.root`, `plugins/aegis/core/switches.py:51-54`).
2. **Who writes a line:** the plugin that refused, at its exit point. Not a single `post_tool_call` observer for every `blocked` status: several plugins would each register it (duplicate lines), and the core passes only the message, so the plugin would be guessed from text.
3. **What a line holds** (short keys, as `aegis/gates/audit.py` already does):

| key | value | example |
|---|---|---|
| `ts` | ISO 8601 local time with offset, seconds | `2026-12-09T02:01:35-03:00` |
| `profile` | profile name; `default` for the root home | `testador` |
| `plugin` | `aegis`, `regula`, `concilium`, `vestigium` | `regula` |
| `ev` | `block`, `would_block`, `slow`, `error`, `denied` | `block` |
| `mode` | the plugin mode at that moment: `on`, `shadow`, `off` | `on` |
| `tool` | tool name | `terminal` |
| `reason` | fixed code from the plugin's table (below) | `gate_infra` |
| `detail` | optional; only what passes the `detail` pattern | `ProjectError: exit code 255` |
| `s` | session id | `local-4af2…` |
| `call` | tool call id: the key into `state.db` `messages.tool_call_id` | `toolu_01…` |
| `card` | `HERMES_KANBAN_TASK` of the process, or empty | `t_10b55f9b` |

   Long values (`s`, `call`) are cut at 128 characters. An identifier-like value (`plugin`, `tool`, `reason`) that fails `^[A-Za-z0-9_.:-]{1,80}$` is written as `invalid`.
4. **Retention:** 30 days. Long enough for the one-week review and a month of trend; aegis keeps its own 7-day telemetry for everything that is not a refusal.
5. **Reading by period:** `python3 -m fundamentum.audit` from any plugin folder. Default: the last 7 days, counts grouped by day, plugin, ev and reason. `--since YYYY-MM-DD`, `--until YYYY-MM-DD` (inclusive), `--plugin NAME`, `--lines` (the raw lines instead of counts). In the pod:

```bash
python3 ~/.hermes/hermes.py runtime exec -- sh -c 'cd /opt/hermes/plugins/regula && python3 -m fundamentum.audit --since 2026-12-08 --until 2026-12-09'
```

   To read a refusal's full text, take its `call` and look it up in that profile's `state.db` (`select content from messages where tool_call_id = ?`).
6. **regula `shadow.jsonl` goes away:** its lines become `ev: would_block, mode: shadow` in the shared file. The pointer in hermes-pessoal `.nyra/homologacao.md:15` (`/opt/data/regula/shadow.jsonl`) changes in the same delivery.
7. **aegis block lines move:** the 3 `audit.write("gates", {"ev": "block"/"would_block"...})` calls become shared refusals; `stalled` and `wait` stay in `gates-*.jsonl` (they are not refusals). `gates/audit.py` stays for the rest of aegis' telemetry.
8. **Slow hook:** a wrapper that times its own `pre_tool_call` writes `ev: slow, reason: over_hook_limit` when it took at least `HOOK_LIMIT = 30.0` s (Hermes default, `hermes_cli/plugins_dispatch.py:183`). Hermes has already returned its own block by then; the line says whose callback it was.

Left out, on purpose: refusals that come from Hermes itself without a plugin of ours (`hosted_tool_refused`, `tool_scope_block`, `guardrail_block`, `edit_approval_denied`); a callback that never returns (no `slow` line; Hermes still logs `Hook 'pre_tool_call' callback … timed out` in `agent.log`); a `/audit` slash command. Task 6 shows whether any of these matter.

---

### Task 1: Recorder `fundamentum/audit.py`

**Files:**
- Create: `fundamentum/audit.py`
- Modify: `fundamentum/__init__.py:1` (docstring names the audit log)
- Copies: `plugins/*/fundamentum/audit.py` via `python3 -m hermes_kubernetes.checks.plugins --sync`
- Test (testador card): `tests/fundamentum/test_audit.py` (unittest, run by `make test`; `tests/aegis/test_shell_vars.py` is the precedent for testing the root `fundamentum`)

**Interfaces:**
- Produces:
  - `KEEP_DAYS: int = 30`, `HOOK_LIMIT: float = 30.0`, `EVENTS = ("block", "would_block", "slow", "error", "denied")`
  - `folder() -> pathlib.Path`: `<root>/audit`; root from `hermes_constants.get_hermes_home()` (outside Hermes `~/.hermes`), with the `profiles/<name>` → root rule.
  - `refusal(plugin: str, ev: str, tool: str, reason: str, *, mode: str = "on", session: str = "", call: str = "", detail: str = "", now: float | None = None) -> None`: validates as in Decision 3, an `ev` outside `EVENTS` is written as `invalid`, appends one line, prunes files of the `refusals-` prefix older than `KEEP_DAYS`; never raises.
  - `read(since: datetime.date, until: datetime.date) -> Iterator[dict]`: well-formed lines of the files whose name date is in `[since, until]`, oldest first; a malformed line or unreadable file is skipped.
  - `main(argv: list[str] | None = None) -> int` and `if __name__ == "__main__": raise SystemExit(main())`.
  - `card` comes from `os.environ.get("HERMES_KANBAN_TASK", "")` with the `# process env` marker (`hermes_kubernetes/checks/plugins.py:27`).

- [ ] **Step 1: testador card** (`kanban_create`, assignee `testador`, parents = this task's card). Cases:
  - a line has exactly the keys of Decision 3 and `ts` parses with `datetime.fromisoformat`;
  - `HERMES_HOME=<tmp>/profiles/x` writes under `<tmp>/audit/` with `profile == "x"`; `HERMES_HOME=<tmp>` gives `profile == "default"`;
  - `detail="regula: Blocked by project rule X: rm -rf $TOKEN"` (fails the pattern) is dropped; `detail="ProjectError: exit code 255"` is kept;
  - `tool="a b"` becomes `invalid`; `ev="nope"` becomes `invalid`;
  - a file with mtime 31 days ago is removed on the next write; one with 29 days stays;
  - unwritable folder (`chmod 0500`): `refusal` returns `None`, no exception;
  - 8 processes × 200 calls each: 1600 lines, every one `json.loads` cleanly;
  - `read` with a range of 2 days returns only those files; a garbage line in the middle is skipped;
  - `main(["--since", D, "--until", D])` prints counts per `day plugin ev reason`; `--lines` prints raw JSON lines; `--plugin regula` filters; exit code 0; no files at all prints nothing and exits 0.
- [ ] **Step 2:** run the card's tests, expect FAIL (`ModuleNotFoundError: fundamentum.audit`).
- [ ] **Step 3:** implement `fundamentum/audit.py` to the interface above.
- [ ] **Step 4:** `python3 -m hermes_kubernetes.checks.plugins --sync`, then `make validate` (copies, sequela) and `make test`; expect PASS.
- [ ] **Step 5:** commit `feat(fundamentum): add shared refusal audit log`.

### Task 2: regula records every refusal

**Files:**
- Modify: `plugins/regula/__init__.py:762-809` (`mode`, `_shadow_record`, `_switched`), `plugins/regula/__init__.py:387-433` (`post_tool_call`), `plugins/regula/__init__.py:635-693` (`pre_tool_call`, for the approval ids)
- Modify (hermes-pessoal, same delivery, separate branch): `.nyra/homologacao.md:15`, `/opt/data/regula/shadow.jsonl` → the `python3 -m fundamentum.audit --plugin regula` command
- Test (testador card): `plugins/regula/tests/test_mode_switch.py` (replace the `shadow.jsonl` cases at lines 36 and 178), new `plugins/regula/tests/test_audit.py`

**Interfaces:**
- Consumes: `from .fundamentum import audit` (`audit.refusal`, `audit.HOOK_LIMIT`).
- Produces: `_reason(message: str) -> tuple[str, str]` returning `(reason, detail)`, first match wins:

| message starts with / contains | reason | detail |
|---|---|---|
| `regula: the hook trust store is user-only` | `trust_store` | |
| `regula: only the reviewer and the acceptance tester sign` | `sign` | |
| `regula: the terminal is not open yet` | `terminal_not_open` | |
| `regula: could not evaluate the gate` (`gate.INFRA`) | `gate_infra` | `<ExceptionName>: exit code <n>` when `\((\w+): exit code (\d+)` matches, else `<ExceptionName>` when `\((\w+):` matches |
| `regula: PR blocked` | `pr` | |
| `regula: ` + (`commit`, `push`, `add`, `all`) + ` blocked` | `ledger` | the verb |
| `Blocked by project rule` | `rule` | |
| `regula: glob expansion failed` | `rule_glob` | |
| `regula: could not evaluate permissions`, `regula: project permissions could not be loaded` | `permissions_load` | |
| `regula: project hooks failed` | `hooks_failed` | |
| `regula: hook ` | `hook` | |
| `pre_tool_call plugin callback timed out` | `core_timeout` | |
| anything else | `other` | |

- Behavior in `_switched`, `name == "pre_tool_call"` only:
  - time the call; at `>= audit.HOOK_LIMIT` s write `ev=slow, reason=over_hook_limit`;
  - a returned `{"action": "block"}` writes `ev=block` with `mode()`; this includes the trust-store block, which `_switched` returns before checking the mode (line 786-789), and in `off` mode;
  - in shadow, the lifted load failure (line 799-803) writes `ev=would_block` instead of `_shadow_record`; `_shadow_record` is deleted;
  - a returned `{"action": "approve"}` stores `tool_call_id` in a bounded dict (256 entries, oldest dropped, under `_LOCK`); `post_tool_call` with `status == "blocked"` for a stored id writes `ev=denied, reason=approval`, and any status removes the id.

- [ ] **Step 1: testador card.** Cases: each row of the table, built from the real producer where one exists (`gate.sign_message()`, `gate.INFRA + " (ProjectError: exit code 255: x)"`, `permissions.Rules.decide` with a deny rule); `ProjectError: exit code 255: <stderr with a token>` gives `detail == "ProjectError: exit code 255"` and the token is in no line; one block in `on` → one line `ev=block`; same load failure with `SHADOW` → `ev=would_block, mode=shadow` and the hook returns `None`; `OFF` + trust-store args → `ev=block, mode=off`; a rule block in `shadow` stays enforced and writes `ev=block, mode=shadow`; approve then `post_tool_call(status="blocked", tool_call_id=same)` → `ev=denied`; approve then `status="ok"` → nothing; slow (`time.monotonic` patched past 30 s) → `ev=slow`; no `shadow.jsonl` is created.
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement as above; delete `_shadow_record`.
- [ ] **Step 4:** `make test` (regula suite against the pinned Hermes); expect PASS.
- [ ] **Step 5:** hermes-pessoal: patch `.nyra/homologacao.md:15` on its own branch.
- [ ] **Step 6:** commit `feat(regula): record every refusal in the shared audit log`.

### Task 3: aegis records its refusals in the shared log

**Files:**
- Modify: `plugins/aegis/__init__.py:60-121` (`_gate_call` line 70, `pre_tool_call` lines 101 and 108), `plugins/aegis/__init__.py:468-487` (`register`: wrap `pre_tool_call` for timing)
- Test (testador card): `plugins/aegis/tests/test_plugin.py:116,590` (they read `audit.read("gates")` for block events today)

**Interfaces:**
- Consumes: `from .fundamentum import audit as refusals` (the name `audit` is taken by `gates.audit`).
- Behavior:
  - line 70: `refusals.refusal("aegis", "block" if mode == "on" else "would_block", tool_name, verdict.reason, mode=mode, session=session_id, call=tool_call_id)`; `verdict.reason` is already a code (`plugins/aegis/gates/gate.py:82`: `uncovered`, `unresolved`, `bad_input`, `error`);
  - lines 101 and 108: `ev=block, reason=search_loop` / `reason=polling`, mode `on`;
  - the 3 `audit.write("gates", …block…)` calls are removed (`stalled`, `wait` stay);
  - `register` hands Hermes a wrapper that times `pre_tool_call` and writes `ev=slow, reason=over_hook_limit` at `>= HOOK_LIMIT`.

- [ ] **Step 1: testador card.** Cases: edit without exploring in `on` → one shared line `plugin=aegis, ev=block, reason=uncovered` and no `block` event in `gates-*.jsonl`; same in `shadow` → `ev=would_block, mode=shadow`, hook returns `None`; search loop and polling → their reasons; `wait` still lands in `gates-*.jsonl`; slow wrapper → `ev=slow`.
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** `make test`; expect PASS.
- [ ] **Step 5:** commit `feat(aegis): write gate refusals to the shared audit log`.

### Task 4: concilium and vestigium record their tool errors

**Files:**
- Modify: `plugins/concilium/__init__.py:196-199` (register a `post_tool_call` hook), `plugins/vestigium/__init__.py:165-180` (same)
- Test (testador card): `plugins/concilium/tests/test_units.py`, `plugins/vestigium/tests/test_vestigium.py`

**Interfaces:**
- Consumes: `from .fundamentum import audit`.
- Behavior: `post_tool_call(tool_name, status, session_id, tool_call_id, **_)`; when `tool_name` is one of the plugin's own tools (concilium: the 8 `agent_*` names it registers at `__init__.py:104-112`; vestigium: `checkpoint_list`, `checkpoint_diff`, `checkpoint_restore`) and `status == "error"` (Hermes derives it from a `{"error": …}` result, `tools/calls.py:57-62`), write `ev=error, reason=tool_error, mode=on`. `status == "blocked"` is skipped: the plugin that blocked already wrote its line. The message stays in `state.db`; concilium errors can carry git output (`agent_mesh/worktree.py:67`), so it never enters the line.

- [ ] **Step 1: testador card.** Cases: `agent_wait` with an unknown id through the real handler and Hermes' `_emit_post_tool_call_hook` → one line `plugin=concilium, ev=error, tool=agent_wait`; a successful `agent_list` → nothing; a `terminal` error → nothing from concilium; `checkpoint_restore` refusal → one `vestigium` line; the `post_tool_call` of concilium returns `None` and leaves other hooks' results alone.
- [ ] **Step 2:** run, expect FAIL.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** `make test`; expect PASS.
- [ ] **Step 5:** commit `feat(concilium,vestigium): record tool errors in the audit log`.

### Task 5: review, acceptance, release

The change sits on `pre_tool_call` and `post_tool_call`, which run on every tool call, so the `homologador` is required (`.nyra/homologacao.md`).

- [ ] **Step 1:** `kanban_request_review(reviewer="revisor")` on each code card. FOCUS: no message or command text reaches a line (`detail` pattern, regula `_reason`), concurrent appends, hook return values unchanged.
- [ ] **Step 2:** `homologador` card, parents = the code cards. TARGET: `main..<branch>`. ENVIRONMENT: sandbox instance with the 4 plugins on. MUST: one block of each plugin gives exactly one line in `/opt/data/audit/refusals-<today>.jsonl`; `python3 -m fundamentum.audit --since <today>` counts them. MUST NOT CHANGE: what each hook returns to Hermes (same block/approve messages), tool results, hook time per call within 5 % of base.
- [ ] **Step 3:** PR, merge and release are the user's (a manual-action card with `assignee="jerb"`, Proof: `git merge-base --is-ancestor <sha> origin/main`).
- [ ] **Step 4:** in the pod, after the monorepo plugins are live (t_92c2d199): first real line.

```bash
python3 ~/.hermes/hermes.py runtime exec -- sh -c 'ls -la /opt/data/audit && cd /opt/hermes/plugins/regula && python3 -m fundamentum.audit --lines | tail -3'
```

### Task 6: one week later, the review that decides the report tool

Card `scheduled` for 7 days after Task 5 Step 4. Output: a comment on t_10b55f9b (or its successor) and a decision card for the user.

- [ ] **Step 1:** counts of the week: `python3 -m fundamentum.audit --since <d0> --until <d7>`; list `gate_infra` by `detail` (how often `ProjectError: exit code 255` happens, and how often the retry passed: the next tool call of the same session `s`, same `tool`, with no refusal line, looked up in `state.db`).
- [ ] **Step 2:** problems with no reporting path: tool results of the week in each profile's `state.db` with `{"error"` (1271 in the root profile over the last 7 days, measured 2026-12-09) whose `tool_call_id` is not in the audit log, grouped by `tool_name`; plus `agent.log` lines `Hook 'pre_tool_call' callback … timed out` with no `slow` line; plus sessions with a kanban `card` that ended without `kanban_block`, `kanban_comment` or a refusal line after an error.
- [ ] **Step 3:** decision card to the user with the result: whether a report tool ("caixinha") is needed. Reference of what it would be: skill `claude-api`, `shared/harness-audit.md`, section "Worth adding - a way for the agent to report a broken task or environment" (one tool, only in unattended runs, the description asks what broke and never a secret or file content, fixed answer, duplicates grouped).

---

## Self-review

- Spec coverage: shared recorder location (Decision 1, Task 1); every plugin (Tasks 2-4; aedilis and sequela have no refusal path); every mode (`mode` key; `off`, `shadow`, `on` cases in Task 2); no secret (Decision 3, `detail` pattern, Task 2 token case); retention (Decision 4); reading by period (Decision 5); one-week review and report-tool decision (Task 6).
- Names used across tasks: `audit.refusal`, `audit.read`, `audit.HOOK_LIMIT`, `audit.folder`, `EVENTS`; reasons `over_hook_limit`, `tool_error`, `approval` and the regula table.
