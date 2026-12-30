# Differences from upstream Hermes Agent

This page is for people deciding whether to run this distribution, or whether
to update it. It says what differs from
[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) and
why.

## In one paragraph

This repository is not a fork. It pins one upstream release, applies a short
list of patches at build time and adds its own code around the result. The core
you run is upstream plus those patches. Everything else (Kubernetes runtime,
images, plugins, sync with a private repository) lives in separate directories
and does not touch upstream files.

## Which upstream version

`upstream.lock.json` names the upstream tag and commit. Today `main` pins
upstream `v1.1.0`. Each distribution release keeps the pin it was built with.
To see the pin of a release, read the lock file at its tag:

```sh
git show v0.3.3:upstream.lock.json | head -8
```

A daily workflow checks for new stable upstream releases and opens a PR here
when the pin should move. Nothing is merged automatically.

## Patches to the core

`patches/series.json` lists every patch, the upstream files it owns and the
upstream tests that must pass with it. `upstream.lock.json` repeats the list
with a SHA-256 per patch, so a changed patch fails the build. Gaps in the
numbering are retired patches.

To read the patched source as a normal tree:

```sh
make checkout   # rebuilds the ignored hermes-agent/ directory
```

The patches fall into a few groups. Numbers point to files in
[`patches/`](../patches/).

### Image and process supervision

- **AlmaLinux base** (`0001`). The image is built on AlmaLinux 10 for
  x86-64-v2 instead of Debian, so it runs on older x86 servers.
- **No stray gateways** (`0030`). Inside the pod, a gateway started outside the
  supervisor is refused. Restarts wait for the supervised one instead of
  starting a second copy.

### Terminal on another machine

Upstream can run commands over SSH. This distribution makes that the normal
setup: the agent runs in the pod, its shell runs on a separate VM or LXC.

- **SSH transport and file sync** (`0002`). Commands and file syncs between the
  pod and the terminal host are batched and cached, and each profile's files
  stay apart. The ssh client's own messages, such as the ones it prints when
  the host refuses a shared session (`MaxSessions`), go to a separate log and
  appear in command output only when ssh itself fails. Only errors are logged,
  so a host that stops responding ends the command with exit 255 and without
  the client's timeout message. Closing one SSH environment no longer ends the
  commands that other environments run over the same connection.
- **Workspace on the terminal host** (`0032`). The folder you pick for a
  session, the "Move to project" action and the Desktop review pane all run git
  on the terminal host, where the code actually is.
- **Checkpoints on the terminal host** (`0029`). `/rollback` snapshots are taken
  where the files live, pruned periodically and expired after
  `checkpoints.retention_days`.
- **Small fixes** (`0019`, `0028`). Shell tracing no longer corrupts the
  working-directory marker; no false warning that a remote folder is missing on
  the pod.

### MCP servers and tools

- **MCP servers in separate pods** (`0004`). A stdio MCP server can run in an
  executor pod reached over SSH instead of inside the Hermes pod.
- **Keep chosen tools visible** (`0026`). `tools.tool_search.keep` pins named
  plugin or MCP tools so tool search does not hide them.
- **Delegation route toolsets** (`0046`). Upstream refuses a route that shares no
  toolset with the parent; the patch also refuses it when the child is built, and
  saving the delegation settings rejects an invalid toolset list.

### Models, providers and cost

- **Usage and quota display** (`0003`, `0006`, `0007`, `0008`). Token and cache
  counts for Anthropic in the auxiliary client; read-only subscription usage for
  custom proxy providers, with every quota window shown in Desktop.
- **Prompt cache lifetime** (`0021`). Cache markers say 5 minutes explicitly, so
  a proxy does not silently extend subagent caches to 1 hour.
- **MiniMax thinking effort** (`0020`). MiniMax M3.1 and M4 get only
  `output_config.effort` on the Anthropic wire, never `budget_tokens`, and
  `reasoning_effort` on the OpenAI one. The US host `api-us.minimax.io` is
  recognized on both.
- **Fallback hook** (`0039`). A plugin can ask for one compaction pass after the
  agent falls back to another provider.

### Responsiveness

