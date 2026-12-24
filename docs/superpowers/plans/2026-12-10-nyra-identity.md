# Nyra Identity Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tests are written by the `testador` profile (child card), never by the implementer; each task gives the behavior contract the tests must enforce.

**Goal:** Nyra keeps its data in `~/.nyra` (Windows `%LOCALAPPDATA%\nyra`) under its own app id, never touches an existing `~/.hermes`, and our plugins keep working on both Nyra and stock Hermes.

**Architecture:** one new core patch group for the data folder, plus edits to the groups that already own some of the touched files; the pod keeps `/opt/data` and gains the alias `/opt/data/.nyra -> .`; plugins ask the host for paths and commands instead of naming `hermes`. The terminal checkout moves from `~/.hermes` to `~/.nyra` before the first image with the patch is adopted.

**Tech Stack:** Python 3.14 (upstream checkout), TypeScript/Electron (desktop), Bash/PowerShell installers, this repo's patch series (`patches/series.json`, `upstream.lock.json`), Kubernetes (the ephemeral test namespace).

**Spec:** `docs/superpowers/specs/2026-12-10-nyra-identity-design.md` (approved by the owner on 2026-12-10).

## Global Constraints

- Data folder default: `~/.nyra`; Windows `%LOCALAPPDATA%\nyra`; `HERMES_DATA_DIR_SUFFIX` still appends (`hermes_constants.py:72-79`).
- App id: `net.jerb.nyra`.
- Unchanged names (decision 4): every `HERMES_*` variable, service unit names, Python modules, the `hermes://` scheme, `/opt/data`, `/root/.hermes` inside docker/modal sandboxes.
- Nyra never reads, moves or writes `~/.hermes` on a machine other than the terminal (decision 1).
- Line numbers are on the prepared tree: upstream `2e0157dd` + series = commit `6205fe19` (`prepare.py --checkout`).
- A file already owned by a patch group is edited inside that group, never in a new one (owners measured on `origin/feat/desktop-nyra-name`): `terminal_backends/credential_files.py` (0002), `tui_gateway/server.py` (0009), `gateway/run.py` (0027), `tools/checkpoint_remote.py` (0029), `hermes_cli/ssh_workspace_fs.py` (0032), `hermes_cli/main.py` (0033), `apps/desktop/electron/main.ts` (0034), `apps/desktop/product-identity.cjs` (0038).
- Repo rules: no push to `main`, no merge, no PR without the owner; `revisor` and `homologador` sign the tip before a PR.

---

## What was measured

Classification of every production line that names `.hermes` outside `get_hermes_home()`:
`docs/superpowers/plans/2026-12-10-nyra-identity-hermes-paths.tsv` (461 rows, one per `file:line`).

| Class | Rows | Treatment |
|---|---|---|
| `PATH` | 41 | Default data-folder path: becomes `.nyra`. 5 of these rows, under `scripts/` and `nix/`, are upstream dev tooling and stay. |
| `GUARD` | 24 | Safety check that recognises the data folder by name: also recognises `.nyra`. Exceptions: `tools/file_tools_write_guards.py:261` stays `.hermes` only (Task 4). `hermes_cli/backup_restore.py:460` is the archive member prefix, not the data folder: it accepts both `.hermes` and `.nyra`, so old backups restore. |
| `PROJECT` | 27 | Per-project `<repo>/.hermes/` folder: 7 rows are read through `project_dir` (Task 9); the other 20 stay. |
| `TEXT` | 369 | Comment, docstring or message: stays. |

Source of the rows: a subagent classified 451 lines (`git grep '\.hermes'` minus tests, evals, optional skills, website). Checked by reading the code, which changed 12 rows:
- `agent/credential_pool.py:1575` is a label for an error message, not a path (`TEXT`): the file it names comes from `get_hermes_home()` (`agent/anthropic_credentials.py:930`).
- `tui_gateway/server.py:410` maps the basename `.hermes` to the default profile (`GUARD`).
- 10 regex rows were missing because the pattern escapes the dot (`\.hermes`): `approval/threat_patterns.py:136,138`, `tools/skills_guard.py:81,209,506`, `tools/skills_guard_credentials.py:29`, `hermes_cli/plugins_install_scan_context.py:162,501`, `approval/detection/hermes_store.py:13`, `approval/detection/patterns.py:47` (all `GUARD`).

