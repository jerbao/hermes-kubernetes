"""Inspect native PM generations and recover a selection from its recorded lock."""

import sys as _sys
from pathlib import Path as _Path

if __name__ == "__main__" and "__file__" in globals():
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import argparse
import base64
import json
from pathlib import Path
import shlex
import subprocess

# The prior lock exceeds one socket frame and SSH argv: it arrives over stdin and is uploaded.
HELPER = r"""
import json,pathlib,sys,tempfile,uuid
h=pathlib.Path.home();root=h/'.nyra' if (h/'.nyra').is_dir() or not (h/'.hermes').is_dir() else h/'.hermes'
lock=root/'platform.lock.json'
bundle=root/'.local/platform'/json.loads(lock.read_text())['revision'] if lock.is_file() else root
sys.path.insert(0,str(bundle))
from hermes_kubernetes.operations.protocol import Client
client=Client(str(root/'.local/runtime/control.sock'),timeout=150)
payload=json.load(sys.stdin)
if 'selection' in payload:
 client.task('fixture-mkdir',{'path':'state/versioning'})
 payload['request']='state/versioning/request-'+uuid.uuid4().hex+'.tmp'
 with tempfile.NamedTemporaryFile() as pending:
  pending.write(json.dumps(payload.pop('selection')).encode());pending.flush()
  client.upload(pending.name,payload['request'],expected='absent')
print(json.dumps(client.task('pm-restore',payload,timeout=120,stderr=sys.stderr.buffer)))
"""


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--terminal", required=True)
    p.add_argument("--terminal-user", required=True)
    p.add_argument("--terminal-home", required=True)
    p.add_argument("--identity", type=Path, required=True)
    p.add_argument("--known-hosts", type=Path, required=True)
    p.add_argument("--host-key-alias", default="hermes-lxc-bootstrap")
    p.add_argument("--restore-generation")
    p.add_argument("--snapshot", type=Path)
    p.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[2] / ".local/versioning/pm-selection.json",
    )
    a = p.parse_args()
    payload = {}
    if a.restore_generation:
        if not a.snapshot:
            p.error("Restoration requires a prior captured snapshot")
        if not __import__("re").fullmatch("[a-f0-9]{32}", a.restore_generation):
            p.error("Invalid generation ID")
        snapshot = json.loads(a.snapshot.read_text())["files"]
        payload = {
            "generation": a.restore_generation,
            "selection": {
                "original": json.loads(
                    base64.b64decode(snapshot["customizations/default/python-lock.json"]["data"])
                ),
                "features": json.loads(
                    base64.b64decode(snapshot["customizations/default/features.json"]["data"])
                ),
            },
        }
    remote = [
        "runuser",
        "-u",
        a.terminal_user,
        "--",
        "env",
        "HOME=" + a.terminal_home,
        "python3",
        "-c",
        HELPER,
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
        result = subprocess.run(
            command, input=json.dumps(payload).encode(), stdout=out, stderr=err, timeout=180
        )
    if result.returncode:
        raise SystemExit("PM selection operation failed; private diagnostics: " + str(error))
    print(a.output.read_text())


if __name__ == "__main__":
    main()
