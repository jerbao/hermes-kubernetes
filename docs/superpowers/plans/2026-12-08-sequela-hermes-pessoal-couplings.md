# Coupling map

Rows checked by `python3 -m sequela check` (wired into `make validate`). Columns are fixed:
`role` is one of `reads`, `writes`, `generates-disposable`, `cleans`, `defines`, `documents`;
`what` for paths is `any` or `build-output`. A `generates-disposable` path needs a `cleans` row that
covers it; a `cleans` row with `via <ENV>` counts only while its component reads `<ENV>`.
Not seen by the scan: env names and paths built at run time (variables, `os.path.join`, f-strings),
ports and URLs. Add those rows by hand when you create such a link.

| resource | kind | component | role | what | notes |
|---|---|---|---|---|---|
| `/opt/data` | path | scripts/operations | reads | any | pod HERMES_HOME (PVC); not visible on the terminal |
| `/opt/hermes/.venv` | path | scripts/checks | reads | any | pod interpreter, run through runtime exec |
| `/opt/hermes/.venv` | path | scripts/operations | reads | any | pod interpreter, run through runtime exec |
| `ANTHROPIC_API_KEY` | env | ponytail | reads | | benchmarks/agentic/judge.py |
| `APPDATA` | env | ponytail | reads | | config dir on Windows |
| `APPDATA` | env | quota | reads | | browser_cookies.py |
| `HERMES_HOME` | env | nyra-project | reads | | falls back to ~/.hermes; never reset or clean it |
| `HERMES_HOME` | env | quota | reads | | writes quota_cache.json, quota_monitor.db/json under it |
| `HERMES_HOME` | env | sysone | reads | | switches and audit files under it |
| `HERMES_HOME` | env | scripts/operations | reads | | falls back to /opt/data |
| `SYSONE_SCRATCH_DIRS` | env | sysone | reads | | gate lets agents delete there without CodeGraph |
| `SYSONE_SCRATCH_DIRS` | env | disk-guard | reads | | `_scratch()`, split on `:` |
| `SYSONE_SCRATCH_DIRS` | env | profile .env | defines | | `/home/nyra/mesh-worktrees/bancada` in every profile .env at once |
| `~/mesh-worktrees/bancada` | path | sysone | generates-disposable | any | the only scratch since /tmp and /var/tmp were dropped |
| `~/mesh-worktrees/bancada` | path | disk-guard | cleans | any, idle > 3 days | via SYSONE_SCRATCH_DIRS; at any disk usage |
| `XDG_CONFIG_HOME` | env | ponytail | reads | | |
| `XDG_CONFIG_HOME` | env | quota | reads | | cursor.py, browser_cookies.py |
| `XDG_RUNTIME_DIR` | env | scripts/terminal | reads | | |
| `~/.cache` | path | disk-guard | writes | any | state in ~/.cache/disk-guard |
| `~/.cache` | path | disk-guard | cleans | build-output | ROOTS, find_builds |
| `~/.gemini` | path | quota | reads | any | inspects credentials only |
| `~/.hermes` | path | nyra-project | writes | any | file sync; never reset or clean it |
| `~/.local` | path | disk-guard | reads | any | ~/.local/bin/uv; runs `uv cache clean` |
| `~/.ssh` | path | nyra-project | reads | any | permission deny rules; credentials change only through their own commands |
| `~/code-repos` | path | disk-guard | cleans | build-output | ROOTS, find_builds |
| `~/mesh-worktrees` | path | agent-mesh | writes | any | default worktree_root |
| `~/mesh-worktrees` | path | disk-guard | cleans | build-output | ROOTS, find_builds; does not cover the bancada (any) |
| `HERMES_KANBAN_TASK` | env | hermes-mobile-app-connector | reads | | push/adapter.py; set by the kanban dispatcher, quoted by every SOUL |
| `HERMES_SESSION_PLATFORM` | env | advanced-delegation | reads | | model_map.py |
| `HERMES_SESSION_PLATFORM` | env | hermes-mobile-app-connector | reads | | |
| `TERMINAL_CWD` | env | checkpoint-tools | reads | | |
| `/var/tmp/hermes-image-copy-` | path | scripts/operations | generates-disposable | any | image_copy.py: OCI archive on the target host |
| `/var/tmp/hermes-image-copy-` | path | scripts/operations | cleans | any | image_copy.py `rm -f` after import |
