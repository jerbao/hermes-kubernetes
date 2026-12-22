"""Exercise frozen restoration with the actual native PM in an isolated home."""

import sys as _sys
from pathlib import Path as _Path

if __name__ == "__main__" and "__file__" in globals():
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import argparse
from pathlib import Path
import shlex
import subprocess


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--terminal", required=True)
    p.add_argument("--terminal-user", required=True)
    p.add_argument("--terminal-home", required=True)
    p.add_argument("--identity", type=Path, required=True)
    p.add_argument("--known-hosts", type=Path, required=True)
    p.add_argument("--host-key-alias", default="hermes-lxc-bootstrap")
    p.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[2] / ".local/versioning/native-lock-check.json",
    )
    a = p.parse_args()
    home = shlex.quote(a.terminal_home)
    # The data folder rule runs on the terminal, where the folders are.
    data = f"$([ -d {home}/.nyra ] || [ ! -d {home}/.hermes ] && echo {home}/.nyra || echo {home}/.hermes)"
    remote = [
        "runuser",
        "-u",
        a.terminal_user,
        "--",
        "env",
        "HOME=" + a.terminal_home,
        "sh",
        "-c",
        f'exec python3 "{data}/hermes_kubernetes/operations/client.py" task native-lock --timeout 540',
    ]
    command = [
        "ssh",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oConnectTimeout=10",
        "-oHostKeyAlias=" + a.host_key_alias,
        "-oUserKnownHostsFile=" + str(a.known_hosts),
        "-i",
        str(a.identity),
        a.terminal,
        shlex.join(remote),
    ]
    a.output.parent.mkdir(parents=True, exist_ok=True)
    error = a.output.with_suffix(".err")
    with a.output.open("wb") as out, error.open("wb") as err:
        a.output.chmod(0o600)
        error.chmod(0o600)
        result = subprocess.run(command, stdout=out, stderr=err, timeout=600)
    if result.returncode:
        raise SystemExit("Native lock check failed; private diagnostics: " + str(error))
    print(a.output.read_text())


if __name__ == "__main__":
    main()
