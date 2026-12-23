# Disposable Hermes sandbox

**Status:** implemented; operator reference in `docs/operations/sandbox.md`.

## Problem

Validating a plugin, config or skill change today means switching the
production plugin to SHADOW or copying code into the live pod. Both edit the
pod by hand and race with state sync. Plugin tests use fake environments and
miss behavior that only appears with the real SSH terminal backend.

## Goal

One command brings up a throwaway Hermes on the terminal host. It uses the
same image digest as production and a chosen profile. Any plugin directory
can replace the installed one, so base and head can be compared. Scenario
files then drive real tool calls through the native dispatcher, with no model
calls.

## Commands

```bash
python3 hermes.py sandbox up --profile default \
  --plugin nyra-project=/path/to/worktree/customizations/default/plugins/nyra-project
python3 hermes.py sandbox run .nyra/cenarios/nyra-project/pasta-apagada.yaml
python3 hermes.py sandbox down
```

`up` prints a sandbox id. `run` and `down` default to the only running
sandbox and take `--id` when more than one exists.

## Layout

| Path | Role |
|---|---|
| `hermes_kubernetes/sandbox/instance.py` | `up` / `down`: workspace, key, container |
| `hermes_kubernetes/sandbox/scenario.py` | parse a scenario, run steps, check expectations |
| `hermes_kubernetes/instances/cli.py` | `sandbox` subcommand wiring only |
| `tests/sandbox/` | unit tests for both modules |
| `docs/operations/sandbox.md` | operator reference |

## `up`

1. Image: the `hermes` digest from the instance `platform.lock.json`.
   `--registry` swaps the registry prefix and keeps the digest, so a private
   mirror (for example Harbor) serves the same bytes. Missing image: `docker pull`.
2. Workspace `<root>/sandbox-<id>/` with `home/` (HERMES_HOME) and `work/`
   (terminal cwd). `<root>` defaults to the instance scratch directory.
3. `home/` receives `customizations/<profile>/` the same way state sync
   materializes it in the pod. Profile `.env` files are not copied.
4. Each `--plugin name=dir` replaces `home/plugins/<name>` with a copy of `dir`.
5. Terminal config: backend `ssh`, host reachable from the container
   (`host.docker.internal` with `--add-host=host.docker.internal:host-gateway`,
   measured to reach sshd), the current user, cwd `work/`.
6. Key: a fresh ed25519 pair per sandbox. The public key is appended to
   `~/.ssh/authorized_keys` with `from="<docker bridge subnet>"` and a marker
   comment holding the sandbox id. The production pod key is never mounted.
7. `docker run -d` with `--entrypoint sleep infinity`, `HERMES_HOME` mounted
   with `:z`, uid 10000 as in the image. No gateway or dashboard runs.

## `run`

A scenario is YAML:

```yaml
passos:
  - terminal: {command: "mkdir -p sumiu && cd sumiu"}
  - shell_host: "rm -rf {work}/sumiu"
  - terminal: {command: "pwd"}
    espera: {nao_contem: "exit code 126"}
  - read_file: {path: "README.md"}
    espera: {nao_contem: "exit code 126"}
  - terminal: {command: "mkdir -p {work}/sumiu"}
    espera: {exit_code: 0}
```

Tool steps run inside the container through `model_tools.handle_function_call`,
the path the agent uses, so `pre_tool_call` plugin hooks fire. All steps of one
scenario share a single session, which keeps terminal state between steps. `shell_host` runs on the
terminal host to simulate outside actions. Output: one line per step with
pass/fail and the tool result. Exit code 0 only when every expectation passes.

## `down`

Removes the container, the `authorized_keys` line with this sandbox id, and the
workspace. `down` is idempotent. `up` first removes sandboxes whose container
no longer exists.

## Out of scope

Gateway, dashboard, messaging platforms, MCP executors, model calls.

## Measured on 2026-12-07 (image `c97402b0…`, Fedora host with SELinux enforcing)

- `handle_function_call` works from `python` inside the image with an empty
  `HERMES_HOME`, without the entrypoint bootstrap: `read_file` and `terminal`
  (local backend) returned results, and built-in plugins loaded.
- Bind mounts need the `:z` label under SELinux; without it the container gets
  `Permission denied`.
- The container reaches the host sshd at `host.docker.internal` with
  `--add-host=host.docker.internal:host-gateway`.

## Open checks before implementation

- Confirm a profile from `customizations/<profile>/` loads without its `.env`,
  with the replaced plugin active and the `ssh` terminal backend.
