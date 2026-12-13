#!/bin/bash
# vigiles smoke on the terminal PC: real v.sh/reap/cell-end/docker shim, modes on and shadow.
# Needs a systemd user bus and docker; skips (exit 0) with a message when either is missing.
here=$(cd "${0%/*}" && pwd -P)
busctl --user status >/dev/null 2>&1 || { echo "SKIP vigiles smoke: no systemd user bus (busctl --user)"; exit 0; }
docker info >/dev/null 2>&1 || { echo "SKIP vigiles smoke: docker not available"; exit 0; }
rc=0
for mode in on shadow; do
  python3 "$here/smoke_terminal.py" "$mode" || rc=1
done
exit $rc
