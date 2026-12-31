# 001: Gates refuse what they cannot read

**Status:** accepted, 2026-12-30

## Context

The `aegis` and `regula` gates read a shell command before the shell runs it. Several fixes listed
the dangerous spellings one by one, and each review found another one that passed: a `cd` inside
`eval`, an alias, a `mapfile` callback, `${ cmd; }`, an option missing from a launcher list.

What held was the opposite rule, already used in parts of both plugins: `e34e764` (a launcher before
a publishing `gh`), `9c086b6` (a recursive delete with an unknown target), `9fa7e0e` and `21cf5a5`
(text the reader cannot split as bash does), `bf06901` (a folder only the shell knows).

## Decision

1. A gate lists what is known to be safe. It does not list what is known to be dangerous.
2. When a gate cannot tell what a command does to something it protects, it refuses or asks.
3. The refusal is narrow: it needs a sign that the protected thing is involved (a write, a commit, a
   push, the name of the state folder). A command that only reads is not refused.
4. The message says which form is accepted, so the next attempt can pass.
5. A new spelling that passes is a reason to narrow what is accepted, not to add it to a list.

First use: when the session's folder was deleted, `aegis` refuses every write it sees in a terminal
command or in `execute_code`, even with an explicit `workdir` or a full path, until a lone `cd` moves
the session to a folder that exists. In the same case, on the local terminal, `regula` accepts only
that lone `cd` to a full path: every other command, file tool call, `execute_code` and input to a
running process is refused, reads and full paths included, because each tool falls back to a different
folder and the project rules would be read from another one. A relative `terminal.cwd` counts as a
deleted folder until a `cd` records a full path.

Second use: a session without a recorded folder, on a local terminal that another session moved. Hermes
starts a relative `workdir` from where the terminal stands, so `aegis` refuses a write that uses one, and
`regula` refuses any command that uses one and a relative path in `search_files`. A full path passes.

## Consequences

- Some harmless commands are refused and need one more step, such as `rm /full/path/a.txt` with the
  session's folder deleted.
- Reading a command is still best effort. These gates prevent mistakes and are not a security
  boundary against a hostile command.
- Existing gates are not all compliant. `fundamentum/shell.py` and `plugins/regula/gate.py` are
  separate readers with their own lists. Auditing and unifying them is separate work.
