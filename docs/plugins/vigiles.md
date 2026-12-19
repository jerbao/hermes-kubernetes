# vigiles

Ends what each agent command leaves running. It exists because of the
2026-12-12 incident: `node unwrap.cjs | head -2` kept one core at 99% for 29 h
after the command returned. Hermes kills the command's process group only on
timeout (`exec_group_kill_script`), not when a command ends normally, and never
kills a process that left the group.

## Mode

`VIGILES_MODE` (profile env):

| Mode | Effect |
|---|---|
| `off` | nothing is wrapped |
| `shadow` (default) | commands and cells run in their scope; the result says what *would* be stopped; nothing is stopped and no deadline is set |
| `on` | stops leftovers, enforces deadlines, removes containers |

## How

All of it goes through `tool_execution` middleware. There is no patch to the core.

- **terminal, foreground**: the command gets the prefix `. <home>/v.sh <unit> <deadline> <mode> fg && `.
  The shell that Hermes already runs joins a transient systemd user scope
  `hx-<session>-<n>.scope` through D-Bus (`StartTransientUnit`, `PIDs=[$BASHPID]`: on ssh the core runs the command
  in a subshell, which is the one that must join),
  so cwd, environment and the core's wrapper are unchanged. At exit, a trap
  sends TERM and then KILL to whatever is still in the scope and writes
  `vigiles: stopped at the end of the command: pid:comm …` to stderr. The scope
  also gets `RuntimeMaxSec = timeout + 60 s`, so a command that outlives the
  core's own timeout kill is still stopped.
- **terminal, background** (`background=true`, a lone trailing `&`, or a
  foreground timeout above the cap): same scope (`hx-bg-…`) with no trap. The
  job keeps running after the call and stops at `RuntimeMaxSec`, which is 24 h
  by default. To ask for longer, start the command with
  `VIGILES_MAX_SEC=<seconds> `. The job stays a child of the core, so
  `process_manage`, poll and completion notices still work.
- **execute_code**: the kernel lives for the whole session, so the unit of
  cleanup is the cell. A line injected at the top of each cell puts the kernel
  in `hx-k-<pid>.scope` (`Delegate=yes`) and moves it into a child cgroup
  `hx-c-<id>`. Everything the cell starts lands there. When the cell returns,
  `cell-end` moves the kernel back to its scope and empties the cell group
  with `cgroup.kill`. Kernel shutdown at the end of the session stays with
  the core.
- **docker**: containers are children of `dockerd`, not of the command. A
  `docker` shim at the front of `PATH` adds `--label vigiles.unit=<unit>` to
  `run`, `create` and `container run|create`. In a terminal command, the first
  container starts `<unit>-docker.service` (`BindsTo=<unit>.scope`), and its
  `ExecStop` removes the labelled containers when the scope ends, whether at
  the end of the command, at the deadline, or on stop. In a cell, `cell-end`
  removes them. Containers without the label (`krosm-*`, `hermes-sandbox-*`)
  are never touched.
- **docker compose** (`up`, `run`, `create`): the shim resolves the project
  name with `compose config`. Only a project that had **no** container before
  the command is marked, and its containers and networks are removed with the
  unit. A stack that already existed is never taken down.

`host/` is shipped to the terminal host on first use and unpacked under
`$XDG_RUNTIME_DIR/vigiles/<version>/`. Without a systemd user bus there (no
`busctl --user`), commands run unwrapped and a warning is logged.

## Order with aegis

Middleware runs in plugin load order, which is alphabetical: aegis on the
outside, vigiles inside. The aegis wait loop sends only its first check
through `next_call`, so later checks are not wrapped again. In `execute_code`,
vigiles' line comes before aegis' spawn hook, so the `busctl` call it makes is
not gated.

## Cost

Measured on the terminal PC (2026-12-13): a foreground command with the prefix
takes 20–28 ms, against 2 ms for bare `bash -c true`. Stopping a leftover
costs about 110 ms more, because of the TERM wait. A cell costs 75 ms. The
first `docker run` in a unit adds the companion unit, about 50 ms.

## Limits

- In `on`, a foreground `docker run -d` or `docker compose up -d` is removed
  when that command ends, because that is what the command left running. A
  stack meant to outlive the command must run with `background=true`, where
  it lives until the deadline.
- Remote backends: vigiles needs systemd on the terminal host and acts only
  there. Over ssh this is the host the commands run on. A Docker or Kubernetes
  *terminal backend* (commands inside a container) has no user bus, so it runs
  unwrapped.
- A process that leaves the user's systemd tree on purpose (`systemd-run`
  without `--scope`, `sudo`, ssh to another host) is out of reach.
- A cell that uses `os.fork()` without exec stays in the cell group and is
  stopped with it; a kernel thread that outlives the cell is not a process and
  is not affected.