The card's narrow grep (`home()/'.hermes'`, `expanduser('~/.hermes')`, `join(..., '.hermes')`) prints 55 lines on `6205fe19`: 18 are rows of the table, 37 sit in `evals/` and `optional-skills/` and stay.

Non-Python places (same tree, comments excluded): `apps/desktop/electron/*.ts` and `data-paths.mjs` hold 46 lines; the data-folder ones are listed in Task 3. The rest are temp-file prefixes (`.hermes-save-*`, `.hermes-update-in-progress`, `.hermes-bootstrap-complete`) and the install's own `<root>/.hermes/bin` launcher folder: internal names, they stay.

**Command name (decided 2026-12-10, option A, card ):** only the command a person types becomes `nyra`; the executable inside the install stays `hermes`. Renaming the executable too (option B) touches 42 upstream files instead of 17; the 25 extra files (process checks, Windows and desktop updaters, Docker shim) had at least 770 upstream commits between 2026-09-08 and 2026-12-08. Upstream already ships this split for desktop channel builds: `cli_command_name` (`pm/environments.py:252-259`) returns the published name (`hermes-canary`), `cli_launcher_names` (`:275-280`) accepts `hermes` and that name, and `stageDesktopLaunchers` (`apps/desktop/scripts/write-build-stamp.mjs`) copies the launcher under `identity.cliName`.

---

## Phase order

1. Task 1 (plugins) and Task 2 (pod alias) land first: they work on today's image.
2. Tasks 3-5 (core patch) in one distribution release.
3. Task 6 (terminal migration, steps 1-3) **before** the instance adopts that release. The ssh terminal backend syncs credentials, skills and cache to the remote `~/.hermes` today (`terminal_backends/credential_files.py:462`, `tools/image_generation_tool.py:291`); the patch moves that to `~/.nyra`. Adopted first, the new image would create a fresh `~/.nyra` beside the checkout and the later `mv ~/.hermes ~/.nyra` would collide. With the checkout moved first and `~/.hermes -> ~/.nyra` in place, both images write into the same folder.
4. Instance adoption (the private instance repo), then the GitOps manifests repo.
5. Task 7 (command) in the same release as Tasks 3-5. Task 9 (project folder) any time after Task 1.

---

### Task 1: Plugins run the host, not `hermes`

**Repo:** `hermes-kubernetes`, branch `feat/nyra-plugins-host-neutral`.

**Files:**
- Modify: `plugins/regula/board_notify.py:46-54` (`create_session`)
- Modify: `plugins/concilium/agent_mesh/runner.py:474` (`--hermes-cli` default)
- Modify: `plugins/aegis/core/switches.py:43-49` (`home()` outside a host)
- Modify: `plugins/regula/context.py:121` (`build`) — one line naming the install's command
- Test (testador): `plugins/regula/tests/test_board_notify.py`, `plugins/concilium/tests/test_units.py`, `plugins/aegis/tests/test_core.py`, `plugins/regula/tests/test_context.py`

**Interfaces:**
- Produces: `create_session(profile, board)` runs `[sys.executable, "-m", "hermes_cli.main", "-p", profile, "chat", "-Q", "-q", f"Board {board}"]`.
- Produces: runner `--hermes-cli` default = `sys.executable` plus module form; `host.py:91-94` keeps `bots.relay._hermes_cli()` for the parent, which core resolves.
- Produces: `switches.home()` without `hermes_constants` returns `~/.nyra` if that folder exists, else `~/.hermes`.
- Produces: `context.build` appends `CLI command of this install: <name>` where `<name> = getattr(hermes_constants, "CLI_NAME", "hermes")`.

