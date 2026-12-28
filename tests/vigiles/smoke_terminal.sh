#!/bin/bash
# vigiles smoke on the terminal PC: real v.sh/reap/cell-end/docker shim and reap timer, modes on and shadow.
# Runs against a rootless dockerd of its own (never the PC's docker): the reaper and its mutants run `docker rm -f`.
# Needs a systemd user bus, dockerd-rootless.sh and pasta; skips (exit 0) with a message when any is missing.
here=$(cd "$(dirname "$0")" && pwd -P)
busctl --user status >/dev/null 2>&1 || { echo "SKIP vigiles smoke: no systemd user bus (busctl --user)"; exit 0; }
command -v dockerd-rootless.sh >/dev/null && command -v pasta >/dev/null || { echo "SKIP vigiles smoke: no rootless dockerd (dockerd-rootless.sh, pasta)"; exit 0; }

S=${VGSMOKE_DIR:-$HOME/.cache/vgsmoke-dind}
mkdir -p "$S/run" && chmod 700 "$S/run"
export DOCKER_HOST=unix://$S/docker.sock
pc_has_image() { env -u DOCKER_HOST docker image inspect "$1" >/dev/null 2>&1; }

# the smoke's reap timers must die before DOCKER_HOST is unset: left alive they would reap the PC's docker
stop_timers() {
  local u
  for u in $(systemctl --user list-units --all --plain --no-legend 'vigiles-reap-*.timer' | awk '{print $1}'); do
    u=${u%.timer}
    systemctl --user show -p ExecStart "$u.service" | grep -qF "$S/state/" && systemctl --user stop "$u.timer" "$u.service"
  done
}

cleanup() {
  stop_timers
  docker rm -f $(docker ps -aq) >/dev/null 2>&1   # only this isolated daemon: a mutant may leak containers
  systemctl --user unset-environment DOCKER_HOST
  [ -n "$daemon" ] && kill "$daemon" 2>/dev/null && wait "$daemon" 2>/dev/null
  rm -rf "$S/rk"
}
trap cleanup EXIT

# own XDG_RUNTIME_DIR/state dir: nothing of the PC's rootless setup (if any) is shared; the bus keeps the real one
rm -rf "$S/rk" "$S/docker.sock"
XDG_RUNTIME_DIR=$S/run DOCKERD_ROOTLESS_ROOTLESSKIT_STATE_DIR=$S/rk DOCKERD_ROOTLESS_ROOTLESSKIT_NET=pasta \
  DOCKERD_ROOTLESS_ROOTLESSKIT_DETACH_NETNS=false \
  setsid dockerd-rootless.sh --host "$DOCKER_HOST" --data-root "$S/data" --exec-root "$S/exec" --pidfile "$S/dockerd.pid" \
  >"$S/dockerd.log" 2>&1 &
daemon=$!
for _ in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 1; done
docker info >/dev/null 2>&1 || { echo "vigiles smoke: the isolated dockerd did not start, see $S/dockerd.log" >&2; exit 1; }
docker info --format '{{.SecurityOptions}}' | grep -q rootless || { echo "vigiles smoke: $DOCKER_HOST is not a rootless daemon" >&2; exit 1; }
docker image inspect busybox:1.37 >/dev/null 2>&1 || { pc_has_image busybox:1.37 || env -u DOCKER_HOST docker pull -q busybox:1.37 >/dev/null; env -u DOCKER_HOST docker save busybox:1.37 | docker load >/dev/null; }

docker rm -f $(docker ps -aq) >/dev/null 2>&1   # leftovers of an earlier run
# the reaper (systemd-run ExecStop) starts from the user manager, whose environment is not this shell's
systemctl --user set-environment DOCKER_HOST="$DOCKER_HOST"
export XDG_STATE_HOME=$S/state   # own install, project marks and reap timers
rc=0
for mode in on shadow; do
  docker rm -f $(docker ps -aq) >/dev/null 2>&1   # a mutant of the shim leaks into the next mode
  stop_timers; rm -rf "$S/state"; docker volume prune -af >/dev/null 2>&1
  python3 "$here/smoke_terminal.py" "$mode" || rc=1
done
exit $rc