- **Busy database** (`0009`, `0011`). Session and approval controls still answer
  while the SQLite database is busy or the agent is still starting. Background:
  [SQLite contention](operations/sqlite-contention.md).
- **Slow requests off the main queue** (`0013`). Expensive interface polls no
  longer hold up every other request.
- **Skill caches** (`0016`, `0018`). Skill data is cached so it is not read and
  parsed again on every request.
- **Message order** (`0017`). Messages keep their order after a prompt is
  rewritten.

### Desktop app

- **Named Nyra** (`0034`, `0035`, `0038`). Window titles, menus, product name
  and the dashboard icon say Nyra. The browser tab shows the agent's own name.
  File names, app id and user data stay `hermes`, so existing settings carry
  over.
- **Builds for macOS from Linux** (`0036`). Lets CI pack the macOS app on a
  Linux runner.
- **Remote plugins** (`0040`). Desktop connected to a remote gateway loads that
  gateway's Desktop plugins.
- **Session controls after a reconnect** (`0010`). They refresh when the
  gateway comes back.
- **Pins from earlier builds** (`0048`). A pin the gateway had not confirmed
  before the update is still sent after it.

### Sessions, background work and Kanban

- **Wake on completion** (`0025`). A background job can ask that its result
  start a new turn even when nobody has the chat open. The result of a job
  that ran longer than 30 minutes is delivered too.
- **Session limits on resume** (`0033`, `0037`). `chat -c <title>
  --create-if-missing` keeps its `--max-turns` and `--run-budget`; with
  `--update-limits`, a resumed session accepts new limits.
- **Rewritten replies** (`0049`). When a `pre_verify` hook asks for the whole
  reply again, only the rewrite stays in the chat. The first reply comes back
  if the turn ends without a rewrite.
- **Secrets in stored replies** (`0050`). A stopped, cut or rewritten reply is
  stored with its secrets masked, like an ordinary reply. This includes the
  Codex copy of the text, the copy that `hermes send` leaves in the chat, and
  the reply lines kept as evidence for `/goal`. The copy that a webhook route
  with `mirror_to_session` leaves in the chat is stored as sent, so the agent
  can repeat it. The delivered text does not change. A reply waiting to be
  delivered keeps its exact text, so it can be sent again after a crash. A
  masked copy is stored beside it and replaces the text once the reply is
  delivered or given up, so a secret known only to the process that crashed
  stays masked, and one registered later is not masked in that reply. A reply
  queued before this change has no copy and is masked when it settles. A reply
  that failed and is only retried at the next restart, such as one to a chat
  that blocked the bot, keeps its exact text until then. With several profiles
  in one gateway, the copy follows the settings and known secrets of the
  profile that wrote the reply; if that profile cannot be loaded, only the
  secrets it already registered. If masking fails when the reply is queued, the
  row has no copy and is masked when it settles, with the launch profile's
  secrets. Replies settled before this change are not masked afterwards. If the
  system clock moves back just before a crash, a reply can be sent twice, the
  second time with the possible-duplicate notice. Each stored piece is masked on
  its own, so a key split between two pieces of a cut reply, or between two
  parts of a Codex message, is not recognized. The Responses API store is not
  covered, nor are hosted rooms that run outside the gateway
  (`dashboard.sessions: legacy`, an attach-only host or an old desktop backend).
- **Shorter Kanban output** (`0044`). `kanban_show` no longer returns the body
  and comments twice.

### Files, web cache and channels

- **Bounded storage** (`0027`). Old `web_extract` cache bodies and unused chat
  attachments are deleted after a retention period, so the state volume does
  not grow forever.
- **Read hint** (`0022`). After a truncated `read_file`, a refused re-read says
  which offset to continue from.
- **WhatsApp in a cluster** (`0023`). The WhatsApp bridge can listen beyond
  loopback when an environment variable allows it.
- **Bundled skills** (`0005`). The official Hermes skills describe this
  split runtime (pod plus terminal) instead of a single machine.
- **Test memory cap** (`0041`). One JavaScript test run cannot use all the RAM
  of a large workstation.

## Added around the core

None of this exists upstream. It lives in this repository's own directories.

