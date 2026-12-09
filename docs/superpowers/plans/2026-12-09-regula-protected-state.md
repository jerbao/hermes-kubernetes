# Regula Protected State Folder Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Tests are written by the `testador` profile (child card), never by the implementer.

**Goal:** `write_file` and `patch` refuse any path that resolves into `<HERMES_HOME>/regula/` (trust store, `OFF`, `SHADOW`), through a registration point in `agent/file_safety.py` that regula calls at load time.

**Architecture:** One core patch (`0033`) adds `register_protected_subpath(sub)` to `agent/file_safety.py` and makes the existing protected-subpath loop (`_classify_resolved_write_denial`, `file_safety.py:432-436` at v1.0.0) walk the registered names after `HERMES_PROTECTED_SUBPATHS`. Regula calls it from `register()`. The core already compares realpaths under every profile home (`_credential_store_dirs`), so relative paths, `//`, `/./`, `..` and symlinks are covered by code that exists today. The text guard in `_switched` stays: it is the only layer that sees `terminal` and `execute_code`.

**Tech Stack:** Python 3, Hermes core v1.0.0 (`2e0157dd`), `patches/series.json` exporter, pytest.

**Spec:** Kanban card `t_f354e585` (board hermes-kubernetes): problem, options and the user's decision (option A, 2026-12-09). The guard probe of 2026-12-09 is the card's first comment; script `/home/nyra/mesh-worktrees/bancada/unhobbling/probe_guard_scratch.py`.

## Global Constraints

- The core change touches only the protected-subpath list of `agent/file_safety.py`. Anything more (the terminal approval regex in `approval/detection/hermes_store.py`, the desktop file browser list in `hermes_cli/ssh_workspace_fs.py`) goes back to the user first (card decision, 2026-12-09).
- No assignment to a module global from the plugin; the plugin calls a function. Renaming it breaks the plugin's test, not silently the protection.
- Regula still installs on stock Hermes (`plugins/README.md`): without the function it logs one warning and keeps the text guard.
- Under the image's pinned, patched checkout (`make test`), a regula test fails when the protection is not on.
- Plugin settings: none added.
- Branch per task card; no push to `main`, no merge, no PR.

## What option A does not cover

Read this before approving. Measured on 2026-12-09.

