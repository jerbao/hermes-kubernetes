# Acceptance in this repository (hermes-kubernetes)

Read by the acceptance bot in addition to the fixed scenarios of its own persona.

gate: hermes_kubernetes/** plugins/** fundamentum/** containers/** dependencies/** deploy/** config/** patches/** systemd/** scripts/** examples/instance/** project-files.json pyproject.toml Makefile upstream.lock.json

## Running without production

- Tool calls and `pre_tool_call` hooks: the disposable sandbox in `docs/operations/sandbox.md`. It calls no model and
  runs no gateway, so it cannot run a bot turn.
- Turns of a real Hermes: `test_hermes_load` and `test_e2e_real_hermes` in `plugins/concilium/tests` load the real
  Hermes and run `hermes chat` turns against its loopback model server (`tests/fakes/fake_llm_provider.py` in the
  Hermes checkout). They cost nothing and use no credential. Run them with `-rs` and confirm none was skipped.
- Compare base and head in two worktrees with the same script, inside one disposable folder that also holds `TMPDIR`.

## Scenarios per plugin

- concilium: the first-turn protocol and the body of the messages a bot reads, with and without a budget; the
  `agent_*` tools and hooks that `PluginManager().discover_and_load()` registers; the 16000-character limit of
  `agent_send`.