- [ ] **Step 1:** Create a `testador` child card with this contract:
  1. `create_session` argv starts with `sys.executable, "-m", "hermes_cli.main"`; no element equals `"hermes"`. Mutation: restore `"hermes"` → fails.
  2. The `-Q` session id parse still reads stderr (`board_notify.py:51`). Mutation: parse stdout only → fails.
  3. Runner with no `--hermes-cli` builds an argv whose program is `sys.executable`. Mutation: default back to `"hermes"` → fails.
  4. `switches.home()` with `hermes_constants` unimportable: tmp `HOME` with only `.nyra` → `.nyra`; with only `.hermes` → `.hermes`; with both → `.nyra`. Mutation: drop the `.nyra` check → case 1 and 3 fail.
  5. `context.build` with a stub `hermes_constants.CLI_NAME = "nyra"` contains `CLI command of this install: nyra`; without the attribute it says `hermes`. Mutation: hardcode `hermes` → first case fails.
  Lint: `uvx ruff@0.14.0 check plugins` and `format --check` on the touched files.
- [ ] **Step 2:** Run the plugin suites on the current pin to see the new tests fail: `make test PYTHON=.local/venv/bin/python` (plugin checks run through `hermes_kubernetes.checks.plugins --source`).
- [ ] **Step 3:** Implement the four changes listed in Interfaces.
- [ ] **Step 4:** Run the same command; all plugin suites pass.
- [ ] **Step 5:** `git hermes-commit -m "fix(plugins): run the host's own Hermes instead of the hermes command"`; `kanban_request_review(reviewer="revisor")`.

### Task 2: Pod alias `/opt/data/.nyra` and backup/restore

**Repo:** `hermes-kubernetes`, branch `feat/nyra-pod-alias`.

**Files:**
- Modify: `hermes_kubernetes/runtime/bootstrap.py:63-71` (`ensure_home_alias`)
- Modify: `hermes_kubernetes/backup/state.py:142-151` (skip list in the walk)
- Modify: `hermes_kubernetes/state/prepare.py:126-132` (restore walk)
- Modify: `tests/integration/image_bootstrap.py` (via testador)
- Test (testador): `tests/backup/test_state_snapshot.py` (already builds a `.hermes` alias at `:81` and checks the archive at `:92`), `tests/state/test_prepare_state.py`, `tests/runtime/test_project.py` (calls `ensure_home_alias`)

**Interfaces:**
- Produces: `HOME_ALIASES = (".hermes", ".nyra")` in `bootstrap.py`, imported by `backup/state.py` and `state/prepare.py`; `ensure_home_alias(home)` creates and checks each alias the same way it does `.hermes` today.

- [ ] **Step 1:** Create a `testador` child card with this contract:
  1. `ensure_home_alias` on an empty home where `HOME == home` creates both `.hermes` and `.nyra`, each a symlink whose `readlink` is `.`.
  2. A real directory at `home/.nyra` raises `ValueError` (same rule as `.hermes`, `bootstrap.py:70-71`).
  3. `build_snapshot` with both aliases present succeeds and the archive has no member named `.nyra` or starting with `.nyra/` (extend the `.hermes` check at `test_state_snapshot.py:92`). Mutation: remove `.nyra` from the skip → raises `Materialize retained directory symlinks before snapshot`.
  4. A `.nyra` symlink pointing anywhere other than `.` still raises. Mutation: skip every symlink named `.nyra` → fails.
  5. Restore with both aliases in the source returns the same tree (file list and bytes) and does not recurse into the alias.
  6. `image_bootstrap.py`: after `prepare(home, policy=policy)`, `os.readlink(home/".nyra") == "."` and `os.readlink(home/".hermes") == "."`; `build_snapshot` runs with both present.
- [ ] **Step 2:** Run `python3 -m unittest tests.backup.test_state_snapshot tests.state.test_prepare_state tests.runtime.test_project`; new cases fail.
- [ ] **Step 3:** Implement `HOME_ALIASES` and the three loops.
- [ ] **Step 4:** Same command passes; `make validate` passes.
- [ ] **Step 5:** Commit `feat(runtime): add the /opt/data/.nyra alias and skip it in backup and restore`; reviewer; then homologation (Task 8, part 1).

### Task 3: Data folder default in core (new group `0039-nyra-data-folder`)