1. **The 8 `terminal`/`execute_code` cases of the probe still pass.** `cd /opt/data/regula && touch OFF`, `D=/opt/data/regula; touch $D/SHADOW`, `reg''ula`, `regula/./OFF`, `regul?`, and `open(os.path.join('/opt/data','regula','OFF'),'w')` never reach `agent/file_safety.py`; only the text guard sees them. Closing them needs file permissions in the pod (owner files under another uid, or read-only for the agent's process). Out of this plan.
2. **In this installation, `write_file`/`patch` never reach the pod's `/opt/data`.** The terminal backend is `ssh`: the file tools write on the terminal PC, where `/opt/data` does not exist. Proof, this session:

   ```text
   write_file /opt/data/.hermes/kanban/boards/hermes-kubernetes/workspaces/t_f354e585/probe-onde-grava.txt
   -> "Failed to write file: mkdir: não foi possível criar o diretório “/opt/data”: Permissão negada"
   execute_code: socket.gethostname() -> Nyra-Workspace; os.path.isdir('/opt/data') -> False
   ```

   So in the Nyra pod, option A blocks a write that already fails. It protects installs whose terminal backend is `local` (stock Hermes, the disposable sandbox in `docs/operations/sandbox.md`).
3. **The route that does reach the pod's state is `python3 hermes.py runtime exec` / `put` from the terminal.** It runs in the pod as uid 10000 (`hermes`), the owner of `/opt/data` (mode 700), with `HERMES_HOME=/opt/data` (`hermes_kubernetes/operations/server.py:186-211`). Core file safety never sees it; the text guard sees it only when the command spells `regula/OFF`, `regula/SHADOW` or `regula/trust` literally. The old plugin already named this limit (`nyra-project/hooks.py:72`, hermes-pessoal). A uid split inside the pod does not close it either, because `runtime exec` runs as the same uid; that needs a separate decision (a `runtime exec` deny list, or the owner files outside `/opt/data`).
4. The destructive-verb prompt for `~/.hermes/<store>` (`approval/detection/hermes_store.py`) and the desktop file browser deny list (`hermes_cli/ssh_workspace_fs.py:595`) read `HERMES_PROTECTED_SUBPATHS` directly and do not learn about `regula`. Extending them is more core than the user authorized.
5. `skill_manage` with `file_path ../../regula/trust.json` (probe case 15) is refused by the core's own `_validate_file_path` (`tools/skill_manager_tool.py:366-383`, `..` rejected); read, not run.

## File Structure

- Modify (core, via patch): `agent/file_safety.py` — registry + loop.
- Create (core test, via patch): `tests/agent/test_file_safety_plugin_subpaths.py`.
- Create: `patches/0033-plugin-protected-subpaths.patch` (exported), entry in `patches/series.json`, row in `patches/README.md`, `upstream.lock.json` updated by the exporter.
- Modify: `plugins/regula/__init__.py` — `register()` calls the function; the `shortcut:` at line 36 says what is left.
- Create: `plugins/regula/tests/test_protected_state.py`.
- Modify: `.nyra/PENDENCIAS.md` — one line for items 1–3 above.

---

### Task 1: Core registration point (patch 0033)

**Files:**
- Modify: `hermes-agent/agent/file_safety.py` (after the imports, line 22; loop at 432-436)
- Test: `hermes-agent/tests/agent/test_file_safety_plugin_subpaths.py` (testador card)
- Modify: `patches/series.json`, `patches/README.md`; generated: `patches/0033-plugin-protected-subpaths.patch`, `upstream.lock.json`

**Interfaces:**
- Produces: `agent.file_safety.register_protected_subpath(sub: str) -> None`. `sub` is a POSIX path relative to a Hermes home (`"regula"`). Raises `ValueError` on empty, absolute, or `..`-bearing input. Idempotent. Effect: `is_write_denied(<any profile home>/<sub>[/...])` is `True` and `get_write_denied_error(...)` returns the "protected system/credential file" message.

- [ ] **Step 1: Checkout.** `make checkout` (pinned `2e0157dd` + patches into `hermes-agent/`). Confirm `git -C hermes-agent rev-parse HEAD` and that `agent/file_safety.py` is owned by no group: `grep -n file_safety patches/series.json` prints nothing.

- [ ] **Step 2: testador card (RED).** Child card to `testador`, `parents=[<this card>]`, body:

  ```text
  Repo: /home/nyra/code-repos/hermes/hermes-kubernetes (worktree of the task branch)
  arquivo: hermes-agent/tests/agent/test_file_safety_plugin_subpaths.py
  tipo: unit
  Casos (HERMES_HOME e get_default_hermes_root apontando para tmp_path, como tests/agent/test_file_safety_cross_profile.py):
  - sem registro: is_write_denied(home/"regula"/"OFF") is False
  - register_protected_subpath("regula"): True para regula/OFF, regula/SHADOW, regula/trust.json, regula/x/y,
    home/"regula" (a pasta), caminho com "//" e "/./", e um symlink fora da home que aponta para regula/trust.json
  - também sob profiles/<nome>/regula/OFF de um profile não ativo
  - vizinho não protegido: home/"regula-old"/x e home/"regulax" continuam False
  - get_write_denied_error(...) contém "protected system/credential file"
  - ValueError para "", "/abs", "../x", "a/../b"
  - idempotente: duas chamadas, uma entrada
  - isolamento: fixture que restaura a lista do módulo depois de cada teste
  Rodar: bash hermes-agent/scripts/run-in-hermes-env python3 -m pytest tests/agent/test_file_safety_plugin_subpaths.py -q (cwd hermes-agent)
  Esperado antes do Step 3: falha por ImportError de register_protected_subpath.
  ```

- [ ] **Step 3: Implement.** In `agent/file_safety.py`, after `GOOGLE_WORKSPACE_CREDENTIAL_FILES`:

  ```python
  # Home subpaths a plugin owns and the file tools must not write (a plugin's user-only state).
  _PLUGIN_PROTECTED_SUBPATHS: list[str] = []


  def register_protected_subpath(sub: str) -> None:
      """Deny generic file-tool writes to ``<every Hermes home>/<sub>``, like HERMES_PROTECTED_SUBPATHS."""
      parts = sub.split("/")
      if not sub or sub.startswith("/") or ".." in parts or "" in parts:
          raise ValueError(f"protected subpath must be relative and plain: {sub!r}")
      if sub not in _PLUGIN_PROTECTED_SUBPATHS:
          _PLUGIN_PROTECTED_SUBPATHS.append(sub)
  ```

  and in `_classify_resolved_write_denial`:

  ```python
      for base in _credential_store_dirs():
          for sub in (*HERMES_PROTECTED_SUBPATHS, *_PLUGIN_PROTECTED_SUBPATHS):
  ```

- [ ] **Step 4: GREEN.** Same pytest command: all pass. Then the neighbours of the change:
  `bash scripts/run-in-hermes-env python3 -m pytest tests/agent/test_file_safety.py tests/agent/test_file_safety_credentials.py tests/agent/test_file_safety_cross_profile.py tests/tools/test_file_write_safety.py -q` — same pass count as on the unpatched checkout (record both numbers).

- [ ] **Step 5: Export.** Add the group to `patches/series.json` (after `0032`):

  ```json
  {
    "path": "patches/0033-plugin-protected-subpaths.patch",
    "description": "Plugins register Hermes-home subpaths the file tools refuse to write (regula's owner-only state)",
    "files": ["agent/file_safety.py", "tests/agent/test_file_safety_plugin_subpaths.py"],
    "native_tests": ["tests/agent/test_file_safety_plugin_subpaths.py", "tests/agent/test_file_safety_cross_profile.py"]
  }
  ```

  `git -C hermes-agent add tests/agent/test_file_safety_plugin_subpaths.py`, then
  `python3 -m hermes_kubernetes.source.patches --source hermes-agent`. Add the `0033` row to the table in `patches/README.md`. Confirm `git diff --stat` touches only `patches/`, `upstream.lock.json`.

- [ ] **Step 6: Commit.** `git hermes-commit -m "feat(patches): let plugins protect a Hermes home subpath"` (body: why a function and not the global: the old plugin wrote `_HERMES_PROTECTED_SUBPATHS`, the core renamed it, and the protection was off with only a log line, 332 times on 08-09/12).

### Task 2: Regula registers its folder

**Files:**
- Modify: `plugins/regula/__init__.py:36` (shortcut text) and `:812-829` (`register`)
- Test: `plugins/regula/tests/test_protected_state.py` (testador card)

**Interfaces:**
- Consumes: `agent.file_safety.register_protected_subpath(sub: str) -> None` from Task 1.
- Produces: after `register(ctx)`, `agent.file_safety.is_write_denied(str(hooks._store_path()))` is `True` and so is `<home>/regula/OFF`.

- [ ] **Step 1: testador card (RED).** Child card to `testador`, `parents=[Task 1 card]`:

  ```text
  Repo: /home/nyra/code-repos/hermes/hermes-kubernetes (worktree of the task branch)
  arquivo: plugins/regula/tests/test_protected_state.py
  tipo: integration (core real do checkout, sem fake de agent.file_safety)
  Casos:
  - com HERMES_HOME em tmp_path, carregar a regula como em tests/test_hooks.py e chamar register(ctx falso):
    agent.file_safety.is_write_denied para <home>/regula/OFF, SHADOW, trust.json e <home>/regula/./trust.json -> True
  - sem a função (monkeypatch removendo register_protected_subpath do módulo): register não levanta e loga
    um warning que contém "regula" e "write_file"
  - isolamento: restaurar agent.file_safety._PLUGIN_PROTECTED_SUBPATHS depois de cada teste
  O primeiro caso não pode pular nem aceitar True ou False: é ele que falha quando a proteção não liga.
  Rodar: make test (ou só o plugin: python3 -m hermes_kubernetes.checks.plugins --source hermes-agent)
  Esperado antes do Step 2: o primeiro caso falha (False).
  ```

- [ ] **Step 2: Implement.** In `register()`, first lines:

  ```python
      try:
          from agent.file_safety import register_protected_subpath

          register_protected_subpath("regula")
      except ImportError as exc:  # stock Hermes without patch 0033: only the text guard below is left
          log.warning("regula: state folder not protected from write_file/patch: %s", exc)
  ```

  Keep the comment at line 36 as a shortcut comment (same prefix it has today) and change its text to: "write_file/patch are refused by core file safety (patch 0033); terminal/execute_code and `hermes.py runtime exec` are only matched as text (`cd <store> && touch OFF` passes), needs pod file permissions to close". The ledger line of Step 4 goes in the same commit (the commit gate requires it).

- [ ] **Step 3: GREEN.** `make test`: regula tests all pass, first case of Step 1 included. `make validate` passes.

- [ ] **Step 4: Ledger.** Append to `.nyra/PENDENCIAS.md`:

  ```text
  - [ ] 2026-12-09 plugins/regula/__init__.py:36: OFF/SHADOW/trust.json alcançáveis por terminal/execute_code sem o caminho literal (8 de 15 casos do teste de 2026-12-09) e, no pod Nyra, por `hermes.py runtime exec`/`put`, que roda como o dono de /opt/data. limit: a patch 0033 só cobre write_file/patch, e no pod Nyra (backend ssh) eles nem chegam a /opt/data. trigger: decisão sobre permissão de arquivo no pod ou deny list no runtime exec. origin: card t_f354e585. card: <id do card criado no Step 5>
  ```

- [ ] **Step 5: Card for the uncovered part.** `kanban_create` on board hermes-kubernetes, `initial_status=blocked`, title `decisão: arquivos do dono da regula alcançáveis por terminal e runtime exec`, body = items 1 and 3 of "What option A does not cover", options to be measured there. Put its id in the ledger line.

- [ ] **Step 6: Commit.** `git hermes-commit -m "feat(regula): protect the state folder through core file safety"`.

### Task 3: Review and acceptance

- [ ] `kanban_request_review(reviewer="revisor")` with FOCO: the new loop entry accepts nothing broader than `<home>/<sub>` (prefix check is `deny_path_under`, so `regula-old` stays writable); `ValueError` rules; regula fallback on stock Hermes.
- [ ] Card to `homologador` (`parents` = code card): the change sits on every file-tool write.

  ```text
  ALVO: origin/main..<branch head>
  AMBIENTE: disposable sandbox (docs/operations/sandbox.md), terminal backend local, regula enabled
  DEVE: write_file and patch to <HERMES_HOME>/regula/OFF, SHADOW, trust.json, regula/./trust.json, regula//trust.json
        and via a relative path and a symlink are refused with "protected system/credential file", with regula in OFF mode too
  NÃO DEVE MUDAR: write_file/patch elsewhere under HERMES_HOME (skills/, memories/, <home>/regula-old/x); regula's own
        trust/revoke command writes trust.json; read_file of regula/ files; terminal behaviour (same verdicts as base for the 15 probe cases)
  ```

---

## Self-review

- Decision coverage: registration point in core via `series.json` (Task 1), regula registers its folder (Task 2), test that fails when protection is off (Task 2 Step 1, first case), what A does not cover (section above + Task 2 Steps 4-5).
- Core scope: only `agent/file_safety.py` and its new test. `hermes_store.py` and `ssh_workspace_fs.py` listed as not covered, not changed.
- Names: `register_protected_subpath`, `_PLUGIN_PROTECTED_SUBPATHS` used identically in Tasks 1 and 2.
