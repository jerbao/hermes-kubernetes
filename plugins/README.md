# Plugins

Each `plugins/<name>/` is a Hermes plugin. The image bundles every one of them
under `/opt/hermes/plugins/<name>`; enable one with
the aegis tool `plugin_enable(name, profile)` (omitted `profile` means `default`). A plugin that does not depend on a distribution
patch also installs on a stock Hermes straight from this subdirectory:

```bash
hermes plugins install jerbao/Nyra-Agent#plugins/<name>
```

A plugin that needs a patch from `patches/` is image-only: say so in its
`description` and keep it out of external install instructions.

## Rules

- `plugin.yaml` sets `name` to the directory name and `requires_hermes` to the
  tested range. CI fails when the range excludes the release pinned in
  `upstream.lock.json`.
- Settings are environment variables only, named `<NAME>_*` (never `HERMES_*`),
  listed under `optional_env` with `name`, `description` and `default`. Read them
  with `fundamentum.config.setting`, which goes through the active profile's
  secret scope; `os.environ`/`os.getenv` in plugin code fails CI. Add a setting
  only when there is something to choose: what Hermes already knows, such as the
  terminal backend (local, docker, ssh, kubernetes), comes from Hermes' config
  through `fundamentum.terminal.for_task`.
- `fundamentum/` at the repository root is the single source for terminal
  access, the shell tokenizer and the remote probe. Each plugin carries its own
  copy in `plugins/<name>/fundamentum/` so an external install is
  self-contained; import it relatively (`from .fundamentum import shell`).
  Never edit a copy. After changing the source, run:

```bash
python3 -m hermes_kubernetes.checks.plugins --sync
```

`make validate` fails when a copy differs from the source or a manifest breaks a
rule. `make test` validates every plugin with `hermes plugins validate` and runs
its `tests/` against the pinned, patched Hermes checkout.

## regula

regula's owner-only state (the `trust.json`, `OFF` and `SHADOW` files in its folder under the Hermes home) changes only through `/regula`, approved by the user.

| Install | What holds |
| --- | --- |
| Hermes with patch 0042 | `write_file`/`patch` into the folder are refused by core file safety |
| any | the terminal guard reads the command (`cd`, variables, globs, `touch`/`mkdir`, `runtime exec`/`put`, `ssh`, `bash -c`) |
| any | `OFF`/`SHADOW` are pinned at the first read; a change made any other way is ignored and logged to the refusal log |
| messaging platform configured | `/regula trust\|revoke\|off\|shadow\|on` apply only after approval in the chat |
| local backend or `runtime exec`, no messaging | the agent's OS user can reach the gateway and answer a local prompt; see the warning below |

Confirm flow (`REGULA_CONFIRM=messaging`, the default): from a local session `/regula off` changes nothing and answers a 6-digit code valid for 10 minutes (8 open at most). `/regula confirm <code>` works only from a messaging chat, shows the exact action and applies it on `apply`. `REGULA_CONFIRM=local` asks in the session itself; any process of the same OS user can answer.

Warning, logged at startup and added to `/regula list` when the terminal backend is `local`, `KUBERNETES_SERVICE_HOST` is set or `REGULA_CONFIRM=local`: this install lets the agent's OS user reach the gateway, so approvals hold only through a messaging chat. An isolated terminal backend closes this (Hermes security guide, "Container Isolation").

Optional `gh` and `git` wrapper for the terminal host: the hook reads a command before the shell runs it, so it misses one held in a variable, a script or a subprocess. A command the hook cannot split as bash does (a carriage return inside a word, a here-document delimiter with a substitution, a line break or an escape inside quotes, a line break between `$` and its bracket) is refused as unreadable if it mentions `git commit`, `git push` or a PR command. One of these commands in a folder written with a variable or a substitution (`git -C $REPO push`, `cd "$(pwd)/x" && git commit`) is refused too: write the path out. So is one in a folder that does not exist yet (`cd wor* && git commit`, `git clone u x && cd x && git push`): write the path out, or create the folder in an earlier command. Both folder refusals hold in shadow mode too. The wrapper runs the same commit, push and PR checks when `gh` or `git` starts, with the arguments expanded and the real folder. It acts only when `HERMES_AGENT` is set. When a git shell alias or its arguments hold a `$1`, and the arguments hold the separate word `commit`, `hermes-commit` or `push`, the alias runs only if it is exactly `!git commit`, `!git push` or the installed `hermes-commit`. Run it again after updating the plugin, since it installs a copy; `REGULA_AGENT_DIR` and `REGULA_OWNERS` are saved from the environment of the install, and a later install without them keeps the saved values:

```sh
python3 plugins/regula/shim.py install <review status> <acceptance status>
rm ~/.local/bin/gh ~/.local/bin/git   # turn off
```

It complements the hook and is not a security barrier: a full path (`/usr/bin/git`), a replaced `PATH`, `env -i`, `git send-pack`, a mistyped command that `help.autocorrect` runs and a `git` started by git itself (`git rebase -x`, a hook file) skip it, and commit statuses are checked only by the hook. It refuses a `gh api graphql` query read from a pipe, since reading it would leave `gh` with nothing: pass the query as an argument or in a regular file. A push from a clone without files (bare) is checked on every branch and tag that no other one contains. What the remote already has is unknown there, so each shortcut needs its own open ledger line; a commit sent by SHA or from `refs/remotes` is not checked. It also refuses `gh pr revert`, which opens a PR whose commit and body it cannot read.
