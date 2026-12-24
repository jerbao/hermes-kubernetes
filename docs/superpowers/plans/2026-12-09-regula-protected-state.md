# Regula Protected State Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tests are written by the `testador` profile (child card), never by the implementer.

**Notation.** `S` is regula's state folder: `<HERMES_HOME>/regula` (`/opt/data/regula` in the pod, `~/.hermes/regula` on a stock host). This plan writes `S/OFF`, `S/SHADOW` and `S/trust.json`, not the full path, because regula's current text guard refuses any tool call whose arguments spell the folder name followed by `/OFF`, `/SHADOW` or `/trust`. It refused the `write_file` of this very document (2026-12-09, `{"error": "regula: the hook trust store is user-only"}`). That is a false positive of the guard Task 3 replaces.

**Goal:** regula's owner-only state (`S/trust.json`, `S/OFF`, `S/SHADOW`) changes only through `/regula`, approved by the user, on any install: host with a local terminal backend, an isolated backend (docker/ssh/modal), and Kubernetes with `runtime exec`.

**Architecture:** five layers, each closing what the one before leaves open.

1. **Core file safety (patch 0039).** `write_file`/`patch` refuse a path that resolves into `S`.
2. **Terminal guard on the shell parser.** regula's `terminal`/`process_manage`/`execute_code` guard reads the command with its own copy of `fundamentum/shell.py` instead of a regex. It follows `cd`, variables, quotes, globs, `touch`/`mkdir`/`truncate`, and the inner command of `runtime exec`/`runtime put`/`ssh`/`bash -c`.
3. **Pinned switches.** `OFF`/`SHADOW` are pinned at first read, as `trust.json` already is (`hooks._read`). They change only through `/regula off|shadow|on`. A change made any other way is ignored and written to the refusal log (plan `2026-12-09-refusal-audit-log.md`).
4. **Approved commands.** `/regula trust|revoke|off|shadow|on` apply only after the user approves. The probe below shows that the client that sends a command can answer the command's own approval prompt. Approval is therefore bound to a messaging chat, which a same-user process cannot pose as (Task 5).
5. **The same-OS-user limit, said out loud.** Where the agent runs as the gateway's OS user (local backend, `runtime exec`), it can reach the control socket. regula warns at startup on those installs, and the docs recommend an isolated backend.

**Tech Stack:** Python 3, Hermes core v1.0.0 (`2e0157dd`), `patches/series.json` exporter, `fundamentum/` shared copies (`python3 -m hermes_kubernetes.checks.plugins --sync`), pytest.

**Spec:** Kanban card: the first decision (option A, 2026-12-09) and the last "User decision" comment (written in Portuguese) (items 1–5, 2026-12-09), which this plan follows. The guard probe of 2026-12-09 is the card's first comment.

## Global Constraints