| Area | What you get | Where |
|---|---|---|
| Kubernetes runtime | One Deployment: a state-preparation step, then gateway, dashboard, diagnostics and operations containers sharing one volume. NetworkPolicy, PVC and Service included | `deploy/kubernetes/`, `hermes_kubernetes/runtime/` |
| Images | Hermes image on AlmaLinux 10 x86-64-v2. MCP executor image on Alpine; the Codegraph executor uses AlmaLinux because it needs glibc | `containers/`, `dependencies/` |
| MCP executors | Optional pods that run MCP servers, reached over SSH, with routing by role | `deploy/kubernetes/executors/`, `hermes_kubernetes/executors/` |
| Private instances | A generator for your own private repository, which pins one distribution release, and a `hermes.py` command for it | `hermes_kubernetes/instances/`, `examples/instance/` |
| Sync with Git | Profile settings, skills and plugin sources are copied from the pod into your private repository, and edits there flow back. A timer on the terminal host runs it every minute | `hermes_kubernetes/state/`, `hermes_kubernetes/terminal/`, `systemd/` |
| Installer | Reads one `.env`, can create the terminal VM or LXC on Proxmox, writes Secrets and deploys | `hermes_kubernetes/installation/`, `deploy/ansible/` |
| Releases | Each release fixes the source commit and the image digests. Private repositories update through a PR | `hermes_kubernetes/releases/`, `.github/workflows/` |
| Backups | Optional encrypted backups of runtime state and workspace to Google Drive | `hermes_kubernetes/backup/` |
| Sandbox | A throwaway Hermes on the terminal host to try a plugin or config change | `hermes.py sandbox`, [operations/sandbox.md](operations/sandbox.md) |
| Self-management skill | Tells the agent how to operate its own installation | `skills/hermes-self-management/` |
| Desktop builds | The patched Desktop app for macOS arm64, Linux x64 and Windows x64, unsigned, attached to each release | `hermes_kubernetes/source/desktop.py`, `.github/workflows/desktop.yml` |

### How sync works, in short

The pod holds the live state. Your private repository holds the desired state.
Every minute the terminal host compares both sides and publishes stable
changes. Edits to different parts of a file are merged. When both sides changed
the same lines, sync stops and reports a conflict instead of picking one.
Secrets, databases and caches are never committed. Details:
[state and versioning](operations/versioning.md).

Example: you edit a skill in Desktop. About a minute later the edit is a commit
in your private repository. An edit made in the repository goes the other way,
into the pod.

## Bundled plugins

The image ships seven plugins under `/opt/hermes/plugins/`. They are present
but you choose which to enable, per profile. Most also install on a stock
Hermes; `vestigium` needs patch `0029`, so it works only in this image. Rules
and settings: [plugins/README.md](../plugins/README.md).

| Plugin | What it does |
|---|---|
| `aegis` | Guards the agent's behaviour: blocks edits to code it has not read, reminds it to check facts, flags "tests pass" claims made after code changed |
| `regula` | Applies a repository's own agent rules and permissions, and gates commit, push and PR creation on the pending ledger, and merge on review results |
| `concilium` | Runs other profiles as background agents, each in its own git worktree |
| `aedilis` | Keeps the terminal host's disk below a threshold by removing old build output and caches |
| `vigiles` | Stops processes and containers a command left running |
| `vestigium` | Lets the agent list, diff and restore `/rollback` checkpoints |
| `sequela` | Checks the coupling map in [architecture/couplings.md](architecture/couplings.md) against the code |

## Unchanged on purpose

Profiles, each with its own `.env`, work as upstream. Plugins, skills, MCP
servers and connectors are still managed through Hermes Desktop and its API.
Upstream licensing and attribution: [LICENSE](../LICENSE),
[NOTICE](../NOTICE).

## Before you update

- Read the release's `upstream.lock.json` to see which upstream version you
  get.
- Read `patches/series.json` at that tag to see which patches were added or
  dropped.
- Your private repository receives the update as a PR. Skill edits you made are
  merged three-way; a conflict stops the update before anything is replaced.
  See [updates](development/updates.md).
