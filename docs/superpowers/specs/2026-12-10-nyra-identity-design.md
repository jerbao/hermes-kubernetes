# Nyra identity: own command, app id and data folder

**Status:** patch, plugin and distribution changes implemented (`patches/0043-nyra-identity.patch`).
Unlike decision 1, the shipped default uses an existing `~/.hermes` when `~/.nyra` is absent. The
terminal migration was not checked. Decisions 1-5 below were taken by the owner on 2026-12-10.

## Problem

The desktop app is already named Nyra (patch `0038-desktop-nyra-name`), but everything under it
still says Hermes: the `hermes` command, the app id `com.nousresearch.hermes` and the data folder
`~/.hermes`. A person who installs Nyra next to a stock Hermes gets two products that share one
app id and one data folder, so one can change the other's state.

Nyra and Hermes are separate products. Compatibility with stock Hermes is a property of our
plugins, not of Nyra: a plugin from this repository must run unchanged in both.

## Decisions

| # | Question | Decision |
|---|---|---|
| 1 | An install that already has `~/.hermes` | Never moved or read by Nyra. A person testing Nyra keeps their Hermes intact. |
| 2 | The terminal checkout `~/.hermes` and the routines that point at it | Renamed in the same effort, with a temporary symlink during the migration. |
| 3 | User-visible identity | Command `nyra` on PATH (no `hermes` command published), own app id, data folder `~/.nyra`. The executable inside the install stays `hermes`, an internal name under decision 4 (option A, chosen 2026-12-10). |
| 4 | Names the user does not see | Unchanged: `HERMES_*` variables (including `HERMES_HOME`), service unit names (`hermes-gateway`, `ai.hermes...`), Python modules (`hermes_constants`, `hermes_cli`). |
| 5 | Plugins | Detect the host at run time; no install-time switch. |
| 6 | Project folder | Read `<project>/.nyra` first; use `<project>/.hermes` only when `.nyra` is absent; never move it. The parts that steer the agent are guarded by regula's permission rules. |

Decision 4 keeps the patch small and lets the plugins import the same modules in both products.
Renaming the variables alone touches 688 distinct `HERMES_*` names (`HERMES_HOME` appears 1464
times in Python), and every upstream bump would conflict.

## What changes

### Upstream patch (new group in `patches/series.json`)

| File (upstream pin) | Today | After |
|---|---|---|
| PATH launchers (`hermes_cli/_launchers.py` `_publish_conveniences`, installers, desktop `cliName`) | `hermes`, `hermes-acp`, `hermes-agent` | `nyra`, `nyra-acp`, `nyra-agent`, each running the install's internal `hermes` launcher |
| `hermes_constants.py:72-79` `_platform_default_hermes_home` | `~/.hermes`, Windows `%LOCALAPPDATA%\hermes` | `~/.nyra`, Windows `%LOCALAPPDATA%\nyra` |
| `hermes_constants.py` | no product constant | `CLI_NAME = "nyra"` (new): the command a person types, for messages; it is not an executable name |
| `apps/desktop/electron/data-paths.mjs:26-33,60` | same defaults as Python | same as the Python change |
| `apps/desktop/product-identity.cjs:62,76` | `cliName` `hermes`, `appId` `com.nousresearch.hermes` | `cliName` `nyra`, `appId` `net.jerb.nyra` |
| `scripts/install.sh:30`, `scripts/install.ps1:33-34,340` | default home `~/.hermes` / `%LOCALAPPDATA%\hermes` | `~/.nyra` / `%LOCALAPPDATA%\nyra` |
| `shutil.which("hermes")` callers: `gateway/run.py:2768`, `hermes_cli/kanban_db_dispatch.py:2355`, `hermes_cli/profiles.py:577`, `hermes_cli/relaunch.py:96`, `terminal_backends/local.py:791`, `hermes_cli/doctor_platform.py:993`, `bots/relay.py:501` | look up `hermes` | look up `nyra`, then `hermes` |
| Desktop: `main.ts:3662` (venv shim), `updater-process.ts:108,129,148` (`hermes`, `hermes.exe`, `hermes.cmd`), `venv-holder-select.ts:68`, `remote-lifecycle.ts:694,895` | `hermes` binary names | unchanged: the internal executable stays `hermes` (decision 3) |
| Desktop: `remote-lifecycle.ts:42,259,318-320,1149,1314`, `ssh-connection.ts:240` | remote home `${HERMES_HOME:-$HOME/.hermes}`, `~/.hermes/desktop-ssh` | `${HERMES_HOME:-$HOME/.nyra}`, `~/.nyra/desktop-ssh` |
| `hermes_cli/main_dashboard.py:925` | token root `Path.home() / ".hermes" / "desktop-ssh"` | `~/.nyra/desktop-ssh` (must match the desktop) |

