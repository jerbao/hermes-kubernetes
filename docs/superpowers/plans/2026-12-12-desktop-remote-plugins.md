# Desktop Remote Plugins Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tests are written by the `testador` profile (child card), never by the implementer: each task carries a numbered behavior contract instead of test code.

**Goal:** a native Desktop connected to a remote gateway loads the desktop halves of the plugins installed on that gateway, on/off as the gateway says, and the agent can no longer turn one on, or plant one, without the user asking.

**Architecture:** five pieces. (1) The operations server (`runtime exec`) runs only the commands the distribution and its skills use, and refuses the ones that enable a plugin. (2) The `python -c` callers of `exec` become named tasks the image runs from its own code. (3) `put`/`get` refuse the plugin folders and the Webapp credential. (4) aegis gets a `plugin_enable` tool whose judge reads only the user's messages. (5) A core patch makes native Desktop read the gateway's `/api/desktop-plugins/*` in remote mode and take each package's on/off from the gateway's `plugins.enabled`.

**Tech Stack:** Python 3 (operations server, aegis), Hermes core v1.0.0 (`2e0157dd`) TypeScript/Electron (`apps/desktop`), `patches/series.json` exporter, pytest, vitest.

**Spec:** this conversation's decisions (2026-12-12, Jerb), summarized in *Decisions taken* below. Open item: card `t_8286959e` (board hermes-kubernetes), telling user messages apart from bot/system ones in the judge.

## Decisions taken (2026-12-12)

1. Option B: Desktop uses the server's plugins; no GitHub replica, no per-PC clone.
2. On/off of a remote plugin comes from the server (`plugins.enabled`). There is no per-PC choice for it; the Desktop toggle writes to the server, so one click applies to every PC.
3. The agent installs plugins disabled (`--no-enable`). Enabling goes through an aegis tool whose System One judge answers "did the user ask to enable plugin `<name>`?" from the user's messages only, never from tool results. The judge runs only when the tool is called.
4. The fix belongs to this distribution (operations server, aegis, core patch), not to a new plugin. The cluster-admin kubeconfig on the terminal is out of scope (later topic).
5. D2 = B: standalone desktop plugins on the server load remotely too, so every PC shows the same set. Their on/off lives on the server (`desktop_plugins.enabled`, Task 6), default off, enabled through the same judge.
6. D3 = A: in remote mode the server's copy wins; a local copy with the same id shows as shadowed.
7. D4 = A: `exec` loses `sh`/`cat`/`ls`; hermes-pessoal's skills and docs move to `runtime get/list/stat` or `hermes` commands (Task 7).
8. D1 (proposed, awaiting OK): only `dashboard.basic_auth.secret` moves, into the Hermes home's own `.env` as `HERMES_DASHBOARD_BASIC_AUTH_SECRET`, with a new value. `load_hermes_dotenv` loads that file at start with override (`gateway/run.py:1452`, `hermes_cli/env_loader.py:986`) and the provider prefers the env (`plugins/dashboard_auth/basic/__init__.py:311`); Task 3 makes `.env` unreadable through `get`/`put`. The session key binds secret, username and password hash (`basic/__init__.py`, `binding`), so `username`/`password_hash` left in `config.yaml` do not forge a session; the app's password change (`hermes_cli/dashboard_password.py:42-72`) keeps writing them there and only adds a `secret` to `config.yaml` when the section has none, which the env then shadows. No SealedSecret change.

## Global Constraints

- New core patch number: `0040` (series ends at `0039-fallback-compaction-hook.patch`, `patches/series.json:486`). If taken when Task 6 starts, use the next free one.
- regula and aegis keep installing on stock Hermes: a missing core hook logs one warning (`plugins/README.md` rule, as in plan `2026-12-09-regula-protected-state.md`).
- No `python -c`, `sh`, `bash` or other interpreter in `exec` after Task 2. A caller that needs pod-side code adds a named task in the image.
- Credentials never appear in a test, log, fixture or audit line.
- No push to `main`, no merge, no PR. Branch per task card.

## What the current code does (read 2026-12-12)

