# Disposable sandbox

`hermes.py sandbox` starts a throwaway Hermes container on the terminal host to
test a plugin, config or skill change before merging it. It uses the image
digest from `platform.lock.json`, a profile from `customizations/<profile>/`,
and the real SSH terminal backend. Scenario files drive tool calls through
`model_tools.handle_function_call`, the path the agent uses, so `pre_tool_call`
plugin hooks fire. No model is called and no gateway, dashboard or MCP executor runs.

```bash
python3 hermes.py sandbox up --profile default \
  --plugin nyra-project=/path/to/worktree/customizations/default/plugins/nyra-project
python3 hermes.py sandbox run scenario.yaml
python3 hermes.py sandbox down
```

`up` prints a sandbox id. `run` and `down` use the only existing sandbox and
need `--id` when there are several.

## `up`

- `--registry HOST/PROJECT` replaces the registry prefix of the locked image
  and keeps the digest, so a mirror serves the same bytes. A missing image is pulled.
- `home/` (the container's `HERMES_HOME`) receives the profile's plugins,
  skills, `config.json`, `features.json`, `installations.json` and persona files.
  `.env` files are never copied: the sandbox holds no credentials.
- Each `--plugin NAME=DIR` replaces `plugins/NAME` with a copy of `DIR` and
  enables `NAME` even when the profile config disables it, so base and head of
  a plugin can be compared with two sandboxes.
- The terminal backend is forced to `ssh` to `host.docker.internal` as the
  current user, with `cwd` set to the sandbox `work/` folder.
- A fresh ed25519 key is generated per sandbox. Its public half is appended to
  `~/.ssh/authorized_keys` restricted with `from="<docker bridge subnet>"` and
  tagged `hermes-sandbox:<id>`. Your own keys and the production key are never mounted.
- The container runs `sleep infinity` as uid 10000; mounts carry `:z` for SELinux.
- Files live under `<root>/.local/sandbox/sandbox-<id>/`. `up` first removes
  leftovers whose container is gone.

## `run`

```yaml
steps:
  - terminal: {command: "mkdir -p gone && cd gone"}
  - shell_host: "rm -rf {work}/gone"
  - terminal: {command: "pwd"}
    expect: {not_contains: "exit code 126"}
  - read_file: {path: "{work}/README.md"}
    expect: {contains: "hello"}
```

Steps are `terminal`, `read_file` (run in the container, sharing one session)
or `shell_host` (runs on the host to simulate outside actions). `{work}` expands
to the sandbox work folder. `expect` accepts `contains`, `not_contains` and
`exit_code`. The output is one line per step; the exit code is 0 only when every
expectation passes.

## `down`

Removes the container, the tagged `authorized_keys` line and the workspace.
Running it again is harmless.
