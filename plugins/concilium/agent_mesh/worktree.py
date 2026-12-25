"""Per-agent git worktrees on the terminal host (the LXC), driven through the main profile's terminal.

``hermes chat --worktree`` creates the tree beside the local process (the pod), not where the
SSH-backed tools work, so the plugin creates it on the terminal host itself. The tree starts from the
checkout's current state, uncommitted and untracked files included, recorded as a base commit on the
agent's branch; review and integration compare against that base, so they carry only the agent's work.
"""

from __future__ import annotations

import shlex
from typing import Any

DIFF_CHARS = 30000
SNAPSHOT_SUBJECT = "mesh: uncommitted state of the checkout at spawn"
BRANCH_KEEP_DAYS = 30
# Run on every spawn into a repo: a mesh/ branch goes when it holds nothing but the spawn snapshot (no agent
# work), or when its last commit is older than BRANCH_KEEP_DAYS (work nobody took). git refuses -D on a branch
# checked out in a worktree, so live agents keep theirs.
_PRUNE_BRANCHES = (
    "now=$(date +%s)\n"
    "git -C \"$repo\" for-each-ref --format='%(refname:short) %(committerdate:unix)' refs/heads/mesh/ |\n"
    "while read -r b t; do\n"
    '  own=$(git -C "$repo" log --format=%s "$b" --not --exclude=\'mesh/*\' --branches --remotes '
    f"| grep -vxF {shlex.quote(SNAPSHOT_SUBJECT)} | grep -c . || true)\n"
    f'  if [ "$own" = 0 ] || [ $(( (now - t) / 86400 )) -ge {BRANCH_KEEP_DAYS} ]; then\n'
    '    git -C "$repo" branch -D "$b" >/dev/null 2>&1 || true\n'
    "  fi\n"
    "done\n"
)


def _q(value: str) -> str:
    return shlex.quote(value)


def create(
    host: Any,
    *,
    task_id: str | None,
    repo: str,
    root: str,
    team: str,
    agent_id: str,
    timeout: int = 600,
) -> dict[str, Any]:
    branch = f"mesh/{team}/{agent_id}"
    root_expr = root.replace("~", "$HOME", 1) if root.startswith("~") else _q(root)
    script = (
        "set -e\n"
        f"repo=$(git -C {_q(repo)} rev-parse --show-toplevel)\n"
        'head=$(git -C "$repo" rev-parse HEAD)\n'
        f"{_PRUNE_BRANCHES}"
        f"dest={root_expr}/{_q(team)}/{_q(agent_id)}\n"
        'mkdir -p "$(dirname "$dest")"\n'
        f'git -C "$repo" worktree add -q -b {_q(branch)} "$dest" "$head"\n'
        "patch=$(mktemp)\ntrap 'rm -f \"$patch\"' EXIT\n"
        'git -C "$repo" diff HEAD --binary > "$patch"\n'
        'if [ -s "$patch" ]; then git -C "$dest" apply --index "$patch"; fi\n'
        '(cd "$repo" && git ls-files -o --exclude-standard -z | tar --null -T - -cf -) '
        '| (cd "$dest" && tar -xf -)\n'
        'git -C "$dest" add -A\n'
        'if ! git -C "$dest" diff --cached --quiet HEAD; then\n'
        '  git -C "$dest" -c user.name=agent-mesh -c user.email=agent-mesh@localhost '
        f"commit -qm {_q(SNAPSHOT_SUBJECT)}\n"
        "fi\n"
        'base=$(git -C "$dest" rev-parse HEAD)\n'
        'printf \'MESH\\t%s\\t%s\\t%s\\n\' "$repo" "$base" "$(cd "$dest" && pwd)"\n'
    )
    # Checking a repo out is one create/write per file, so on network storage it can take minutes.
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=timeout)
    line = next((ln for ln in result["output"].splitlines() if ln.startswith("MESH\t")), "")
    parts = line.split("\t")
    if result["exit_code"] != 0 or len(parts) != 4:
        return {
            "error": f"could not create a worktree for {repo}: {result['output'].strip()[-800:]}"
        }
    return {
        "repo": parts[1],
        "base": parts[2],
        "path": parts[3],
        "branch": branch,
        "integrated": False,
    }


