# shellcheck shell=bash disable=SC2086
# vigiles: sourced at the head of each terminal command. $1 unit, $2 RuntimeMaxSec (0: none), $3 on|shadow, $4 fg|bg
__vg_unit=$1 __vg_mode=$3 __vg_dir=${BASH_SOURCE[0]%/*}
if [ "$2" -gt 0 ]; then __vg_max=(RuntimeMaxUSec t "${2}000000") __vg_n=3; else __vg_max=() __vg_n=2; fi
# the shell running the command joins the scope ($BASHPID: the core's ssh wrapper runs it in a subshell),
# so cwd, env and the core's own wrapper stay as they are
if busctl --user call org.freedesktop.systemd1 /org/freedesktop/systemd1 org.freedesktop.systemd1.Manager \
    StartTransientUnit 'ssa(sv)a(sa(sv))' "$__vg_unit.scope" fail $__vg_n PIDs au 1 $BASHPID "${__vg_max[@]}" \
    CollectMode s inactive-or-failed 0 >/dev/null 2>&1; then
  for __vg_i in 1 2 3 4 5 6 7 8 9 10; do grep -q "/$__vg_unit.scope\$" /proc/$BASHPID/cgroup && break; sleep 0.01; done
  # the core re-dumps exported vars into the session snapshot: drop the shim a previous command left in PATH
  __vg_p=:$PATH:
  while [[ $__vg_p =~ :[^:]*/vigiles/[^:]*/bin: ]]; do __vg_p=${__vg_p/"${BASH_REMATCH[0]}"/:}; done
  __vg_p=${__vg_p#:}
  export PATH="$__vg_dir/bin:${__vg_p%:}" VIGILES_UNIT=$__vg_unit VIGILES_MODE=$__vg_mode VIGILES_DIR=$__vg_dir
  __vg_end() {
    # builtins only (sleep aside): a forked helper would land in the scope and count as a leftover
    local rc=$? cg p c pids='' names='' alive _
    read -r cg < /proc/$BASHPID/cgroup; cg=${cg#0::}
    [[ $cg == */$__vg_unit.scope ]] || return $rc
    while read -r p; do
      [ "$p" = $BASHPID ] && continue
      read -r c < /proc/$p/comm 2>/dev/null || continue
      pids+=" $p" names+=" $p:$c"
    done < "/sys/fs/cgroup$cg/cgroup.procs"
    [ -n "$pids" ] || return $rc
    if [ "$__vg_mode" = on ]; then
      kill -TERM $pids 2>/dev/null
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        alive=; for p in $pids; do kill -0 $p 2>/dev/null && alive=1; done
        [ -n "$alive" ] || break; sleep 0.1
      done
      kill -KILL $pids 2>/dev/null
      echo "vigiles: stopped at the end of the command:$names" >&2
    else
      echo "vigiles (shadow): would stop at the end of the command:$names" >&2
    fi
    return $rc
  }
  [ "$4" = fg ] && trap __vg_end EXIT
else
  # stdout: the prefix sends this file's stderr to /dev/null so a missing v.sh never blocks the command
  echo "vigiles: could not start $__vg_unit.scope; this command runs unwatched"
fi
unset __vg_max __vg_n __vg_i __vg_p
true
