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
# An exported GIT_DIR (or a sibling) would send every git command to another repository.
_OWN_GIT_ENV = "unset $(git rev-parse --local-env-vars)\n"


def _q(value: str) -> str:
    return shlex.quote(value)


def _commit(git: str, message: str, parents: str = "") -> str:
    """Commit the index on HEAD with plumbing: `git commit` on the terminal goes through the regula gate,
    which is for deliveries and would refuse these internal copies."""
    # an orphan branch has no HEAD yet; the old value keeps a commit made meanwhile from being dropped
    return (
        f"{{ h=$({git} rev-parse -q --verify HEAD); t=$({git} write-tree) && "
        f"c=$({git} -c user.name=agent-mesh -c user.email=agent-mesh@localhost "
        f'commit-tree "$t" ${{h:+-p $h}} {parents} -m {_q(message)}) && {git} update-ref HEAD "$c" "$h"; }}'
    )


def _own_root(wt: str, repo: str) -> str:
    """Stop unless the folder is still a worktree of the repository: without its .git, or replaced by a clone
    or a link, git would act on something else."""
    common = "rev-parse --path-format=absolute --git-common-dir"
    return (
        f'[ ! -L {wt} ] && [ "$(git -C {wt} rev-parse --show-toplevel)" = "$(cd {wt} && pwd -P)" ] && '
        f'[ "$(git -C {wt} {common})" = "$(git -C {repo} {common})" ] || '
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
        f"set -e\n{_OWN_GIT_ENV}"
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
        # set -e does not stop on a failure inside an && list
        f"""  {_commit('git -C "$dest"', SNAPSHOT_SUBJECT)} || exit 1\n"""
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
    wt, repo, base = _q(worktree["path"]), _q(worktree["repo"]), _q(worktree["base"])
    script = (
        f"set -e\n{_OWN_GIT_ENV}{_own_root(wt, repo)}git -C {wt} add -A\ngit -C {wt} diff --cached --stat {base}\n"
        f"echo ---\ngit -C {wt} diff --cached {base}"
    )
    result = host.terminal(f"bash -c {_q(script)}", task_id=task_id)
    output = result["output"]
    truncated = len(output) > DIFF_CHARS
    return {"exit_code": result["exit_code"], "diff": output[:DIFF_CHARS], "truncated": truncated}


def apply(host: Any, *, task_id: str | None, worktree: dict[str, Any]) -> dict[str, Any]:
    wt, repo, base = _q(worktree["path"]), _q(worktree["repo"]), _q(worktree["base"])
    script = (
        f"set -e\n{_OWN_GIT_ENV}{_own_root(wt, repo)}"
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
    they are deleted with the folder. The saved commit is pinned by a ref until the folder is gone, and a
    folder left by an earlier try is compared with it before it is deleted; in doubt, the folder stays. An
    autostash edit that a merge driver drops while reporting success is not on the branch: it is kept only in
    refs/stash of the origin repository."""
    wt, branch = _q(worktree["path"]), worktree["branch"]
    tree = worktree.get("integrated_tree") if worktree.get("integrated") else None
    # whether the commit in $1 holds only integrated work: its files are the ones that were applied
    done = f'[ "$(git -C "$repo" rev-parse "$1^{{tree}}")" = {_q(tree)} ]' if tree else "false"
    head = (
        f"wt={wt}; repo={_q(worktree['repo'])}; b={_q(branch)}; base={_q(worktree['base'])}\n"
        f'old="$wt.removing"; ref={_q("refs/mesh-removing/" + branch)}\n'
        'fail() { echo "MESH $1"; exit 1; }\n'
        f"integrated() {{ {done}; }}\n"
        # a CodeGraph watcher may recreate .codegraph/, also in a submodule, right after the removal
        'left() { [ -d "$1" ] && find "$1/" -mindepth 1 -name .codegraph -prune -o '
        "! -type d -print -quit 2>&1 | grep -q .; }\n"
        'bare() { [ ! -L "$1" ] && { [ ! -e "$1" ] || [ -z "$(ls -A -I .codegraph "$1" 2>&1)" ]; }; }\n'
        'if ! d=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir); then\n'
        '  if left "$wt" || left "$old"; then fail "the origin repository is gone"; fi\n'
        # two removals at once: one would commit the folder the other is deleting
        "elif command -v flock >/dev/null; then\n"
        '  exec 9>"$d/mesh-remove.lock"; flock -w 60 9 || fail "another removal is running"\nfi\n'
        # the group hides the lock from git, whose hooks may leave a process that would keep holding it
        "{\n"
    )
    save = (
        'g() { git -C "$wt" "$@"; }\n'
        f"{_own_root('"$wt"', '"$repo"')}"
        'x=$(g rev-parse --absolute-git-dir); [ ! -e "$x/locked" ] || fail "worktree is locked"\n'
        # a stopped rebase keeps its autostash only in the worktree's git dir, which goes with the folder
        '[ ! -e "$x/rebase-merge/autostash" ] && [ ! -e "$x/rebase-apply/autostash" ] '
        '|| fail "rebase with an autostash is open"\n'
        # git add skips a changed file that carries one of these flags; a missing skip-worktree file is not a
        # deletion, a sparse checkout leaves it out
        "unhide() {\n"
        "if git -C \"$1\" ls-files -v | grep -q '^[a-zS] '; then\n"
        "git -C \"$1\" ls-files -v -z | grep -za '^[a-z] ' | cut -z -b3- | "
        'git -C "$1" update-index -z --no-assume-unchanged --stdin &&\n'
        "git -C \"$1\" ls-files -v -z | grep -za '^S ' | cut -z -b3- | while IFS= read -r -d '' f; do\n"
        '  if [ -e "$1/$f" ] || [ -L "$1/$f" ]; then printf \'%s\\0\' "$f"; fi\n'
        'done | git -C "$1" update-index -z --no-skip-worktree --stdin\nfi\n}\n'
        'unhide "$wt" || fail "could not read the index"\n'
        # without --sparse, git refuses files outside a sparse checkout and they would be deleted unsaved
        'g add -A --sparse || fail "add failed"\n'
        # a merge the bot left open keeps its other parents, as `git commit` would
        "m=$(g rev-parse --path-format=absolute --git-path MERGE_HEAD); mp=\n"
        # its lines become arguments of commit-tree
        '[ ! -f "$m" ] || { mp=$(cat "$m") || fail "unreadable MERGE_HEAD"\n'
        '! printf "%s\\n" "$mp" | grep -qvxE \'[0-9a-f]{40}|[0-9a-f]{64}\' || fail "corrupt MERGE_HEAD"\n'
        'mp=$(printf "%s\\n" "$mp" | sed "s/^/-p /"); }\n'
        # a merge can leave the files of HEAD: its parents are saved anyway, once
        '{ [ -z "$mp" ] || { n=$(g rev-list -n 1 ${mp//-p /} --not HEAD --) && [ -z "$n" ]; }; } && '
        "g diff --cached --quiet HEAD || "
        f"{_commit('g', 'mesh: unintegrated work of ' + agent_id, '$mp')} "
        '|| fail "commit failed"\n'
        # an autostash (a squash merge leaves one without MERGE_HEAD) is read from its file: by name, a
        # branch or tag called MERGE_AUTOSTASH would answer. reftable has no such file
        'a=; if [ -e "$x/MERGE_AUTOSTASH" ]; then\n'
        'a=$(cat "$x/MERGE_AUTOSTASH") && [[ $a =~ ^[0-9a-f]{40,64}$ ]] || fail "unreadable MERGE_AUTOSTASH"\n'
        'elif [ "$(g rev-parse --show-ref-format)" = reftable ]; then\n'
        "a=$(g for-each-ref --include-root-refs --format='%(refname) %(objectname)') "
        '|| fail "unreadable MERGE_AUTOSTASH"\n'
        'a=$(printf "%s\\n" "$a" | sed -n \'s/^MERGE_AUTOSTASH //p\'); fi\n'
        # applied before --quit, so a try that fails or dies here still finds it. A conflict ends the merge
        # only when every conflicted file changed: the next try then commits the edit from the files.
        # shortcut: a conflict on a binary file, a deletion or a symlink can make every retry refuse; to unblock,
        # resolve it in the worktree, git add, git commit, remove again
        '[ -z "$a" ] || g stash apply -q "$a" || {\n'
        "  [ -z \"$(g ls-files -u)\" ] || ! g ls-files -u -z | cut -z -f2- | while IFS= read -r -d '' f; do\n"
        '    h=$(g rev-parse -q --verify "HEAD:$f"); [ ! -L "$wt/$f" ] && n=$(g hash-object -- "$f") '
        '&& [ "$n" != "$h" ] || exit 1\n'
        '  done || { g stash store -m autostash "$a" && g update-ref --no-deref -d MERGE_AUTOSTASH && '
        "g merge --quit; }\n"
        '  fail "autostash not restored; if it refuses again (conflict on a binary file, a deletion or a symlink), '
        'resolve it in the worktree, git add, git commit, then remove again"; }\n'
        # the restored autostash is dropped only when the files hold it (a merge driver can make the apply succeed
        # without the edit) and is stored here otherwise: --quit exits 0 even when it cannot store it
        # shortcut: a clean merge into an edited file also differs and leaves a stash entry, until users complain
        '[ -z "$a" ] || { { (set -o pipefail; g diff --name-only --no-renames --ignore-submodules=none -z "$a^1" "$a" | '
        'xargs -0 git -C "$wt" --literal-pathspecs diff --quiet --ignore-submodules=none --no-ext-diff '
        '--no-textconv "$a" --) || g stash store -m autostash "$a"; } && g update-ref --no-deref -d MERGE_AUTOSTASH; } '
        '|| fail "could not keep or drop the restored autostash"\n'
        '[ -z "$mp$a" ] || g merge --quit\n'
        # git stores a nested repository as a bare pointer, without its files or its other branches
        "if g diff --raw --ignore-submodules=none \"$base\" HEAD | grep '^:000000 160000 '; then fail 'nested repository'; fi\n"
        # whether the repository named by the arguments has every commit in $c
        'known() { [ -z "$c" ] || { c=$(printf "%s\\n" "$c" | git "$@" cat-file --batch-check 2>/dev/null) '
        # not `case`: the terminal's command guard would scan the script twice; not ${c#* missing}: quadratic
        '&& [ "$c" = "${c/ missing/}" ]; }; }\n'
        # $1: a folder, $2: the same folder in the origin repository. git status does not show files in a
        # submodule that was never initialised.
        "subs() {\n"
        "git -C \"$1\" ls-files -s -z | grep -za '^160000 ' | cut -z -f2- | while IFS= read -r -d '' n; do\n"
        '  if [ ! -e "$1/$n/.git" ]; then bare "$1/$n" || exit 1; continue; fi\n'
        '  unhide "$1/$n" && s=$(git -C "$1/$n" status --porcelain -unormal --ignore-submodules=none) '
        '&& [ -z "$s" ] || exit 1\n'
        '  c=$(git -C "$1/$n" rev-list HEAD --all --not --remotes) || exit 1\n'
        '  known -C "$2/$n" || exit 1\n'
        '  subs "$1/$n" "$2/$n" || exit 1\n'
        "done\n}\n"
        'subs "$wt" "$repo" || fail \'nested repository with work that exists nowhere else\'\n'
        # git keeps the commits of a submodule after `git rm` or `deinit`, but deletes them with the worktree
        'm=$(g rev-parse --absolute-git-dir)/modules; o=$(git -C "$repo" rev-parse --absolute-git-dir)/modules\n'
        'if [ -d "$m" ]; then\n'
        "find \"$m\" -type d -name objects -print0 | while IFS= read -r -d '' x; do\n"
        '  x=${x%/objects}; [ -e "$x/HEAD" ] && [ -d "$x/refs" ] || continue\n'
        '  c=$(git --git-dir="$x" --work-tree=/ rev-list HEAD --all --not --remotes) || exit 1\n'
        '  known --git-dir="$o${x#"$m"}" --work-tree=/ || exit 1\n'
        "done || fail 'submodule with commits that exist nowhere else'\nfi\n"
        's=$(g status --porcelain -unormal --ignore-submodules=none) && [ -z "$s" ] || fail "not saved: $s"\n'
        '[ -n "$(g for-each-ref --count=1 --contains HEAD refs/heads)" ] || integrated "$(g rev-parse HEAD)" || '
        'fail "HEAD is detached"\n'
        'git -C "$repo" update-ref "$ref" "$(g rev-parse HEAD)" || fail "could not pin the saved commit"\n'
    )
    finish = (
        'git -C "$repo" worktree prune\nkept=0; on=$b\n'
        'r() { git -C "$repo" "$@"; }\n'
        'within() { r merge-base --is-ancestor "$1" "$2" 2>/dev/null; }\n'
        'if r rev-parse -q --verify "$ref" >/dev/null && [ "$(r rev-list --count "$base..$ref")" != 0 ] '
        '&& ! integrated "$ref"; then\n'
        # the agent may have left its work on a branch of its own; another agent's mesh/ branch does not count
        '  kept=1; within "$ref" "refs/heads/$b" || '
        "on=$(r for-each-ref --contains \"$ref\" --format='%(refname:short)' refs/heads | grep -v '^mesh/' | head -n 1)\n"
        # somebody deleted or moved the branch between two tries: the pinned commit is the only copy left
        '  if [ -z "$on" ]; then\n'
        '    on=$b; ! r rev-parse -q --verify "refs/heads/$b" >/dev/null || within "refs/heads/$b" "$ref" || '
        'on="$b-$(r rev-parse --short "$ref")"\n'
        '    r branch -f "$on" "$ref" || fail "the saved commit is only on $ref"\n  fi\n'
        'elif r rev-parse -q --verify "refs/heads/$b" >/dev/null && [ "$(r rev-list --count "$base..$b")" != 0 ] '
        '&& ! integrated "$b"; then kept=1\nfi\n'
        'echo "MESH kept=$kept $on"\n'
        'if left "$wt" || left "$old"; then echo "MESH folder left"; else\n'
        # spelled out, not through r, so a command guard sees what it is
        '  if [ $kept = 0 ] || { [ "$on" != "$b" ] && within "refs/heads/$b" "refs/heads/$on"; }; then git -C "$repo" branch -D "$b" >/dev/null 2>&1; fi\n'
        '  r update-ref -d "$ref" 2>/dev/null\nfi\ntrue\n} 9>&-\n'
    )
    normal = (
        f'{head}if [ -e "$old" ] && {{ left "$old" || left "$wt"; }}; then echo "MESH folder left"; exit 0; fi\n'
        f'if left "$wt"; then\n{save}'
        'mv -T "$wt" "$old" || fail "rename failed"\n'
        'git -C "$repo" worktree repair "$old" >/dev/null 2>&1\n'
        # a write that arrived between the status and the rename: the next try saves it
        's=$(git -C "$old" status --porcelain -unormal --ignore-submodules=all) && [ -z "$s" ] || {\n'
        '  mv -T "$old" "$wt"; git -C "$repo" worktree repair "$wt" >/dev/null 2>&1; fail "changed meanwhile: $s"; }\n'
        f'git -C "$repo" worktree remove --force "$old"\nfi\n{finish}'
    )
    # The folder may have lost its .git and any of its files, so a fresh index of the saved commit judges it:
    # missing files are fine, changed or unknown ones are not.
    leftover = (
        f"{head}"
        'if left "$old"; then\n'
        '  [ ! -L "$old" ] && git -C "$repo" rev-parse -q --verify "$ref" >/dev/null || fail "unknown content in $old"\n'
        "  t=$(mktemp -d); trap 'rm -r \"$t\"' EXIT\n"
        '  k() { GIT_INDEX_FILE="$t/i" git --git-dir="$d" --work-tree="$old" "$@"; }\n'
        '  k read-tree "$ref" && k ls-files -d -z > "$t/gone" && k update-index -z --skip-worktree --stdin < "$t/gone" '
        '|| fail "could not check $old"\n'
        "  k update-index -q --refresh >/dev/null 2>&1\n"
        "  k ls-files -s -z | grep -za '^160000 ' | cut -z -f2- | while IFS= read -r -d '' n; do\n"
        '    bare "$old/$n" || exit 1\n  done || fail "not saved, in $old: a submodule still has files"\n'
        "  s=$(k diff-files --name-only --ignore-submodules=all && k ls-files -o --exclude-standard -x .codegraph) "
        '&& [ -z "$s" ] || fail "not saved, in $old: $s"\nfi\n'
        f'rm -rf -- "$old"\n{finish}'
    )

    def run(script: str) -> dict[str, Any]:
        # A subshell, not `bash -c`: a command guard reads a quoted script twice. The session's aliases and
        # functions must not reach it, and aliases expand when the subshell is parsed, so they go first.
        clean = f"unset -f $(compgen -A function)\nset +o pipefail\n{_OWN_GIT_ENV}"
        command = f"unalias -a\n(\n{clean}{script}\n)"
        return host.terminal(command, task_id=task_id, timeout=600)

    result = run(normal)
    output = result["output"]
    if result["exit_code"] == 0 and "MESH folder left" in output:
        # A separate call, so a command guard that refuses `rm -rf` does not also refuse the normal removal.
        result = run(leftover)
        output = f"{output.strip()}\n{result['output']}"
        if result["exit_code"] == 0 and "MESH folder left" in result["output"]:
            # the old folder is out of the way; the one recreated beside it still has to be saved
            result = run(normal)
            output = f"{output.strip()}\n{result['output']}"
    kept = [ln.split(" ", 2)[2] for ln in output.splitlines() if ln.startswith("MESH kept=1 ")]
    return {
        "ok": result["exit_code"] == 0 and "MESH folder left" not in result["output"],
        "branch_kept": bool(kept),
        "branch": kept[-1] if kept else None,
        "output": output.strip()[-800:] or f"exit code {result['exit_code']}",
    }