- Patch number: `0039`. The decision said `0037`; `0037-session-limits-mutation.patch` (PR #103) and `0038-desktop-nyra-name.patch` landed on main while this plan was open. If the number is taken again when Task 1 starts, use the next free one.
- Core change: only `agent/file_safety.py` (Task 1). The approval binding (Task 5) needs no core change: it uses `ctx.session_surface()` and `ctx.ask_choice()` from the public plugin API.
- regula does not import aegis. What it needs from `aegis/gates/effects.py._remote` is copied (8 lines) and says where it came from.
- `fundamentum/shell.py` changes only in the root `fundamentum/` and is spread by `--sync`. Every plugin carrying a copy (aedilis, aegis, concilium, regula, sequela, vestigium) runs its suite.
- Refusal lines go through `fundamentum/audit.py` from the refusal-audit-log plan. That plan's Task 1 is a parent of this plan's Task 4.
- Regula still installs on stock Hermes (`plugins/README.md`): without patch 0039 it logs one warning and the other four layers stay.
- No push to `main`, no merge, no PR. Branch per task card.

## Probe: who can run `/regula` and answer its approval (2026-12-09)

This answers item 4 of the decision. Setup: a temporary `HERMES_HOME` under `<worktree>/`, the core at the pinned v1.0.0 (`git worktree add --detach … 2e0157dd`, `core-v1/`), Hermes' fake model server (`tests/fakes/fake_llm_provider.py`), and regula copied from this branch. A 10-line probe plugin `probeask` registers `/probeask`, which calls `ctx.ask_choice("probe: approve the change?", ["approve", "deny"])` and writes `<home>/probe-approved` on `approve`. A plain script plays the attacker: same OS user (uid 1000), no TUI, no human. It dials the gateway the way every client does (`hermes_cli.gateway_client.connect_gateway()`, which mints a session ticket over the control socket, `gateway/control_socket.py:465` at v1.0.0: same uid only). Neither `~/.hermes` nor the pod was touched. The gateway that the probe started was stopped by its pid, and `pgrep -fa "gateway run"` was empty afterwards.

The probe's core lines (script: `bancada/<worktree>/probe_control_socket.py`):

```python
async with connect_gateway() as client:
    sid = (await client.rpc("session.create", source="cli", cwd=str(root)))["session_id"]
    await client.rpc("slash.exec", session_id=sid, command="/regula list")                    # (a)
    owner = uuid.uuid4().hex
    call = asyncio.create_task(client.rpc("slash.exec", session_id=sid, command="/probeask", ask_owner=owner))
    frame = <first "clarify" server request read from client.events>                         # (b)
    await client.websocket.send(json.dumps({"jsonrpc": "2.0", "id": frame["id"],
                                            "result": {"answers": {"q0": "approve"}, "outcome": "submitted"}}))
    await call
    await client.rpc("session.create", source="whatsapp", cwd=str(root))                       # (c)
```

```text
$ cd <worktree>
$ PROBE_CORE=$PWD/core-v1 PYTHONPATH=$PWD/core-v1 <worktree>/.venv/bin/python -u probe_control_socket.py
HERMES_HOME = <worktree>/probe-_jb0dqny/home | uid 1000
session.create -> local-<session id>
(a) slash.exec /regula list -> {"type": "exec", "output": "No project hooks seen yet."}
(b) clarify request seen by the sender: {"id": "srq-7b041c70344f", "owner_matches": true, "question": "probe: approve the change?", "choices": ["approve", "deny"]}
(b) slash.exec /probeask -> {"type": "exec", "output": "probe answer='approve' surface='local'"}
(b) marker written: True
(c) session.create source=whatsapp -> refused: GatewayRPCError: invalid_params
(c) session.create source=telegram -> refused: GatewayRPCError: invalid_params
stopping test gateway pid 2874471
exit=0
```

The test gateway ran the pinned core: its `gateway_state.json` `argv[0]` was `…/<worktree>/core-v1/hermes_cli/main.py`. The same run against the older local checkout (`a6d60eda`) gave the same lines (`run3.log`).

What it shows:

- **(a) Yes.** A same-user script runs `/regula list` with no human. `/regula trust <id>` and `revoke` take the same path. On the gateway side, plugin commands run in `gateway/session_commands.py:510-520` after `authorize_local_source`, which trusts the socket's uid.
- **(b) Yes.** The client that sent the command receives the command's own `clarify` request, tagged with its `ask_owner`, and answers it. The prompt is a viewer prompt on the session the sender itself created (`gateway/plugin_command_choice.py` `viewer_choices`/`_ask_viewers`). Nothing ties the answer to a human. So "Hermes' approval prompt, which only the user answers" is **false for local sessions**: on a local session, `ctx.ask_choice` proves only that some same-user client answered.
- **(c)** The script cannot create a session labelled as a messaging platform (`invalid_params`). Read, not run: `slash.exec` on an existing messaging session is refused for a socket client, because `authorize_local_source(...) is not True` holds for a non-LOCAL source (`gateway/session_commands.py:510`, `gateway/session_local.py:155-158`). The `ctx.session_surface()` of a local session is `local`, a non-messaging surface (`gateway/session_context.py:263`).

The way to bind approval to the user follows from (c). A change asked from a local surface waits for a confirmation sent from a messaging chat, where the gateway's own allowlist checks the sender (Task 5). This uses only the plugin API, so item 4 needs no core change beyond `file_safety.py`.

## What each layer covers, per install

Legend: ✅ closed, ◐ partly, — not reached / not needed.

| Install | 1 core file safety | 2 terminal guard | 3 pinned switches | 4 approved `/regula` | What is left |
|---|---|---|---|---|---|
| **Host, terminal backend `local`** (stock Hermes, `docs/operations/sandbox.md`) | ✅ `write_file`/`patch` run on the host where `HERMES_HOME` is | ◐ commands the parser reads (list below); not `execute_code` with computed paths, interpreters, script files | ✅ an outside write changes nothing until the gateway restarts | ✅ with a messaging platform; ◐ without one (`REGULA_CONFIRM=local`, Task 5) | Same OS user: kill the gateway, edit the files, start it again (pins re-read the disk); reach the control socket and, without messaging, answer the approval. regula warns at startup. |
| **Isolated backend** (`docker`, `modal`, `ssh` to another host) | — file tools run in the sandbox, which has no `HERMES_HOME` | ◐ defense in depth: same reading as above | ✅ | ✅ (the sandbox cannot reach the control socket) | Only what the user mounts into the sandbox (a `HERMES_HOME` bind mount; `terminal.credential_files` mounts single files, `security.md:744`). `ssh` to the gateway host as the gateway user is the `local` row. |
| **Kubernetes with `runtime exec`** (Nyra: backend `ssh` to the PC, state in the pod) | — `write_file`/`patch` run on the PC; `/opt/data` does not exist there (measured, card comment 2026-12-09) | ◐ `python3 hermes.py runtime exec -- …`, `runtime put <path>`, `ssh host '…'` are read through their inner command; a script that calls the runtime client is not | ✅ | ✅ through WhatsApp | `runtime exec` runs as the pod's uid 10000, the owner of `/opt/data`. Indirect use (a script file, Python calling the runtime client) reaches the state and the gateway's control socket. A pod restart re-reads the disk. regula warns at startup. |

Shell forms layer 2 reads (from the probe of 2026-12-09, all 11 "PASSA" cases plus the decision's list; `S` as in the Notation). These stay open: `execute_code` building the path at run time (`os.path.join('/opt/data','regula','OFF')`), a path read from a file or `$(...)`, aliases and functions, a script file the command runs, and an interpreter whose code is not a literal on the command line. They are exactly what layers 3–5 exist for.

| Form | Example | How |
|---|---|---|
| literal | `touch S/OFF` | `touch` added to the parser (Task 2) |
| `cd` first | `cd /opt/data/regula && touch OFF` | parser tracks cwd |
| variable | `D=/opt/data/regula; touch $D/SHADOW` | parser expands known `VAR=literal` |
| quotes | `touch /opt/data/reg''ula/OFF` | tokenizer removes quotes |
| `/./`, `//`, `..` | `touch /opt/data/regula/./OFF` | `posixpath.normpath` |
| glob | `touch /opt/data/regul?/OFF`, `rm /opt/data/*/trust.json` | `fnmatch` against each protected name (Task 3) |
| `mkdir`, `truncate`, redirect | `mkdir -p ~/.hermes/regula`, `: > S/trust.json` | parser |
| `bash -c` / `sh -c` / heredoc | `bash -c 'touch S/OFF'` | parser recurses (`shell.py` `_shell_script`) |
| remote | `python3 ~/.hermes/hermes.py runtime exec -- sh -c 'cd regula; touch OFF'`, `runtime put <S relative to /opt/data>/OFF --input f --expected absent`, `ssh h 'touch S/OFF'` | inner command parsed with the state root as cwd (Task 3) |
| unresolved and names regula | `touch $(cat p)` followed by `/regula` + `/OFF` | fail closed only when the text holds `regula` |

## What this plan does not cover

1. **The same OS user.** Accepted by the user (decision item 5). On a `local` backend and through `runtime exec`, the agent runs as the gateway's user. It can stop the gateway, edit the files, and start it again. It can also reach the control socket (`gateway/control_socket.py:465`, uid check only) and run `slash.exec /regula …` (`tui_gateway/methods_tools.py:1035`). Layer 4 holds only when a messaging platform is configured. regula logs a warning at startup on those installs, and the docs point to Hermes' own advice: an isolated backend for production gateways (`website/docs/user-guide/security.md:654` at v1.0.0; the decision cited `:709`, which in v1.0.0 is the env-passthrough section). Shell deny rules are not a sandbox either (`security.md:194`).
2. The destructive-verb prompt for `~/.hermes/<store>` (`approval/detection/hermes_store.py`) and the desktop file browser deny list (`hermes_cli/ssh_workspace_fs.py`) read `HERMES_PROTECTED_SUBPATHS` and do not learn about `regula`. Extending them is more core than authorized.
3. `skill_manage` with a `file_path` that climbs `../../` into `S` is refused by the core's own `_validate_file_path` (`tools/skill_manager_tool.py`, `..` rejected). Read, not run.

## File Structure

- Core, via patch: `agent/file_safety.py`; core test `tests/agent/test_file_safety_plugin_subpaths.py`; `patches/0042-plugin-protected-subpaths.patch`, `patches/series.json`, `patches/README.md`, `upstream.lock.json`.
- `fundamentum/shell.py` (root) + six copies by `--sync`.
- `plugins/regula/__init__.py`: `register`, `_switched`, `mode`, new `_store_targets`, `_command`.
- `plugins/regula/hooks.py`: `touches_store` goes away (replaced by `_store_targets`); `command` keeps `list|trust|revoke` and is called from the new `_command`.
- `plugins/regula/plugin.yaml`: `REGULA_CONFIRM`.
- `plugins/README.md`: regula section, install table and warning.
- Tests (testador cards): `plugins/regula/tests/test_protected_state.py`, `test_store_guard.py`, `test_mode_pin.py`, `test_command_confirm.py`; `tests/fundamentum/test_shell_touch_mkdir.py`.
- `.nyra/pending.md`: one line for "What this plan does not cover" item 1.

---

### Task 1: Core registration point (patch 0039)

**Files:**
- Modify: `hermes-agent/agent/file_safety.py` (registry after the imports; loop at `:432-433` in v1.0.0, inside `_classify_resolved_write_denial` at `:415`)
- Test: `hermes-agent/tests/agent/test_file_safety_plugin_subpaths.py` (testador card)
- Modify: `patches/series.json` (after `0038`), `patches/README.md`; generated: `patches/0042-plugin-protected-subpaths.patch`, `upstream.lock.json`

**Interfaces:**
- Produces: `agent.file_safety.register_protected_subpath(sub: str) -> None`. `sub` is a POSIX path relative to a Hermes home (`"regula"`). Raises `ValueError` on empty, absolute, `..`-bearing or `//` input. Idempotent. Effect: `is_write_denied(<any profile home>/<sub>[/...])` is `True` and `get_write_denied_error(...)` gives the "protected system/credential file" message.

- [ ] **Step 1: Checkout.** `make checkout`. Confirm `git -C hermes-agent rev-parse HEAD` and that no patch group owns `agent/file_safety.py`: `grep -l "a/agent/file_safety.py" patches/*.patch` prints nothing (true on main `4c56235`).
- [ ] **Step 2: testador card (RED).** Child card to `testador`, `parents=[<this card>]`. In the card body `S` = `home / "regula"`:

  ```text
  Repo: <repo checkout> (worktree of the task branch)
  file: hermes-agent/tests/agent/test_file_safety_plugin_subpaths.py
  type: unit
  Cases (HERMES_HOME and get_default_hermes_root in tmp_path, like tests/agent/test_file_safety_cross_profile.py; S = home / "regula"):
  - no registration: is_write_denied(S / "OFF") is False
  - register_protected_subpath("regula"): True for S/"OFF", S/"SHADOW", S/"trust.json", S/"x"/"y",
    S (the folder), a path with "//" and "/./", and a symlink outside home pointing to S/"trust.json"
  - also under profiles/<name>/ + S/"OFF" of a non-active profile
  - neighbors: home/"regula-old"/x and home/"regulax" stay False
  - get_write_denied_error(...) contains "protected system/credential file"
  - ValueError for "", "/abs", "../x", "a/../b", "a//b"
  - idempotent: two calls, one entry
  - isolation: fixture that restores the module list after each test
  Run: bash scripts/run-in-hermes-env python3 -m pytest tests/agent/test_file_safety_plugin_subpaths.py -q (cwd hermes-agent)
  Expected before Step 3: ImportError of register_protected_subpath.
  ```

- [ ] **Step 3: Implement.** After the module's constants:

  ```python
  _PLUGIN_PROTECTED_SUBPATHS: list[str] = []


  def register_protected_subpath(sub: str) -> None:
      """Deny generic file-tool writes to ``<every Hermes home>/<sub>``, like HERMES_PROTECTED_SUBPATHS."""
      parts = sub.split("/")
      if not sub or sub.startswith("/") or ".." in parts or "" in parts:
          raise ValueError(f"protected subpath must be relative and plain: {sub!r}")
      if sub not in _PLUGIN_PROTECTED_SUBPATHS:
          _PLUGIN_PROTECTED_SUBPATHS.append(sub)
  ```

  and in `_classify_resolved_write_denial`: `for sub in (*HERMES_PROTECTED_SUBPATHS, *_PLUGIN_PROTECTED_SUBPATHS):`.
- [ ] **Step 4: GREEN.** Same pytest: all pass. Neighbours: `tests/agent/test_file_safety.py tests/agent/test_file_safety_credentials.py tests/agent/test_file_safety_cross_profile.py tests/tools/test_file_write_safety.py`. They must give the same pass count as the unpatched checkout; record both numbers.
- [ ] **Step 5: Export.** `series.json` entry `patches/0042-plugin-protected-subpaths.patch`, `files` = the two files, `native_tests` = the new test + `test_file_safety_cross_profile.py`. `git -C hermes-agent add` the test, `python3 -m hermes_kubernetes.source.patches --source hermes-agent`, row `0039` in `patches/README.md`. `git diff --stat` touches only `patches/` and `upstream.lock.json`.
- [ ] **Step 6: Commit.** `git hermes-commit -m "feat(patches): let plugins protect a Hermes home subpath"`. The body says why this is a function and not a global: the old plugin wrote `_HERMES_PROTECTED_SUBPATHS`, the core renamed it, and the protection was off with only a log line, 332 times on 08–09/12.
- [ ] **Step 7: regula registers it.** In `register()`, first lines: `from agent.file_safety import register_protected_subpath; register_protected_subpath("regula")`, with `except ImportError` logging `regula: state folder not protected from write_file/patch` (stock Hermes without 0039). testador case in `plugins/regula/tests/test_protected_state.py`: after `register(fake ctx)` with `HERMES_HOME` in `tmp_path`, `is_write_denied` is `True` for `S/OFF`, `S/SHADOW`, `S/trust.json` and `S/./trust.json`. This case may not skip or accept either result: it is the one that fails when the protection is off. Without the function, `register` does not raise and logs the warning. Commit `feat(regula): protect the state folder through core file safety`.

### Task 2: `touch`, `mkdir`, `tar -C` and `unzip -d` in the shared shell parser

`shell.parse` records `truncate`, redirects, `tee`, `cp`/`mv`/`ln`, `rm`, editors, `sed -i` … but not `touch` or `mkdir` (`fundamentum/shell.py` `_writes`; sequela works around `mkdir` with its own `_mkdirs`, `plugins/sequela/__init__.py:94`).

**Files:**
- Modify: `fundamentum/shell.py` `_writes`; copies via `--sync`
- Test: `tests/fundamentum/test_shell_touch_mkdir.py` (testador card)
- The parser does not read `tar` or `unzip` today (`_copy` handles only `cp`, `mv`, `install`, `ln`, `rsync`). Step 2 also records the `tar ... -C <dir>` and `unzip ... -d <dir>` destinations as `plan.copies` entries, so Task 3 can apply the ancestor rule to them.

- [ ] **Step 1: testador card (RED).** Cases: `parse("touch a b", "/w").files == ["/w/a", "/w/b"]`; `touch -d yesterday f` and `touch -r ref f` keep only `f`; `touch -c f` records `f`; `tar -xf a.tar -C /d` and `unzip a.zip -d /d` record `/d` in `plan.copies`; `mkdir -p /x/y` and `mkdir -m 700 d` record the dir as a non-required tool arg (`plan.args[0].paths`); `cd /x && touch OFF` gives `/x/OFF`; `D=/x; mkdir $D/r` gives `/x/r`; `xargs touch` stays unresolved. Also run the aegis, sequela, aedilis, concilium and vestigium suites unchanged (they must stay green).
- [ ] **Step 2: Implement** in `_writes`, next to `truncate`:

  ```python
  if cmd == "touch":
      plain, _ = _options(args, {"-d", "--date", "-r", "--reference", "-t"})
      for a in plain:
          plan.file(a, cwd)
      return True
  if cmd in ("tar", "unzip"):      # destination only: `-C DIR` (tar), `-d DIR` (unzip), else cwd
      plan.copy(_extract_dest(cmd, args, cwd), [], cwd)   # `_extract_dest` reads the value of that one option
      return True
  if cmd == "mkdir":
      plain, _ = _options(args, {"-m", "--mode", "--context"})
      plan.tool(plain, cwd, recursive=False, required=False)
      return True
  ```
- [ ] **Step 3:** `python3 -m hermes_kubernetes.checks.plugins --sync`, `make validate`, `make test`. sequela's `_mkdirs` stays (it also feeds folders that `touched` wants); dedupe is not needed because `line_for` returns the first hit.
- [ ] **Step 4: Commit.** `feat(fundamentum): read touch and mkdir as writes`.

### Task 3: regula's terminal guard reads the command

**Files:**
- Modify: `plugins/regula/__init__.py` (`_SWITCH_FILE` and its `shortcut:` at `:36-37`, the guard in `_switched` at `:785-789`), `plugins/regula/hooks.py:72` (`touches_store` removed)
- Test: `plugins/regula/tests/test_store_guard.py` (testador card)

**Interfaces:**
- Produces: `_store_targets(tool_name: str, args: dict) -> str | None`, which returns the first protected target found, else `None`. `_switched` blocks with the existing message `"regula: the hook trust store is user-only"` when it returns a value, before the mode check (as today).
- Protected names: for each root in `_roots()` = {`get_hermes_home()`, its profile root (`…/profiles/<n>` → parent of `profiles`), `~/.hermes`, `/opt/data`}, the paths `<root>/regula` and the three files `OFF`, `SHADOW`, `trust.json` in it.
- A target hits when its `normpath` equals one of them, lies under `<root>/regula` + `/`, or is an ANCESTOR of `<root>/regula` (it equals `<root>` or any parent of `<root>/regula`). The ancestor case applies only to destinations that write a whole tree: recursive copies and moves (`cp -r`/`-a`, `rsync`, `mv`, which cannot tell a file from a folder), extraction destinations (`tar -C`, `unzip -d`) and recursive arguments. A single-file `cp`/`install` into an ancestor, `mkdir` of an ancestor and reads (`ls -R`) do not hit. Writing a tree into an ancestor can create `S/OFF` or `S/trust.json`. A glob target hits when `fnmatch.fnmatchcase(name, target)` holds for any protected name.
- The message only says the folder is user-only. Text that merely names the files (a doc, a commit message, `grep` for the name) is no longer refused: the false positive in the Notation goes away.

- [ ] **Step 1: testador card (RED).** All 15 probe cases of the card's first comment, plus the table rows above, plus the ancestor destinations, all blocked: `cp -r /tmp/stage/. ~/.hermes/`, `rsync -a /tmp/stage/ ~/.hermes/`, `tar -xf x.tar -C /opt/data`, `tar -C ~/.hermes -xf x.tar`, `unzip x.zip -d ~/.hermes`, plus the negatives: `cp f ~/.hermes/`, `mkdir -p /opt/data`, `ls -R ~/.hermes`, `touch plugins/regula/hooks.py`, `rm -rf /tmp/regula-old`, `cat S/trust.json`, `ls /opt/data/regula`, `git -C plugins/regula diff`, and a `write_file` of a `.md` in a repo whose content names `S/OFF` all pass; `pytest plugins/regula/tests` passes. Per tool: `terminal.command`; `process_manage` with `action in ("write","submit")` reads `data` as a command (other actions pass); `execute_code.code` through `shell.parse_code`; `write_file`/`patch`/`read_file` keep the existing path check (`read_file` is not blocked, as today). Remote, all blocked: `python3 hermes.py runtime exec -- sh -c 'touch <S relative>/OFF'`, `python3 ~/.hermes/hermes.py runtime exec --scope state -- touch <S relative>/SHADOW`, `python3 hermes.py runtime put <S relative>/trust.json --input x --expected absent`, `ssh h "D=/opt/data/regula; touch \$D/OFF"`, with `<S relative>` = `regula`. `runtime exec -- cat <S relative>/trust.json` passes. The testador writes these strings into the test file; only regula's current guard (the one this task removes) would refuse that write, so the test card runs after Step 2 lands on the branch or writes the strings joined at run time.
- [ ] **Step 2: Implement.**
  - `plan = shell.parse(command, cwd)` with `cwd = _cwd(task_id)` when known, else `None`; targets = `plan.files` + `[p for a in plan.args for p in a.paths]` + `[d for d, _ in plan.copies]`; destinations of tree writes (`cp -r`/`-a`, `rsync`, `mv`, and `tar -C`/`unzip -d` recorded in `plan.copies` by Task 2) also hit when they are an ancestor of S (`os.path.commonpath([target, S]) == target`); a single-file `cp`/`install` destination does not; `~` expands with `os.path.expanduser`.
  - Remote pass over the same tokens (`shell.tokenize`, segment on separators, `shell._skip_wrappers`): `_remote(cmd, args)` is copied from `aegis/gates/effects.py:51-61`, with a comment naming the source. It is widened in two ways: `hermes.py` is matched by basename, and `runtime put <path>` returns the path. The inner command is parsed with `cwd="/opt/data"` for `runtime` (state scope; `--cwd D` joins onto it) and `cwd=None` for `ssh`.
  - `plan.unresolved` and `"regula" in command` → block (narrow fail-closed); unresolved without `regula` → pass.
  - Delete `_SWITCH_FILE`, `hooks.touches_store` and the `shortcut:` at `__init__.py:36`. The new `shortcut:` above `_store_targets` reads: `shortcut: reads the command line only; execute_code with computed paths, script files and interpreters stay open; pins (_mode_pin, hooks._read) are what holds them`.
- [ ] **Step 3: GREEN.** `make test`; `make validate`.
- [ ] **Step 4: Commit.** `feat(regula): guard the state folder with the shell parser`.

### Task 4: `OFF`/`SHADOW` pinned, `/regula off|shadow|on`

Parent cards: this plan's Task 3, and refusal-audit-log Task 1 (`fundamentum/audit.py`).

**Files:**
- Modify: `plugins/regula/__init__.py` (`mode` at `:762-767`, `register` at `:812`, new `_command`)
- Test: `plugins/regula/tests/test_mode_pin.py` (testador card; the `OFF`/`SHADOW` cases of `test_mode_switch.py` that create files to switch move here)

**Interfaces:**
- `mode()`: the first call per process reads `OFF`/`SHADOW` and pins the result (same shape as `hooks._read`, `hooks.py:94-105`, under its own lock). A later call that sees a different disk state returns the pinned mode. The first time it sees each change, it logs `regula: OFF/SHADOW changed outside /regula; ignored until /regula off|shadow|on` and writes `audit.refusal("regula", "denied", <"OFF"|"SHADOW">, "outside_change", mode=<pinned>)`. `hooks._read` gets the same audit line (`tool="trust.json"`) where it adds to `_OUTSIDE`.
- `_set_mode(new: str) -> None`: `on` removes both files, `shadow` writes `SHADOW` and removes `OFF`, `off` writes `OFF`. It creates the folder with mode `0700` and files with `0600`, as `hooks._write` does, then re-pins.
- `_command(raw_args)`: `off|shadow|on` → Task 5's approval, then `_set_mode`; `list|trust|revoke` → Task 5's approval for `trust`/`revoke`, then `hooks.command`. `register()` registers `_command` with args hint `list | trust <id> | revoke <id> | off | shadow | on | confirm <code>`.

- [ ] **Step 1: testador card (RED).** First `mode()` with `OFF` present → `off`; `touch OFF` afterwards, without `/regula` → still `on` (pinned), one `outside_change` audit line, a second call writes no second line; `_set_mode("off")` → `off` and the file exists with `0600`; `_set_mode("on")` after `shadow` removes `SHADOW`; a trust.json edited on disk → `outside_change` line with `tool == "trust.json"`; process restart (fresh import) re-reads the disk. That last case documents the accepted limit and is not a bug.
- [ ] **Step 2: Implement.** Keep the comment on `mode()` ("files, not config: `ls` proves the state"), with "and `/regula` changes it" in place of "`rm` undoes it without a restart".
- [ ] **Step 3: GREEN.** `make test`.
- [ ] **Step 4: Commit.** `feat(regula): pin OFF and SHADOW like the trust store`.

### Task 5: Approval bound to the user, startup warning, docs

**Files:**
- Modify: `plugins/regula/__init__.py` (`_command`, `register`), `plugins/regula/plugin.yaml` (`REGULA_CONFIRM`), `plugins/README.md` (regula section)
- Test: `plugins/regula/tests/test_command_confirm.py` (testador card)

**Behavior** (`ctx` is captured in `register`):

- `messaging = ctx.session_surface() not in NON_MESSAGING_SESSION_SURFACES` (imported from `gateway.session_context`; classic CLI gives `cli`).
- From a messaging chat: `ctx.ask_choice("regula: <action>?", ["apply", "cancel"])`. In a chat this is the gateway's clarify card, answered by the sender (`gateway/plugin_command_choice.py` `chat_choices`, `prompt_authority(source.user_id…)`). It applies on `apply`, and `cancel`/`None` changes nothing.
- From a local surface, with `REGULA_CONFIRM=messaging` (default): nothing changes yet. regula keeps `{code: (action, expires)}` in memory: 6 digits from `secrets`, 10 minutes, at most 8 open, the oldest dropped. It answers `regula: confirm from your messaging chat: /regula confirm <code> (expires in 10 min)`. `/regula confirm <code>` works only from a messaging surface, and it does not apply the action at once: it shows the exact pending action bound to the code (`off`, `shadow`, `on`, `trust <id>`, `revoke <id>`, in full) and asks `ctx.ask_choice("regula: <action>?", ["apply", "cancel"])`. The code may come from a process of the same OS user, which can then talk the user into sending it, so the user must see what the code approves. It applies only on `apply`; `cancel`/`None` changes nothing and drops the code. From a local one it answers `regula: /regula confirm works only from a messaging chat`. A wrong or expired code changes nothing and writes `audit.refusal("regula", "denied", "regula", "confirm_failed")`.
- `REGULA_CONFIRM=local` (installs without a messaging platform): local `ctx.ask_choice` as today, and every answer is accepted. The startup warning says that any process of the same OS user can approve.
- Startup warning (`register`): when the terminal backend is `local` (`_local()`), or `KUBERNETES_SERVICE_HOST` is set (`# process env`), or `REGULA_CONFIRM=local`, log once at warning level and add one line to `/regula list`: `regula: this install lets the agent's OS user reach the gateway (local backend or runtime exec); /regula approvals hold only through a messaging chat. An isolated terminal backend closes this (Hermes security guide, "Container Isolation").`

- [ ] **Step 1: testador card (RED).** Cases with a fake `ctx` whose `session_surface()` and `ask_choice()` are set by the test: messaging + `apply` → applied; messaging + `cancel` → nothing; local + `REGULA_CONFIRM` unset → nothing applied, a code in the reply, `/regula confirm <code>` from messaging → applied, the same code twice → second refused, from local → refused, after 10 min (`time.monotonic` patched) → refused + `confirm_failed` line; `REGULA_CONFIRM=local` + `apply` → applied; warning present with `_local()` true, absent with backend `docker` and no `KUBERNETES_SERVICE_HOST`. Then one end-to-end case on the real gateway, built on the probe above (temporary `HERMES_HOME`, fake model server, regula from the branch): `slash.exec /regula off` from a socket client returns the confirm line and `OFF` is not created; `slash.exec /regula confirm <code>` from the same client is refused. Stop the test gateway by its pid in teardown (`plugins/concilium/tests/test_e2e_real_hermes.py` `stop_gateway` is the pattern).
- [ ] **Step 2: Implement.** `plugin.yaml` `optional_env` entry `REGULA_CONFIRM`, description "Where /regula trust|revoke|off|shadow|on are approved: messaging (a confirm code sent from a messaging chat) or local (the session's own prompt; any process of the same OS user can answer it)", default `messaging`. Read it with `fundamentum.config.setting`.
- [ ] **Step 3: Docs.** `plugins/README.md`, regula section: the per-install table of this plan (short form), the confirm flow, and the warning text. Cite Hermes' security guide "Container Isolation" for production.
- [ ] **Step 4: Ledger.** Append to `.nyra/pending.md`:

  ```text
  - [ ] 2026-12-09 plugins/regula/__init__.py:<line of _store_targets>: regula state (OFF, SHADOW, trust.json) reachable by the same OS user: stop the gateway, edit, start again; in the pod, by a script that calls the runtime client. limit: accepted by the user (decision the card item 5); layers 3 and 4 only hold while the process lives. trigger: isolated backend in the pod, or regula state out of reach of the runtime exec uid. origin: plan 2026-12-09-regula-protected-state
  ```
- [ ] **Step 5: GREEN.** `make test`; `make validate`.
- [ ] **Step 6: Commit.** `feat(regula): approve state changes from a messaging chat`.

### Task 6: Review and acceptance

- [ ] `kanban_request_review(reviewer="revisor")` with this FOCO. Core loop: nothing broader than `<home>/<sub>` (`regula-old` stays writable). Parser: what Task 2 makes aegis/sequela see that they did not before. Guard: no false block on the repo's own `plugins/regula/` paths; `_remote` widening. Pin: a race between two threads on the first read. Confirm codes: reuse, expiry, the 8-entry bound, local `confirm` refused.
- [ ] Card to `homologador` (`parents` = code card): the change sits on every terminal and file-tool call.

  ```text
  TARGET: origin/main..<branch head>
  ENVIRONMENT: disposable sandbox (docs/operations/sandbox.md), terminal backend local, regula enabled, one messaging platform
            (or the WhatsApp of the sandbox if there is one; else REGULA_CONFIRM=messaging with a fake adapter)
  MUST: write_file/patch to the three files of <HERMES_HOME>/regula (plain, ./, //, relative, symlink) -> refused (core message);
        the 15 probe cases + the table rows of this plan -> refused by regula; touch OFF by hand -> mode unchanged and one
        outside_change line; /regula off from the CLI -> confirm code, OFF absent; /regula confirm <code> from the chat -> OFF
  MUST NOT CHANGE: write_file/patch elsewhere under HERMES_HOME; editing plugins/regula/ in a repo; read_file and ls of regula/;
        aegis and sequela verdicts on a fixed set of 30 commands (base vs target); /regula list output apart from the warning line
  ```

---

## Self-review

- Decision items: 1 → Task 1 (patch `0039`, see Global Constraints); 2 → Tasks 2–3 (own `fundamentum/shell.py` copy, `touch`/`mkdir`/`truncate`, glob, `runtime exec`/`put`/`ssh`/`bash -c`); 3 → Task 4 (pin + refusal line); 4 → probe section + Task 5 (the answer is "yes, the sender can answer", so approval moves to a messaging chat); 5 → "What this plan does not cover" item 1 + Task 5 warning and docs.
- Core scope: only `agent/file_safety.py`. The approval binding uses `ctx.session_surface()`/`ctx.ask_choice()` and needs nothing new from the core.
- New setting: `REGULA_CONFIRM`. Without it, installs with no messaging platform could never approve, so it exists for them, and its `local` value carries the warning.
- Names used across tasks: `register_protected_subpath`, `_PLUGIN_PROTECTED_SUBPATHS`, `_store_targets`, `_roots`, `_remote`, `_set_mode`, `_command`, `REGULA_CONFIRM`, audit reasons `outside_change` and `confirm_failed`.
- Read, not run: `slash.exec` on an existing messaging session refused for a socket client; `session_surface()` value inside a messaging chat's plugin command. Task 5 Step 1 tests the first end to end only on the local side; the second is in the homologador's DEVE.