The protocol scheme `hermes://` (`main.ts:16808`) stays: it is an internal name under decision 4.

Line numbers in this section are on the prepared source tree: upstream `2e0157dd`
(`upstream.lock.json`) with the current patch series applied (`prepare.py --checkout`, commit
`6205fe19`), which is the tree a new patch is written against.
The places that name `.hermes` outside `get_hermes_home()` are not all edited. The plan lists
each one by class: data-folder path (patched), safety guard that recognises the data folder
(patched to also recognise `.nyra`), per-project `.hermes` folder or text only (left as is), and
eval/script/optional skill (left as is; it only runs in upstream's own tooling).

The pod keeps its data root. It sets `HOME=/opt/data` and `HERMES_HOME=/opt/data`
(`containers/hermes.Dockerfile:41,45`) and starts through `hermes_cli._launchers.runtime_command`
(`hermes_kubernetes/runtime/bootstrap.py:188-199`), which runs the module, not the command name.
Because `HOME` is the data root, the new default `~/.nyra` resolves to `/opt/data/.nyra` there.
`ensure_home_alias` (`bootstrap.py:63-71`) already makes `/opt/data/.hermes` a symlink to `.`;
it gains the same symlink for `.nyra`, so any hardcoded `~/.nyra` fallback in the patch lands on
the PVC root instead of an empty subfolder. Two readers of the PVC skip only the `.hermes` alias
and must skip `.nyra` the same way: the state backup (`hermes_kubernetes/backup/state.py:141-147`)
raises `Materialize retained directory symlinks before snapshot` for any other directory symlink
at the root (`:148-151`), and the state restore (`hermes_kubernetes/state/prepare.py:126-132`)
would otherwise walk into the alias. The `/opt/data` mount path itself stays: upstream's
image uses it (`Dockerfile:174,499-500`, including `HERMES_WRITE_SAFE_ROOT`) and it is not a name
the user sees (decision 4).

### Plugins in this repository

A plugin runs inside the host process, so it asks the host instead of guessing.

| Need | Rule | Place today |
|---|---|---|
| Data folder | `hermes_constants.get_hermes_home()`, already used | `regula/hooks.py:77`, `concilium/agent_mesh/host.py:65`, `regula/board_notify.py:98` |
| Run the host's own command | `[sys.executable, "-m", "hermes_cli.main", ...]`, the form core itself prefers (`kanban_db_dispatch.py:2325-2360`, #111569) | `regula/board_notify.py:48` runs `["hermes", ...]` |
| Agent-mesh runner command | same module form instead of the `--hermes-cli` default `hermes` | `concilium/agent_mesh/runner.py:474` |
| Name shown to the user or the model | `getattr(hermes_constants, "CLI_NAME", "hermes")` | messages and skill text that print `hermes ...` |
| Running outside any host (no `hermes_constants`) | `~/.nyra` if it exists, else `~/.hermes` | `aegis/core/switches.py:48` |
| Skill text the model reads | `regula` adds one line to the project context it already injects: `CLI command of this install: <CLI_NAME>` | `regula` context builder |

### Terminal migration (decision 2)

The terminal's `~/.hermes` is the checkout of the private instance repo, not a Hermes data folder.

| Consumer | Reference | Repository |
|---|---|---|
| `cliproxy-update.service` (04:30) and `cliproxy-update-notify.service` (09:00) | `scripts/operations/cliproxy_update.py:67` `HERMES = Path.home() / ".hermes"`, used at `:466,489` | the private instance repo |
| `hermes-workspace-sync.timer` | `systemd/hermes-workspace-sync.service:7,9` (`%h/.hermes`) | the private instance repo, `hermes-kubernetes` (`systemd/`, `examples/instance/systemd/`) |
| `hermes-runtime-backup.service` | `systemd/hermes-runtime-backup.service:7` | `hermes-kubernetes` |
| `hermes-browser-playwright.service` | `ansible/vars/hermes-nativo.yml:70` (Chrome profile under `~/.hermes/bot-desktop`) | the host provisioning repo |
| Pod's view of the terminal | `nyra/instance.json:8,38,49`, `nyra/policy.yaml:3`, `nyra/inventory_vm.py:33`, `scripts/validate_nyra.py:10,97`, `tests/test_nyra.py:82` | the GitOps manifests repo (merge restarts the pod) |
| Distribution defaults | `deploy/kubernetes/instance.json:8`, `deploy/kubernetes/policy.yaml:3`, `config/hermes.yaml:14`, `examples/instance/*`, `hermes_kubernetes/terminal/*`, `backup/*`, `checks/*` | `hermes-kubernetes` |
| `hermes-agent` venv | executables hold `~/.hermes/hermes-agent/venv/bin/python` | recreated after the rename |
| Instance scripts | `scripts/terminal/transition.py:219`, `scripts/source/align.py:15`, `scripts/checks/terminal_identity.py:43` | the private instance repo |

Routines checked and not affected: `nyra/backup.yaml` CronJob (backs up `/opt/data`),
`update.yml` (GitHub, 11:43), `CLIProxyAPI-bundle` `release.yml` (06:00), Hermes cron (one
reminder). No user crontab exists.

Order:

1. `mv ~/.hermes ~/.nyra` and `ln -s ~/.nyra ~/.hermes`, with the sync timer and both cliproxy
   timers stopped. Same filesystem, so the rename is atomic and copies nothing.
2. One PR per repository updates its references: the host provisioning repo, the private instance
   repo, `hermes-kubernetes`, then the GitOps manifests repo last, because its merge restarts the pod.
3. Recreate the `hermes-agent` venv at the new path.
4. Remove the symlink once `git grep -n '\.hermes\b'` over the four repositories finds no
   terminal path, and every timer has run once without it.

## Rollout across products

The patch publishes `nyra` on PATH but keeps the internal executable `hermes` (decision 3), so
callers that run `hermes` by name keep working:

- `runtime exec -- hermes ...` callers (13 files / 29 lines in `hermes-kubernetes`, 68 files /
  178 lines in the private instance repo) need no change: the image puts `/opt/hermes/.venv/bin` on PATH
  (`Dockerfile:543`). Text the user reads moves to `nyra` at its own pace.
- Plugins (section above) land before the patch, so one plugin release runs on both products.

Order: plugin changes (work on both products), then patch and distribution callers in one release,
then terminal migration, then instance repository adoption, then manifests. The terminal moves
before adoption because the ssh backend syncs into the remote data folder.

## Acceptance checks

- On a host with no `~/.hermes` and no `~/.nyra`: `nyra setup` creates `~/.nyra`; nothing is
  created under `~/.hermes`.
- On a host with a stock Hermes in `~/.hermes`: installing and running Nyra leaves every file in
  `~/.hermes` byte-identical (hash the tree before and after).
- The desktop app and a stock Hermes desktop installed together on one machine keep separate
  userData folders and single-instance locks.
- Each plugin in this repository loads and passes its suite on the pinned stock Hermes and on the
  patched Nyra tree.
- After the terminal migration: each timer in the table above completes one run, and the pod's
  terminal `cwd` is `<terminal home>/.nyra`.
- In a pod started from the new image: `readlink /opt/data/.nyra` and `readlink /opt/data/.hermes`
  both print `.`, and `hermes config path` points under `/opt/data` (the pod has no `nyra` command: its PATH is `/opt/hermes/.venv/bin`, `containers/hermes.Dockerfile`).
- With both aliases present, `hermes_kubernetes.backup.state` produces an archive that does not
  contain `.nyra/` or `.hermes/`, and restoring it with `hermes_kubernetes.state.prepare` gives
  back the same tree.

## Not covered

- Renaming `HERMES_*` variables, service unit names or Python modules (decision 4).
- Moving an existing `~/.hermes` into `~/.nyra` on any machine other than the terminal
  (decision 1). The owner's Mac uses only `~/Library/Application Support/Nyra` unless the
  desktop's SSH mode was used there.
- The `Hermes Light` and `bundled` desktop variants: they are not built by this distribution.