**Repo:** `hermes-kubernetes`, branch `feat/nyra-data-folder`, based on `feat/desktop-nyra-name` until PR #112 merges.

**Files (new group unless the file is owned, see Global Constraints):**
- Modify: `hermes_constants.py:72-79` (`_platform_default_hermes_home`): `".nyra" + suffix`, Windows `"nyra" + suffix`; `:173` (sudo user root); `:345` (`_is_hermes_profiles_root` accepts `.nyra`).
- Modify: every `PATH` row of the TSV outside `scripts/` and `nix/` (36 rows) to the new default. Where the row repeats the default instead of calling `get_hermes_home()`, call `hermes_constants._platform_default_hermes_home(os.environ, Path.home)` or `get_hermes_home()`; keep a literal only where `hermes_constants` cannot be imported (`agent/file_safety.py:39`, `skills/*/scripts/_hermes_home.py`), and make that literal `.nyra`.
- Modify: `hermes_platform/resolver/known_dirs.py:33` (`~/.nyra/bin`, Windows `%USERPROFILE%/.nyra/bin`) and `:54` (`~/.nyra*`; Windows `%LOCALAPPDATA%/nyra*`, `%USERPROFILE%/.nyra`). No `.hermes` glob remains (decision 1).
- Modify: `persistence/sqlite/_state/guard.py:31-36` (Windows `nyra`, POSIX `.nyra`).
- Modify: `terminal_backends/credential_files.py:462` and `tools/image_generation_tool.py:291` (ssh base `~/.nyra`; docker/modal `/root/.hermes` stay). `credential_files.py` goes into group 0002.
- Modify: `apps/desktop/electron/data-paths.mjs:32,60`, `apps/desktop/electron/fs-ipc.ts:65`, `apps/desktop/electron/remote-lifecycle.ts:42,259,318,320,1149,1314`, `apps/desktop/electron/ssh-connection.ts:240`, `hermes_cli/main_dashboard.py:925` (desktop and dashboard must agree on `~/.nyra/desktop-ssh`).
- Modify: `scripts/install.sh:30`, `scripts/install.ps1:33-34,340`.
- Test (testador): upstream native tests of each touched module, found with `git grep -l <function> tests/` in the prepared tree; register new files in the owning group's `native_tests`.

**Interfaces:**
- Consumes: nothing from Tasks 1-2.
- Produces: `hermes_constants._platform_default_hermes_home` returns `<home>/.nyra<suffix>` (POSIX) / `<LOCALAPPDATA>/nyra<suffix>` (Windows).

- [ ] **Step 1:** Worktree + `make checkout` (skill `hermes-kubernetes-pr-workflow`, "Order of work").
- [ ] **Step 2:** `testador` child card (workdir `<worktree>/hermes-agent`), contract:
  1. `get_hermes_home()` with no `HERMES_HOME`: POSIX `<HOME>/.nyra`, Windows `<LOCALAPPDATA>/nyra`; with `HERMES_DATA_DIR_SUFFIX=-beta` → `.nyra-beta`.
  2. A tmp `HOME` holding a populated `.hermes` and no `.nyra`: `hermes setup --non-interactive` (or the smallest command that creates the home) creates `.nyra` and leaves every file of `.hermes` byte-identical (hash the tree before/after).
  3. `known_dirs.hermes_home_globs()` contains no pattern that matches `.hermes`.
  4. `_platform_default_hermes_home` mutation back to `.hermes` makes 1 and 2 fail.
  5. `data-paths.mjs` returns `~/.nyra` for the same inputs as the Python default (desktop unit test next to the existing one).
  6. `main_dashboard.py` token root and `remote-lifecycle.ts` `REMOTE_LOCK_DIR` name the same folder.
- [ ] **Step 3:** Edit the files above; export with `python3 -m hermes_kubernetes.source.patches`; restore untouched patches and their `sha256` as the skill describes.
- [ ] **Step 4:** `make validate`, `make test-hermes`, `bash scripts/run_tests.sh <native tests>`; prove the series applies on a pristine `6205fe19` parent.
- [ ] **Step 5:** Commit `feat(core): default the data folder to ~/.nyra`; reviewer.

