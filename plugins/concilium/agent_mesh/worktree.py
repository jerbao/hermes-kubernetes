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
    the agent's branch, which is kept; otherwise the branch goes too."""
    wt, repo, branch, base = (
        _q(worktree["path"]),
        _q(worktree["repo"]),
        _q(worktree["branch"]),
        _q(worktree["base"]),
    )
    # an earlier try committed the work, then stopped halfway through the delete with .git already gone
    saved = f"[ ! -e {wt}/.git ]" if worktree.get("saved") else "false"
    keep = (
        ""
        if worktree.get("integrated")
        else (
            f"if {saved}; then kept={'1' if worktree.get('branch_kept') else ''}; else\n"
            # without --sparse, git refuses files outside a sparse checkout and they would be deleted unsaved
            f"git -C {wt} add -A --sparse || {{ echo 'MESH add failed'; exit 1; }}\n"
            f"if ! git -C {wt} diff --cached --quiet HEAD; then\n"
            f"  git -C {wt} -c user.name=agent-mesh -c user.email=agent-mesh@localhost commit -q --no-verify -m "
            f"{_q('mesh: unintegrated work of ' + agent_id)} || {{ echo 'MESH commit failed'; exit 1; }}\n"
            "fi\n"
            f'if [ "$(git -C {wt} rev-list --count {base}..HEAD)" != 0 ]; then kept=1; fi\nfi\n'
        )
    )
    # a CodeGraph watcher may recreate .codegraph/ in the folder right after the removal
    finish = (
        f"git -C {repo} worktree prune\n"
        f'if [ -z "$kept" ]; then git -C {repo} branch -D {branch} >/dev/null 2>&1 || true; fi\n'
        'echo "MESH kept=${kept:-0}"\n'
        f'if [ -d {wt} ] && [ -n "$(find {wt} -mindepth 1 -maxdepth 1 ! -name .codegraph)" ]; then\n'
        "  echo 'MESH folder left'\nfi\n"
    )
    script = (
        f"kept=\nif [ -d {wt} ]; then\n"
        f'if [ -e "$(git -C {wt} rev-parse --absolute-git-dir 2>/dev/null)/locked" ]; then\n'
        "  echo 'MESH worktree is locked'; exit 1\nfi\n"
        f"{keep}git -C {repo} worktree remove --force {wt}\nfi\n{finish}"
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=600)
    output = result["output"]
    saved = result["exit_code"] == 0
    branch_kept = "MESH kept=1" in output
    if result["exit_code"] == 0 and "MESH folder left" in output:
        # Reached only with the work integrated or committed. A separate call, so a command guard that
        # refuses `rm -rf` does not also refuse the normal removal.
        script = f"kept={'1' if branch_kept else ''}\nrm -rf -- {wt}\n{finish}"
        result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=600)
        output = f"{output.strip()}\n{result['output']}"
    return {
        "ok": result["exit_code"] == 0 and "MESH folder left" not in result["output"],
        "saved": saved,
        "branch_kept": branch_kept,
        "output": output.strip()[-800:],
    }