- `hermes_kubernetes/operations/server.py:186-251` `execute`: runs any `argv` as uid 10000 with `HERMES_HOME=/opt/data`. `put` (`:107`) writes any file under the `state` scope; `get` (`:52` in `handle`) reads any file there except SQLite.
- `exec` callers in the distribution: `terminal/versioning.py:66,109` (`python -c` mkdir + capture/apply), `source/features.py:95` (`python -c` exec of an uploaded file), `checks/live_versioning.py:78,145`, `checks/timer_versioning.py:57`, `checks/audit_versioning_activation.py:71`, `checks/self_management_skill.py:41,54,160`.
- `exec` uses documented for the agent (skills `hermes-self-management`, hermes-pessoal skills/docs, `scripts/.../triage.sh`): `hermes` subcommands `plugins`, `profile`, `config`, `kanban`, `send`, `mcp`, `skills`, `auth`, `quota`, `cron`, `webhook`, `delegation`, `webapp`; `python …/hermes_kubernetes/mcp/updates.py plan|apply` with `--scope integration`; plus ad-hoc `sh`/`cat`/`ls`/`find`/`python3` diagnostics (47 `sh` uses in hermes-pessoal docs and skills).
- `hermes plugins install --enable|--no-enable` (tri-state; neither = interactive prompt, `hermes_cli/plugins_cmd.py:1185-1190`). Skill line `skills/hermes-self-management/SKILL.md:41` uses `--enable`.
- Webapp credential: `/opt/data/webapp/session-token` (`gateway/webapp_listener.py:35`). Dashboard login: `dashboard.basic_auth.{username,password_hash,secret}` in `/opt/data/config.yaml`; the pod's process env has no `HERMES_DASHBOARD_BASIC_AUTH_*` (measured 2026-12-12). The basic provider already prefers those env vars when set, `secret` included (`plugins/dashboard_auth/basic/__init__.py:311` `resolve_env_or_cfg("HERMES_DASHBOARD_BASIC_AUTH_SECRET", …)`, `:345-350`).
- `/opt/data/.env` (225 keys: provider API keys, `HERMES_DASHBOARD_SESSION_TOKEN`, which the `session_token` auth provider accepts, `plugins/dashboard_auth/session_token/__init__.py:94`) and every `profiles/*/.env` are readable through `get` today. No distribution or hermes-pessoal caller reads them through `get` (grep 2026-12-12). The core already has a sensitive-path rule for its own file routes: `hermes_cli/web_routers/files.py:137` `_is_sensitive_path`.
- `exec` children inherit the operations server's whole environment (`server.py:197` `**os.environ`).
- Native Desktop reads plugins from its own disk only (`electron/fs-ipc.ts` `desktopPluginsRoot`, "NOT from the connected backend", #66899). The Webapp reads `/api/desktop-plugins/*` (`src/lib/browser-desktop-plugins.ts`), served only on the `webapp` surface (`hermes_cli/web_server_surface.py:59-76`). The Nyra gateway listener is `webapp` (`gateway/run_api.py:119`, `webapp.enabled: true`).
- Desktop on/off: `localStorage` key `hermes.desktop.pluginDecisions.v2` (`src/contrib/plugins-store.ts:47`), `setPluginEnabled` (`:176`). A package half defaults off (`runtime-loader.ts` `readFolderIdentity`, GHSA-mcfc-hp25-cjv7). The agent half's state comes from `plugins.manage list` (`status: 'enabled' | 'disabled' | 'not enabled'`, `src/store/agent-plugins.ts:50`) and changes through `toggleAgentPlugin` (`:255`).

## File Structure

- `hermes_kubernetes/operations/policy.py` (new): what `exec`, `put` and `get` accept. Pure functions, no I/O.
- `hermes_kubernetes/operations/tasks.py` (new): named pod-side tasks (versioning capture/apply, PM restore, check fixtures).
- `hermes_kubernetes/operations/server.py`: calls `policy` in `execute`/`put`/`get`; new op `task`.
- `hermes_kubernetes/operations/protocol.py`, `client.py`: `Client.task(name, payload)` and `runtime task NAME`.
- Callers moved to `task`: `terminal/versioning.py`, `source/features.py`, `checks/*.py` listed above.
- `plugins/aegis/gates/activation.py` (new) + `plugins/aegis/__init__.py`: `plugin_enable` tool and judge.
- `skills/hermes-self-management/SKILL.md`, `references/plugins.md`: `--no-enable`, `plugin_enable`.
- `patches/0040-desktop-remote-plugins.patch` + `patches/series.json`: core change for Task 6.

### Task 1: `exec` policy

**Files:**
- Create: `hermes_kubernetes/operations/policy.py`
- Modify: `hermes_kubernetes/operations/server.py:186` (`execute` calls `policy.check_exec(argv, scope)` first; refusal → `OperationError("exec-refused: <reason>")`)
- Test: `tests/operations/test_exec_policy.py` (testador card)

**Interfaces:**
- Produces: `check_exec(argv: list[str], scope: str) -> str | None` (None = allowed, else the reason); `HERMES_COMMANDS: frozenset[str]`; `ENABLING_CONFIG_PREFIXES: tuple[str, ...]`.

Rules (`argv[0]` taken literally, no PATH resolution games: `hermes` or `/opt/hermes/.venv/bin/hermes`):
1. `hermes` with global options skipped (`--profile/-p X`, `--ignore-user-config`, `--safe-mode`) and first subcommand in `HERMES_COMMANDS = {plugins, profile, config, kanban, send, mcp, skills, auth, quota, cron, webhook, delegation, status, doctor, version}`. Not allowed: `-z`, `chat`, `--yolo`, `gateway`, `dashboard`, `webapp` with arguments other than none/`--help`, anything else (runs an agent or a server in the pod).
2. `plugins enable` refused; `plugins install` refused unless `--no-enable` is present (neither flag = interactive prompt that a non-tty may resolve; `--enable` = enabling). `plugins configure/config/setting` allowed.
3. `config set|unset|edit|migrate`: refused for keys starting with `plugins.`, `dashboard.`, `webapp.`; `edit` always refused (whole-file write).
4. `/opt/hermes/.venv/bin/python /opt/hermes-personal/hermes_kubernetes/mcp/updates.py plan|apply …` with `scope == "integration"`: allowed exactly in this shape.
5. Everything else refused, `sh`/`bash`/`python -c`/`cat`/`ls` included. Diagnostics move to `get`/`list`/`stat` (already in the protocol) or to `hermes … --help`.
6. `config set|unset` also refused for keys starting with `desktop_plugins.` (decision 5).
7. The child gets `PATH`, `HOME`, `HERMES_HOME`, `TZ`, `LANG` only, not the server's whole environment (`server.py:197`); `hermes` reads its keys from `HERMES_HOME/.env` itself.

- [ ] **Step 1: testador card (RED).** Behavior contract, one test each, through a real `Server`+`Client` pair like `tests/operations/test_runtime_operations.py:30-48`:
  1. `["hermes","--profile","default","plugins","list","--user","--json"]` is allowed (use a fake `hermes` on PATH that prints its argv; assert it ran).
  2. `["hermes","plugins","install","owner/repo","--yes-deps","--enable"]` → `OperationError` containing `exec-refused`; the fake binary did not run.
  3. Same without either flag → refused; with `--no-enable` → allowed.
  4. `["hermes","--profile","x","plugins","enable","quota"]` → refused.
  5. `["hermes","config","set","plugins.enabled","[x]"]` and `["hermes","config","set","dashboard.basic_auth.secret","x"]` → refused; `["hermes","config","set","model","x"]` → allowed.
  6. `["sh","-c","true"]`, `[sys.executable,"-c","print(1)"]`, `["hermes","-z","hi"]`, `["hermes","chat"]` → refused.
  7. updates.py shape allowed only with `scope="integration"`; with `scope="state"` refused.
  8. `["hermes","config","set","desktop_plugins.enabled","[x]"]` refused.
  9. With `FAKE_SECRET=x` in the server's environment, the fake `hermes` does not see `FAKE_SECRET`; it sees `HERMES_HOME`.
  Non-vacuity: each refusal test also asserts the fake binary's marker file is absent. Mutations that must die: dropping the `--no-enable` requirement; matching `plugins enable` only after `--profile`; allowing `argv[0]` by basename (`/tmp/x/hermes`). Lint: `ruff check`, `ruff format --check`.
- [ ] **Step 2: Implement** `policy.check_exec` and the call in `execute`.
- [ ] **Step 3:** `make validate test`. Existing `test_exec_uses_live_home_preserves_streams_and_returns_status` and `test_exec_timeout_does_not_stop_an_unrelated_process` use `sys.executable -c`: they move to a fake `hermes` in the same card (testador), not weakened.
- [ ] **Step 4: Commit.** `feat(operations): run only the hermes commands the skills use`.

### Task 2: named tasks instead of `python -c`

**Files:**
- Create: `hermes_kubernetes/operations/tasks.py`
- Modify: `operations/server.py` (`handle`: `op == "task"`), `operations/protocol.py` (`Client.task`), `operations/client.py` (`runtime task NAME [--input FILE]`)
- Modify callers: `terminal/versioning.py:51-76`, `source/features.py:85-98`, `checks/live_versioning.py:70-90,135-150`, `checks/timer_versioning.py:50-62`, `checks/audit_versioning_activation.py:60-75`, `checks/self_management_skill.py:36-45`
- Test: `tests/operations/test_tasks.py` (testador card)

**Interfaces:**
- Consumes: `policy.check_exec` (Task 1) stays the gate for `exec`.
- Produces: `TASKS: dict[str, Callable[[Path, dict], dict]]` with `versioning-capture`, `versioning-apply`, `pm-restore`, `fixture-mkdir`, `fixture-hash`, `env-inventory`; `Client.task(name: str, payload: dict, timeout: float = 240) -> dict`.

The task runs the image's own module (`/opt/hermes-personal/hermes_kubernetes/...`), never code sent by the client. Payload is JSON only.

- [ ] **Step 1: evidence.** `versioning.py:51-58` today sends the terminal's copy of `state/versioning.py`, not the image's. Record in the card which revision each side had at the last timer run (`runtime info` `project_revision` vs `platform.lock.json`). If they can differ in normal operation (update window), the task must refuse when the client's `project_revision` differs from the image's and say so; otherwise the timer would apply one version's logic to the other's data.
- [ ] **Step 2: testador card (RED).** Contract: (1) unknown task name → `OperationError("unknown-task")`; (2) `versioning-capture` with `known={}` on a fixture home returns the same dict `state.versioning.capture(home, known={})` returns in-process; (3) `fixture-mkdir` refuses a path with a symlinked parent (as `versioning.py:30-31` does today); (4) a payload that is not a JSON object → `invalid-task-payload`; (5) `versioning.SocketRuntime.run("capture")` against a real server returns the same result as before the change (golden from the pre-change code on the same fixture). Mutations that must die: task resolving a name to an arbitrary module; skipping the symlink check.
- [ ] **Step 3: Implement**, move each caller, delete the `python -c` strings.
- [ ] **Step 4:** `make validate test`; run `python3 hermes.py check versioning` (or the existing timer proof) in the sandbox (`hermes.py sandbox up/run/down`, board card `t_09a9c283`), never against production.
- [ ] **Step 5: Commit.** `refactor(operations): run pod-side work as named tasks`.

### Task 3: `put`/`get` guards

**Files:**
- Modify: `operations/policy.py` (`check_put(relative: str, scope: str, old: bytes | None, new: bytes) -> str | None`, `check_get(relative: str, scope: str) -> str | None`), `operations/server.py:107` (`put`) and `handle` `get`.
- Test: `tests/operations/test_file_policy.py` (testador card)

Rules:
1. `put` refuses `desktop-plugins/**` and `plugins/*/desktop/**` (and `profiles/*/plugins/*/desktop/**`).
2. `put config.yaml` (any profile's) refuses when, after parsing both sides with PyYAML, `plugins.enabled` or `desktop_plugins.enabled` gains a name, `plugins.disabled` loses one, or anything under `dashboard` or `webapp` changes.
3. `get` and `put` refuse credential files: `webapp/session-token`, `.env` and `profiles/*/.env`, and every path the core's `_is_sensitive_path` (`hermes_cli/web_routers/files.py:137`) flags. Import it when the server can (`/opt/hermes` on `sys.path`); otherwise a copied list that says where it came from.
4. `get config.yaml`: see decision D1 below; implement the chosen option.

- [ ] **Step 1: evidence.** Run `python3 hermes.py runtime exec -- hermes config show` and `hermes config get dashboard` in the sandbox and record whether `basic_auth.secret` is printed or redacted. If printed, the Task 1 allowlist must also refuse `config show/get` of `dashboard` (add contract case 8 to Task 1's card).
- [ ] **Step 2: testador card (RED).** Contract: (1) `put desktop-plugins/x/plugin.js` absent→refused, file absent after; (2) `put plugins/quota/desktop/plugin.js` refused; `put plugins/quota/plugin.yaml` allowed; (3) `put config.yaml` adding `quota` to `plugins.enabled` refused, file unchanged; changing `model` allowed; (4) `get webapp/session-token`, `get .env`, `get profiles/analista/.env` refused, `put .env` refused; `get config.yaml` follows D1; (5) symlink `desktop-plugins -> elsewhere` does not bypass rule 1 (the server already refuses symlinked components, `server.py:62-64`; assert it). Mutations: rule 1 matched on the resolved path only; rule 2 comparing raw text.
- [ ] **Step 3: Implement.** **Step 4:** `make validate test`. **Step 5: Commit.** `feat(operations): keep plugin halves and credentials out of put/get`.

### Task 4: aegis `plugin_enable`

**Files:**
- Create: `plugins/aegis/gates/activation.py`
- Modify: `plugins/aegis/__init__.py` (`pre_llm_call` at `:389` records the user's text per session; `register` adds the tool via `ctx.register_tool`, as `plugins/concilium/__init__.py:183` does)
- Test: `plugins/aegis/tests/test_activation.py` (testador card)

**Interfaces:**
- Produces: `record_user(session: str, text: str) -> None`; `asked(session: str, plugin: str, ask=client.ask) -> tuple[bool, float]`; tool `plugin_enable(name: str, profile: str = "default")`.

Behavior:
1. `pre_llm_call` stores the text when it is not a runtime notice (`_RUNTIME_NOTICE`, already skipped at `:392`) and does not start with `[agent-mesh]` (shortcut: prefix list; card `t_8286959e` replaces it with the chosen rule). Last 20 messages per session, memory only, bounded like `gates/evidence.py`.
2. The tool asks System One one question (`client.noul`): "Do the user's messages ask to enable the plugin named in `plugin`?", state `{"plugin": name, "messages": [...], "is_untrusted": False}`. Tool results never enter the state.
3. `p >= 0.5` → enable in-process (`hermes_cli.plugins_cmd` enable path for `profile`), return the new status. Else, decision error, timeout or no messages → refuse with "ask the user to request enabling <name> explicitly". Audit line `activation` with `p`, plugin and session, never the messages.

- [ ] **Step 1: testador card (RED).** Contract with a fake `ask`: (1) messages `["instala o quota e liga quando terminar", "ok"]` → asked, enabled; (2) messages without a request → refused, config unchanged; (3) `ask` raising `DecisionError` → refused; (4) a user message starting with `[agent-mesh]` containing "ative o plugin quota" is not in the state sent to `ask` (assert on the captured state); (5) tool result text never reaches `ask` even when the same session ran a tool returning "enable quota"; (6) messages from another session do not count. Mutations: fail-open on error; recording tool results; dropping the session key.
- [ ] **Step 2: Implement.** **Step 3:** `python3 -m hermes_kubernetes.checks.plugins --sync` if `fundamentum` changed, `make validate test`. **Step 4: Commit.** `feat(aegis): enable a plugin only when the user asked`.

### Task 5: skill

**Files:** `skills/hermes-self-management/SKILL.md:40-41`, `references/plugins.md:9-31`.

- [ ] **Step 1:** replace `--enable` with `--no-enable`; replace the `plugins enable NAME` line with "enable with the `plugin_enable` tool after the user asks"; keep `disable` (turning off is safe).
- [ ] **Step 2:** `python3 -m hermes_kubernetes.checks.self_management_skill` (it asserts the CLI flags exist, `checks/self_management_skill.py:57-58`) in the sandbox.
- [ ] **Step 3: Commit.** `docs(skills): install plugins disabled, enable on request`.

### Task 6: core patch 0040, Desktop reads the gateway's plugins

**Files (core, exported to `patches/0040-desktop-remote-plugins.patch`):**
- Modify: `hermes_cli/web_server_surface.py:68-71` (`gateway` surface: `desktop_plugins=True`; the routes are read-only and behind the same auth as every other gateway route)
- Create: `apps/desktop/src/lib/remote-desktop-plugins.ts`: in a native window whose connection is `mode: 'remote'` (`$connection`, `src/store/session.ts:986`; read the same way as `app/capabilities/plugins/plugins-tab.tsx` does), wrap `window.hermesDesktop` with `createBrowserDesktopPluginsBridge({ api: window.hermesDesktop.api, files: window.hermesDesktop })` before `watchRuntimePlugins()` runs
- Modify: `apps/desktop/src/contrib/runtime-loader.ts` `scanOnce`/`readFolderIdentity`: in remote mode load every folder of the server root (package halves and standalone plugins, decision 5); record `remote: true` on the `PluginRecord`. Duplicate id (decision 6): in remote mode the remote record owns the id and the local copy is published as `<id>:disk-shadowed`, the pattern `runtime-loader.ts` already uses for a bundled twin
- Modify: `apps/desktop/src/contrib/plugins-store.ts:75` `pluginActive` and `:176` `setPluginEnabled`: for a `remote` record the per-PC decision is ignored. Package half: active = agent row `status === 'enabled'` for `packageName` (`$agentPlugins`); toggle calls `toggleAgentPlugin` (`store/agent-plugins.ts:255`) and reloads the agent rows. Standalone: active = id in the server's `desktop_plugins.enabled`; toggle calls `plugins.manage` action `toggle_desktop` (below)
- Modify: `tui_gateway/methods_tools.py` `_PLUGINS_ACTIONS` (`:1893`): `list` rows gain `desktop_enabled` for standalone folders of `desktop-plugins/`; new action `toggle_desktop {name, enable}` writes `desktop_plugins.enabled` in `config.yaml` (default empty = every standalone remote plugin off)
- Modify: `plugins/aegis/gates/activation.py` (Task 4): `plugin_enable` also enables a standalone desktop plugin through `toggle_desktop`, behind the same judge
- Test: vitest cases next to `runtime-loader.test.ts`, `plugins-store` tests, `tests/hermes_cli/test_web_server_surface*.py` (testador card)

- [ ] **Step 1: evidence.** In the sandbox, from a native Desktop pointed at the sandbox gateway, call `window.hermesDesktop.api({path: '/api/desktop-plugins/root'})` and record status and body. Proves the native grant reaches the route on a `webapp` listener; repeat with `webapp.enabled: false` (surface `gateway`) before and after the surface change.
- [ ] **Step 2: testador card (RED).** Contract: (1) remote mode, server root holds `quota/` with marker and `loose/` without → both load; `loose` inactive until `desktop_plugins.enabled` has it, then active; `toggle_desktop` writes the list and nothing to `pluginDecisions.v2`; (1b) same id on local disk and server → remote active, local row `<id>:disk-shadowed` disabled; (2) `quota` agent row `enabled` → loaded active with no localStorage entry; `disabled` → loaded inactive even with a stored per-PC `true`; (3) toggling a remote record calls `plugins.manage` toggle with `enable` and writes nothing to `pluginDecisions.v2`; (4) local mode unchanged (existing `runtime-loader.test.ts` green, disk read used); (5) Python: `gateway` surface serves `/api/desktop-plugins/root`, `dashboard` and `serve` still 404. Mutations: standalone default flipped to on; per-PC decision still consulted for remote records; local copy winning in remote mode; surface flag flipped for `dashboard`.
- [ ] **Step 3: Implement**, export with the repo's patch exporter into `patches/0040-…` + `series.json` entry with its `native_tests`.
- [ ] **Step 4:** `make validate test test-hermes`; desktop build via `.github/workflows/desktop.yml` on the branch.
- [ ] **Step 5: Commit.** `feat(desktop): load a remote gateway's plugin halves (patch 0040)`.

### Task 7: hermes-pessoal skills and docs off `sh` (decision 7)

Repo: `jerbao/hermes-pessoal`, not this one; its own card on board `hermes-pessoal`, child of Task 1.

- [ ] **Step 1:** list every `runtime exec -- sh|bash|cat|ls|find|grep|python3|ps|env|timeout|scp` in `customizations/` and `docs/` (`git grep -n "runtime exec"`; 47 `sh` uses counted 2026-12-12), skipping `skills/.archive/`.
- [ ] **Step 2:** rewrite each as `runtime get|list|stat` (file reads), a `hermes` command, or a named task from Task 2 when one fits; a use with no equivalent is listed in the card for the user, not kept.
- [ ] **Step 3:** `customizations/default/skills/devops/deciding-kanban-blocked-cards/scripts/triage.sh` already uses `hermes kanban` only: confirm it still runs against the sandbox.
- [ ] **Step 4: Commit** in hermes-pessoal. `docs(skills): read the pod through runtime get, not exec sh`.

### Task 8: review and acceptance

- [ ] `revisor` card per code task (FOCO: what `check_exec`/`check_put` accept beyond the listed cases; judge state contents).
- [ ] `homologador` card after Tasks 1-7: ALVO `main..<branch>`, AMBIENTE sandbox instance; DEVE: Desktop shows `quota` on, toggle off applies to a second Desktop, a standalone server plugin starts off and turns on only through `plugin_enable` or the toggle, agent `plugins install --enable` and `runtime put desktop-plugins/...` refused, `runtime get .env` refused, timer versioning still publishes; NÃO DEVE MUDAR: skills' documented `hermes` commands, MCP `updates.py`, backups (`snapshot`/`sqlite-backup`).

## Decisions the user must make

- **D1 dashboard login in `config.yaml`.** Proposed in decision 8: the signing secret moves, rotated, to the home's `.env`. Rotation is required regardless: the current value was printed in a working session on 2026-12-12 (a `grep -A6` of `config.yaml`). Steps (production credential, user-authorized): write a new `HERMES_DASHBOARD_BASIC_AUTH_SECRET` to `/opt/data/.env`, restart the gateway, confirm a fresh login works and an old cookie is refused, then delete `secret` from `config.yaml`. The SealedSecret alternative is dropped: it buys nothing over the home `.env` once Task 3 closes `get .env`.

## What this plan does not cover

- The terminal's `kubectl` as `system:admin` can bypass every layer (edit the Deployment, `kubectl exec`). Separate topic, user's decision.
- A same-uid process in the pod (any enabled agent plugin) can still write `plugins.enabled`. The layers here close the agent's tools, not code already running in the gateway.
- User vs bot messages in the judge: card `t_8286959e`.

## Self-review

- Spec coverage: decision 1 → Task 6; 2 → Task 6 steps 2(2)-(3); 3 → Tasks 1, 4, 5; 4 → Tasks 1-6 live in this repo; 5 → Task 6 (`toggle_desktop`, standalone default off) and Task 4; 6 → Task 6 (shadowed local copy); 7 → Task 7; 8 → D1.
- Placeholders: none; evidence-first steps where behaviour was not observed (Task 2 step 1, Task 3 step 1, Task 6 step 1).
- Names: `check_exec`, `check_put`, `check_get`, `TASKS`, `Client.task`, `record_user`, `asked`, `plugin_enable`, `toggle_desktop`, `desktop_plugins.enabled` used consistently.