### Task 4: Guards recognise `.nyra`

Same branch and group as Task 3.

**Files:** every `GUARD` row of the TSV (24, with `backup_restore.py:460` accepting both prefixes and `file_tools_write_guards.py:261` left). The pytest seat belts (`agent/credential_pool.py:711`, `hermes_cli/auth.py:486,523`, `hermes_cli/auth_oauth_grants.py:802`, `hermes_cli/auth_xai.py:120`) compare against the real default and follow it to `.nyra`. Pattern guards (`approval/*`, `tools/skills_guard*.py`, `hermes_cli/plugins_install_scan_context.py`, `agent/redact.py:1728`, `agent/file_safety.py:684`, `gateway/media_fetch.py:41`) accept `\.(?:hermes|nyra)`. `tools/file_tools_write_guards.py:261` stays `.hermes` only: it asks approval for any file directly in `<repo>/.hermes/`, and `<repo>/.nyra/` holds regula's `PENDENCIAS.md` and `homologacao.md`, edited every session; Task 9 protects the parts of `.nyra` that steer the agent through regula instead. `approval/detection/home_fold.py:175,181` keeps folding to `~/.hermes` (the patterns key on it; the fold already covers the active home through `get_hermes_home()`), and `_home_spellings` gains the `.nyra` default. `hermes_cli/_subprocess_compat.py:797` and `tui_gateway/server.py:410` accept `.nyra` as well (`server.py` goes into group 0009).

- [ ] **Step 1:** `testador` contract: for each guard, one case with `~/.nyra/<target>` that must trigger exactly like `~/.hermes/<target>` today (same verdict, same rule id). Mutation per guard: drop `nyra` from its alternation → its case fails. Use the existing upstream test of each guard (`tests/approval/test_approval_hermes_home_spellings.py` for the fold).
- [ ] **Step 2:** Implement; run the guard tests; commit `feat(core): recognise the .nyra data folder in safety guards`; reviewer.

### Task 5: App id

**Files:** `apps/desktop/product-identity.cjs:76` (group 0038): `appId` `net.jerb.nyra`. `apps/desktop/electron/main.ts` (group 0034): the Windows AUMID is always `PRODUCT_IDENTITY.appId`, with no legacy fallback. `hermes_cli/linux_desktop_entry.py` (group 0039): `APP_ID` `net.jerb.nyra`, so the launcher file name and `StartupWMClass` match the window; an old `com.nousresearch.hermes.desktop` becomes a hidden alias like `hermes.desktop`, and `gui_uninstall.py` removes both.

- [ ] **Step 1:** `testador` contract: `tests/source/test_desktop_brand.py` asserts the packaged `Info.plist` `CFBundleIdentifier` is `net.jerb.nyra` and the Windows `AppUserModelId` is the same. Mutation: old id → fails.
- [ ] **Step 2:** Implement, rebuild the three desktop artifacts in CI, commit `feat(desktop): give Nyra its own app id`; reviewer; homologation (Task 8, part 3).

### Task 6: Terminal migration (decision 2)

Runs on the terminal by the owner's agent, with the owner told before step 1 (it stops timers for a few minutes).

- [ ] **Step 1:** Stop `hermes-workspace-sync.timer`, `cliproxy-update.timer`, `cliproxy-update-notify.timer` (user units); confirm no `hermes-agent` process runs from `~/.hermes`.
- [ ] **Step 2:** `mv ~/.hermes ~/.nyra && ln -s ~/.nyra ~/.hermes` (same btrfs filesystem: a rename). Prove: `readlink ~/.hermes` prints `<terminal home>/.nyra`; `git -C ~/.nyra status` is clean.
- [ ] **Step 3:** Restart the three timers; `systemctl --user start hermes-workspace-sync.service` and read its exit status.
- [ ] **Step 4:** One PR per repo moving every reference in the spec's "Terminal migration" table, in this order: the host provisioning repo, the private instance repo, `hermes-kubernetes`, the GitOps manifests repo last (its merge restarts the pod). Each PR's proof: `git grep -n -E '(%h|~|\$HOME)/\.hermes\b'` prints nothing.
- [ ] **Step 5:** Recreate the `hermes-agent` venv under `~/.nyra/hermes-agent`.
- [ ] **Step 6:** After every timer ran once and the pod's terminal `cwd` is `<terminal home>/.nyra`, remove the `~/.hermes` symlink.