def diff(host: Any, *, task_id: str | None, worktree: dict[str, Any]) -> dict[str, Any]:
    wt, base = _q(worktree["path"]), _q(worktree["base"])
    script = (
        f"set -e\ngit -C {wt} add -A\ngit -C {wt} diff --cached --stat {base}\n"
        f"echo ---\ngit -C {wt} diff --cached {base}"
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id)
    output = result["output"]
    truncated = len(output) > DIFF_CHARS
    return {"exit_code": result["exit_code"], "diff": output[:DIFF_CHARS], "truncated": truncated}


def apply(host: Any, *, task_id: str | None, worktree: dict[str, Any]) -> dict[str, Any]:
    wt, repo, base = _q(worktree["path"]), _q(worktree["repo"]), _q(worktree["base"])
    script = (
        "set -e\n"
        "patch=$(mktemp)\ntrap 'rm -f \"$patch\"' EXIT\n"
        f"git -C {wt} add -A\n"
        f'git -C {wt} diff --cached --binary {base} > "$patch"\n'
        "if [ ! -s \"$patch\" ]; then echo 'MESH empty'; exit 0; fi\n"
        # --3way needs the file and the index to match; the base snapshot already holds the checkout's
        # unstaged and untracked edits, so with those the patch goes to the working tree alone
        f"dirty=$(git -C {wt} diff --cached --name-only --no-renames -z {base} "
        f"| xargs -0 git --literal-pathspecs -C {repo} ls-files -m -o --)\n"
        'if [ -n "$dirty" ]; then three=; else three=--3way; fi\n'
        f'git -C {repo} apply $three "$patch"\n'
        f"git -C {repo} status --short\n"
        "echo 'MESH applied'\n"
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id)
    output = result["output"].strip()
    if result["exit_code"] != 0:
        return {"status": "conflict", "output": output[-DIFF_CHARS:]}
    return {
        "status": "empty" if "MESH empty" in output else "applied",
        "output": output[-DIFF_CHARS:],
    }


