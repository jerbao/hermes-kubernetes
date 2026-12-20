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