### Task 7: Command name `nyra` (option A)

Same branch as Task 3; desktop lines go into group 0038, the rest into the new group.

**Files:**
- Modify: `apps/desktop/product-identity.cjs:62`: `cliName` `nyra` (light: `nyra-light`) plus the channel suffix. The existing channel code then publishes the desktop launcher as `nyra` and records it in the payload manifest (`stageDesktopLaunchers`); `cli_command_name` returns `nyra` and `cli_launcher_names` accepts `nyra` and `hermes`.
- Modify: `hermes_cli/_launchers.py:704-719` (`_publish_conveniences`): the PATH names become `nyra`, `nyra-acp`, `nyra-agent`; each still execs `<root>/.hermes/bin/hermes` / `hermes-acp`. `expose_cli` (`:1028-1080`) and `_expose_windows_user_bin` (`:1227`) publish those names. `_owns_launcher` (`:678-701`) keeps recognising the old `hermes` conveniences.
- Modify: `scripts/install.sh` (PATH launcher and the closing "run `hermes`" messages), `scripts/install.ps1` (`Publish-UserCommand`, `:1444`), `hermes_cli/_install_repair.py:24`.
- Modify: the 7 `shutil.which("hermes")` callers (`gateway/run.py:2768`, `hermes_cli/kanban_db_dispatch.py:2355`, `hermes_cli/profiles.py:577`, `hermes_cli/relaunch.py:96`, `terminal_backends/local.py:791`, `hermes_cli/doctor_platform.py:993`, `bots/relay.py:501`): look up `nyra`, then `hermes`. The pod has only `hermes` on PATH (`Dockerfile:543`), so the second lookup keeps it working there.
- Modify: `pm/environments.py:259` fallback `"hermes"` → `"nyra"`, so messages built from `cli_command_name` name the command a person types; `cli_launcher_names` keeps `hermes` in its set.
- Create: `hermes_constants.CLI_NAME = "nyra"` (used by Task 1's regula line; a message string, never an executable lookup).
- Modify: remote candidates `apps/desktop/electron/remote-lifecycle.ts:257` and `hermes_cli/gateway_connections_ssh_remote.py:219` try `~/.local/bin/nyra` before the `hermes` entries; `hermes_cli/uninstall.py:174-176`, `hermes_cli/update_cmd_maint.py:735`, `hermes_cli/linux_desktop_entry.py:515` add the `/usr/local/bin/nyra*` names.
- Unchanged: `pyproject.toml [project.scripts]` and `_launchers.ENTRY_POINTS` (they name the internal executables; `_launchers.py:131` keeps them in lockstep), every process check, every `.hermes/bin/hermes` path, the Docker shim, the `runtime exec -- hermes` callers (8 files in `hermes-kubernetes`, 43 in the private instance repo).

- [ ] **Step 1:** `testador` child card, contract:
  1. Fresh source install in a tmp `HOME`: `~/.local/bin/nyra` exists and `nyra --version` runs; no `~/.local/bin/hermes` is created. Mutation: publish the old names → fails.
  2. A HOME with an existing `~/.local/bin/hermes`: after `expose_cli()`, `nyra` exists and the old file is byte-identical (decision 1).
  3. `cli_command_name` of a payload whose manifest names `bin/nyra` returns `nyra`; `cli_launcher_names()` contains `hermes` and `nyra`.
  4. `gateway.status` recognises a gateway started as `nyra gateway run` and one started as `hermes gateway run`.
  5. Each `which` caller with only `hermes` on PATH resolves it; with both, resolves `nyra`.
- [ ] **Step 2:** Implement; native tests; `apps/desktop/scripts/side-by-side-launchers.test.mjs`.
- [ ] **Step 3:** Commit `feat(core): publish the nyra command`; reviewer.

### Task 9: Project folder `.nyra` (read `.nyra`, fall back to `.hermes`)

Decided 2026-12-10: Nyra reads a project's `.nyra/` first and uses `.hermes/` only when `.nyra/` does not exist; nothing is moved. The parts that steer the agent are guarded by regula's existing permission rules, not by a new system.

**Core (new group of Task 3):**
- Create in `hermes_constants.py`: `project_dir(root: Path) -> Path` returns `root/".nyra"` if it is a directory, else `root/".hermes"` if it is a directory, else `root/".nyra"`; it creates nothing.
- Use it at the 7 places that build `<project>/.hermes`: `agent/skill_utils.py:539`, `hermes_cli/plugins_discovery.py:210`, `hermes_cli/web_server_dashboard.py:603`, `hermes_cli/plugin_dev.py:316`, `gateway/session_local.py:228`, `agent/verify/environment.py:17`, `tui_gateway/prompt_attachments.py:122`.
- Existing gates stay: project skills load only for roots in `skills.trusted_project_dirs`; project plugins only with `HERMES_ENABLE_PROJECT_PLUGINS=1`.

**regula:**
- Modify: `plugins/regula/permissions.py:27-30` (`_rule_names`): add `<agent dir>/skills/`, `<agent dir>/plugins/` and `<agent dir>/environment.json`. Edits there then ask approval through the path that already guards `settings.json` (`permissions.py:571-574`); `PENDENCIAS.md`, `homologacao.md` and `MEMORIA.md` stay free.

- [ ] **Step 1:** `testador` contract:
  1. `project_dir`: only `.hermes` → `.hermes`; only `.nyra` → `.nyra`; both → `.nyra`; neither → `.nyra`, and the call creates nothing.
  2. Trusted root with `.hermes/skills` and no `.nyra`: those skills load. With `.nyra/skills` present: those load and `.hermes/skills` does not.
  3. `hermes verify` writes `<root>/.nyra/environment.json` where neither folder exists, and `.hermes/environment.json` where only `.hermes` exists.
  4. regula: `write_file` to `.nyra/skills/x/SKILL.md` returns `approve` with the rule-files reason; to `.nyra/pending.md` returns `None`. Mutation: drop the new names → the first case fails.
- [ ] **Step 2:** Implement; native tests and the regula suite.
- [ ] **Step 3:** Commit `feat: read the project .nyra folder before .hermes`; reviewer.

### Task 8: Homologation

Authorization recorded on card (only the ephemeral test namespace, label `app.kubernetes.io/part-of=<test label>`, delete by label at the end even on failure).

- [ ] **Part 1 — container:** `scripts/test_image.sh <image>` with the Task 2 image: `image_bootstrap.py` passes, including the alias and backup checks.
- [ ] **Part 2 — cluster:** one PVC (`<storage class>`, 1Gi) and one pod with the same image as user 10000, `HOME=/opt/data`, `HERMES_HOME=/opt/data`, no network (`default-deny` already applies). Run `prepare()`, both `readlink`, `build_snapshot`, restore into a second folder and `diff -r`. In the same pod, `hermes --version` exits 0 through `PATH` (spec "Rollout": `runtime exec -- hermes` callers need no change). Delete by label; `kubectl get pods,pvc -n <test namespace> -l app.kubernetes.io/part-of=<test label>` prints nothing.
- [ ] **Part 3 — desktop:** the homologador checks the three artifacts (`CFBundleIdentifier`, user data folder name, `~/.nyra` created on first run in a fresh HOME). The Mac run is the owner's manual test.

## Self-review

- Spec "Upstream patch" table: Tasks 3, 5 and 7 (option A).
- Spec decision 6 (project folder): Task 9.
- Spec "Plugins": Task 1. "Terminal migration": Task 6. Pod and backup/restore: Task 2 and Task 8.
- Spec "Rollout" order changed: terminal migration moves before instance adoption (reason in "Phase order").
- Acceptance checks of the spec map to: Task 3 contract 2 (byte-identical `~/.hermes`), Task 5 + Task 8 part 3 (separate userData and lock), Task 1 (plugins on both products), Task 6 step 6 (terminal `cwd`), Task 8 parts 1-2 (alias, backup, restore).