def remove(
    host: Any, *, task_id: str | None, worktree: dict[str, Any], agent_id: str
) -> dict[str, Any]:
    """Remove the worktree. Work not integrated yet (edits, or commits the bot made anyway) is committed to
    the agent's branch, which is kept; otherwise the branch goes too. Files ignored by git are not work:
    they are deleted with the folder."""
    wt, repo, branch, base = (
        _q(worktree["path"]),
        _q(worktree["repo"]),
        _q(worktree["branch"]),
        _q(worktree["base"]),
    )
    integrated = bool(worktree.get("integrated"))
    subject = _q("mesh: unintegrated work of " + agent_id)
    # Every try decides from the disk and the branch: a try can be cut short or run twice, and the folder
    # can change in between, so a mark stored by an earlier try is not proof that the work is safe.
    helpers = (
        'fail() { echo "MESH $1"; exit 1; }\n'
        # two removals at once: one would commit the folder the other is halfway through deleting
        f"if gitdir=$(git -C {repo} rev-parse --path-format=absolute --git-common-dir 2>/dev/null) "
        "&& command -v flock >/dev/null; then\n"
        "  exec 9>\"$gitdir/mesh-remove.lock\" && flock -w 300 9 || fail 'another removal is running'\nfi\n"
        # git add stores a nested repository as a bare pointer, without its files
        "nested() {\n"
        "  \"$@\" -c core.quotePath=false ls-files -s | sed -n 's/^160000 [^\\t]*\\t//p' |\n"
        f'  while read -r p; do if [ -e {wt}/"$p"/.git ]; then echo "$p"; fi; done\n'
        "}\n"
        "tgit() {\n"
        f'  GIT_INDEX_FILE="$tmp/index" git -C {wt} --git-dir="$common" --work-tree={wt} '
        '-c core.sparseCheckout=false "$@"\n'
        "}\n"
        # for a half-deleted folder: every file left in it must already be on the branch
        "check_saved() {\n"
        "  tmp=$(mktemp -d) || fail 'no temporary folder'\n"
        '  trap \'rm -f "$tmp/index"; rmdir "$tmp"\' EXIT\n'
        f"  common=$(git -C {repo} rev-parse --path-format=absolute --git-common-dir) || "
        "fail 'origin repository is gone and the work is not saved'\n"
        f"  ref=$(git -C {repo} rev-parse -q --verify refs/heads/{branch}) || ref={base}\n"
        # a .gitignore already deleted still applies: git reads it from the index when marked skip-worktree
        "  tgit read-tree \"$ref\" && tgit ls-files -d -z -- '*.gitignore' | "
        "tgit update-index -z --skip-worktree --stdin && tgit add -A --sparse || "
        "fail 'could not compare the folder with the branch'\n"
        "  left=$(tgit diff --cached --name-only --diff-filter=d \"$ref\" -- . ':!.codegraph') || "
        "fail 'could not compare the folder with the branch'\n"
        '  left="$left$(nested tgit)"\n'
        '  if [ -n "$left" ]; then fail "files not on the branch: $left"; fi\n'
        "}\n"
    )
    save = (
        ""
        if integrated
        # without its .git the folder can resolve to a repository around it; and once the work is
        # committed, missing files are a delete cut short, not work to commit
        else (
            f'if [ "$(git -C {wt} rev-parse --show-toplevel 2>/dev/null)" = "$(cd {wt} && pwd -P)" ] '
            f'&& [ "$(git -C {wt} log -1 --format=%s)" != {subject} ]; then\n'
            # without --sparse, git refuses files outside a sparse checkout and they would be deleted unsaved
            f"git -C {wt} add -A --sparse || fail 'add failed'\n"
            f'n=$(nested git -C {wt}); if [ -n "$n" ]; then fail "nested repository: $n"; fi\n'
            f"if ! git -C {wt} diff --cached --quiet HEAD; then\n"
            f"  git -C {wt} -c user.name=agent-mesh -c user.email=agent-mesh@localhost commit -q --no-verify "
            f"-m {subject} || fail 'commit failed'\n"
            "fi\n"
            f'if [ -z "$(git -C {wt} for-each-ref --count=1 --contains HEAD refs/heads)" ]; then\n'
            "  fail 'HEAD is on no branch'\nfi\n"
            "else check_saved; fi\n"
        )
    )
    drop = (
        "true"
        if integrated
        else f'[ "$(git -C {repo} rev-list --count {base}..refs/heads/{branch})" = 0 ]'
    )
    # a CodeGraph watcher may recreate .codegraph/ in the folder right after the removal
    finish = (
        f"git -C {repo} worktree prune\nkept=0\n"
        f"if git -C {repo} show-ref -q --verify refs/heads/{branch}; then\n"
        f"  if {drop}; then git -C {repo} branch -D {branch} >/dev/null 2>&1 || true; else kept=1; fi\nfi\n"
        'echo "MESH kept=$kept"\n'
        f"if [ -d {wt} ] && [ \"$(ls -A {wt})\" != .codegraph ]; then echo 'MESH folder left'; fi\n"
    )
    script = (
        f"{helpers}if [ -d {wt} ]; then\n"
        # asked from the repository, which still knows about the lock when the folder lost its .git
        f'if git -C {repo} worktree list --porcelain | grep -xF -A3 "worktree $(cd {wt} && pwd -P)" '
        "| grep -q '^locked'; then fail 'worktree is locked'; fi\n"
        f"{save}git -C {repo} worktree remove --force {wt}\nfi\n{finish}"
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=600)
    output = result["output"]
    if result["exit_code"] == 0 and "MESH folder left" in output:
        # A separate call, so a command guard that refuses `rm -rf` does not also refuse the normal removal.
        script = f"{helpers}{'' if integrated else 'check_saved'}\nrm -rf -- {wt}\n{finish}"
        result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=600)
        output = f"{output.strip()}\n{result['output']}"
    return {
        "ok": result["exit_code"] == 0 and "MESH folder left" not in result["output"],
        "branch_kept": "MESH kept=1" in output,
        "output": output.strip()[-800:] or f"exit code {result['exit_code']}",
    }
