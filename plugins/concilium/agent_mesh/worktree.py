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


def _own_root(wt: str) -> str:
    """Stop when the folder lost its .git: git would then act on a repository that encloses it."""
    return (
        f'[ "$(git -C {wt} rev-parse --show-toplevel)" = "$(cd {wt} && pwd -P)" ] || '
        "{ echo 'MESH not a worktree any more'; exit 1; }\n"
    )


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
        f"set -e\n{_own_root(wt)}git -C {wt} add -A\ngit -C {wt} diff --cached --stat {base}\n"
        f"echo ---\ngit -C {wt} diff --cached {base}"
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id)
    output = result["output"]
    truncated = len(output) > DIFF_CHARS
    return {"exit_code": result["exit_code"], "diff": output[:DIFF_CHARS], "truncated": truncated}


def apply(host: Any, *, task_id: str | None, worktree: dict[str, Any]) -> dict[str, Any]:
    wt, repo, base = _q(worktree["path"]), _q(worktree["repo"]), _q(worktree["base"])
    script = (
        f"set -e\n{_own_root(wt)}"
        "patch=$(mktemp)\ntrap 'rm -f \"$patch\"' EXIT\n"
        f"git -C {wt} add -A\n"
        f'git -C {wt} diff --cached --binary {base} > "$patch"\n'
        "if [ ! -s \"$patch\" ]; then echo 'MESH empty'; exit 0; fi\n"
        # the patch would carry a bare pointer, without the files
        f"if git -C {wt} diff --cached --raw {base} | grep '^:000000 160000 '; then\n"
        "  echo 'MESH nested repository: its files cannot be applied'; exit 1\nfi\n"
        # --3way needs the file and the index to match; the base snapshot already holds the checkout's
        # unstaged and untracked edits, so with those the patch goes to the working tree alone
        f"dirty=$(git -C {wt} diff --cached --name-only --no-renames -z {base} "
        f"| xargs -0 git --literal-pathspecs -C {repo} ls-files -m -o --)\n"
        'if [ -n "$dirty" ]; then three=; else three=--3way; fi\n'
        f'git -C {repo} apply $three "$patch"\n'
        f"git -C {repo} status --short\n"
        f'echo "MESH applied $(git -C {wt} write-tree)"\n'
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id)
    output = result["output"].strip()
    if result["exit_code"] != 0:
        return {"status": "conflict", "output": output[-DIFF_CHARS:]}
    if "MESH empty" in output:
        return {"status": "empty", "output": output[-DIFF_CHARS:]}
    mark = "MESH applied "
    tree = next((ln for ln in output.splitlines() if ln.startswith(mark)), mark)[len(mark) :]
    return {"status": "applied", "output": output[-DIFF_CHARS:], "tree": tree}


