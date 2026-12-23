#!/bin/sh
# gh and git for the agent's terminal: commit, push and PR go through shim.py, the rest straight on.
name=${0##*/}
real=${REGULA_REAL_BIN:-/usr/bin}/$name
[ -n "$HERMES_AGENT" ] || exec "$real" "$@"
gated=
if [ "$name" = git ]; then
  skip=
  for a in "$@"; do
    if [ -n "$skip" ]; then skip=; continue; fi
    case $a in
      -C|-c|--git-dir|--work-tree|--namespace|--config-env|--attr-source) skip=1 ;;
      -*) ;;
      # git ignores an alias named like a builtin, so these can never be a commit or a push
      add|blame|branch|cat-file|check-ignore|checkout|clone|config|describe|diff|fetch|for-each-ref|hash-object|init|log|ls-files|ls-remote|ls-tree|merge|merge-base|pull|rebase|remote|reset|restore|rev-list|rev-parse|show|stash|status|switch|symbolic-ref|tag|worktree) break ;;
      *) gated=1; break ;;
    esac
  done
else
  case $1 in
    issue|repo|run|workflow|release|auth|search|gist|label|secret|status|browse|config|alias|--version|'') ;;
    pr) case $2 in view|list|checks|diff|status|checkout|comment|edit|review|ready) ;; *) gated=1 ;; esac ;;
    *) gated=1 ;;
  esac
fi
if [ -n "$gated" ]; then
  /usr/bin/python3 -IB "$(dirname "$(readlink -f "$0")")/shim.py" check "$real" "$name" "$@" </dev/null || exit 1
fi
exec "$real" "$@"