def remove(
    host: Any, *, task_id: str | None, worktree: dict[str, Any], agent_id: str
) -> dict[str, Any]:
    """Remove the worktree. Work not integrated yet (edits, or commits the bot made anyway) is committed to
    the agent's branch, which is kept; otherwise the branch goes too. Files ignored by git are not work:
    they are deleted with the folder."""
    integrated, tree = bool(worktree.get("integrated")), worktree.get("integrated_tree")
    # whether the commit in $1 holds only integrated work: its files are the ones that were applied
    done = "false"
    if integrated:
        done = f'[ "$(git -C "$repo" rev-parse "$1^{{tree}}")" = {_q(tree)} ]' if tree else "true"
    head = (
        f"wt={_q(worktree['path'])}; repo={_q(worktree['repo'])}; b={_q(worktree['branch'])}\n"
        f'base={_q(worktree["base"])}; old="$wt.removing"\n'
        'fail() { echo "MESH $1"; exit 1; }\n'
        f"integrated() {{ {done}; }}\n"
        # a CodeGraph watcher may recreate .codegraph/ in the folder right after the removal
        'left() { [ -d "$1" ] && case "$(ls -A "$1" 2>&1)" in ""|.codegraph) false;; esac; }\n'
    )
    save = (
        'g() { git -C "$wt" "$@"; }\n'
        f"{_own_root('"$wt"')}"
        '[ ! -e "$(g rev-parse --absolute-git-dir)/locked" ] || fail "worktree is locked"\n'
        # git add skips a changed file that carries one of these flags; a missing skip-worktree file is not a
        # deletion, a sparse checkout leaves it out
        "g ls-files -v -z | grep -z '^[a-zS] ' | cut -z -c3- | while IFS= read -r -d '' f; do\n"
        '  if [ -e "$wt/$f" ] || [ -L "$wt/$f" ]; then g update-index --no-skip-worktree -- "$f"; fi\n'
        '  g update-index --no-assume-unchanged -- "$f"\ndone\n'
        # without --sparse, git refuses files outside a sparse checkout and they would be deleted unsaved
        'g add -A --sparse || fail "add failed"\n'
        "g diff --cached --quiet HEAD || g -c user.name=agent-mesh -c user.email=agent-mesh@localhost "
        f"commit -q --no-verify -m {_q('mesh: unintegrated work of ' + agent_id)} "
        '|| fail "commit failed"\n'
        # git stores a nested repository as a bare pointer, without its files
        "if g diff --raw --ignore-submodules=none \"$base\" HEAD | grep '^:[0-9]* 160000 '; then fail 'nested repository'; fi\n"
        's=$(g status --porcelain --ignore-submodules=none) && [ -z "$s" ] || fail "not saved: $s"\n'
        '[ -n "$(g for-each-ref --count=1 --contains HEAD refs/heads)" ] || integrated "$(g rev-parse HEAD)" || '
        'fail "HEAD is detached"\n'
    )
    finish = (
        'git -C "$repo" worktree prune\nkept=0\n'
        'if git -C "$repo" show-ref -q --verify "refs/heads/$b"; then\n'
        '  if [ "$(git -C "$repo" rev-list --count "$base..$b")" = 0 ] || integrated "$b"; then\n'
        '    git -C "$repo" branch -D "$b" >/dev/null 2>&1 || true\n  else kept=1; fi\nfi\n'
        'echo "MESH kept=$kept"\n'
        'if left "$wt" || left "$old"; then echo \'MESH folder left\'; fi\n'
    )
    script = (
        f"{head}"
        # two removals at once: one would commit the folder the other is deleting
        'if d=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir) && command -v flock '
        '>/dev/null; then\n  exec 9>"$d/mesh-remove.lock"; flock -w 60 9 || fail "another removal is running"\nfi\n'
        # the group hides the lock from git, whose hooks may leave a process that would keep holding it
        # with the origin repository gone there is nothing to check integrated work against
        f'{{\nif left "$wt"; then\nif [ -d "$repo" ] || ! {"true" if integrated else "false"}; then\n{save}fi\n'
        # what carries the new name is saved, so a retry can delete it without looking again
        'mv -T "$wt" "$old" || fail "rename failed"\nfi\n'
        'if [ -d "$old" ]; then git -C "$repo" worktree repair "$old" >/dev/null 2>&1\n'
        f'  git -C "$repo" worktree remove --force "$old"\nfi\n{finish}}} 9>&-\n'
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=600)
    output = result["output"]
    if result["exit_code"] == 0 and "MESH folder left" in output:
        # A separate call, so a command guard that refuses `rm -rf` does not also refuse the normal removal.
        script = f'{head}rm -rf -- "$old"\n{finish}'
        result = host.terminal(f"bash -c {_q(script)}", task_id=task_id, timeout=600)
        output = f"{output.strip()}\n{result['output']}"
    return {
        "ok": result["exit_code"] == 0 and "MESH folder left" not in result["output"],
        "branch_kept": "MESH kept=1" in output,
        "output": output.strip()[-800:] or f"exit code {result['exit_code']}",
    }
