"""Drives the real vigiles.tool_execution on this host (Hermes modules stubbed); argv[1] is on|shadow.

next_call runs the command like the core does (bash -c, eval), so v.sh, reap, cell-end and the docker shim are the real ones.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODE = sys.argv[1]
sys.path.insert(0, str(ROOT / "plugins"))

tt = types.ModuleType("tools.terminal_tool")
tt.FOREGROUND_MAX_TIMEOUT = 600
tt._get_env_config = lambda: {"env_type": "local", "timeout": 180}
guards = types.ModuleType("tools.terminal_tool_guards")
guards.trailing_amp_background_command = (
    lambda c: c.rstrip()[:-1] if c.rstrip().endswith("&") and c.count("&") == 1 else None
)
cfg = types.ModuleType("agent.secret_scope")
cfg.get_secret = lambda name: MODE if name == "VIGILES_MODE" else None
sys.modules.update(
    {
        "tools": types.ModuleType("tools"),
        "tools.terminal_tool": tt,
        "tools.terminal_tool_guards": guards,
        "agent": types.ModuleType("agent"),
        "agent.secret_scope": cfg,
    }
)
import vigiles  # noqa: E402

ON = MODE == "on"
FAILS = []


def check(label, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + label + (f"  [{detail}]" if detail else ""), flush=True)
    if not ok:
        FAILS.append(label)


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout.split()


def terminal(args):
    cmd = args["command"]
    if args.get("background"):
        p = subprocess.Popen(
            ["bash", "-c", cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return json.dumps({"output": "", "pid": p.pid})
    q = cmd.replace("'", "'\\''")
    # the ssh backend's shape (terminal_backends/ssh.py + environment_session_env._wrap_command_script): the command runs in a ( ) subshell,
    # so $$ is the outer shell and only $BASHPID is the shell that evals it. The core does not import outside the pod (needs ruamel), hence the copy.
    script = f"(\nexport AI_AGENT=hermes-agent\neval '{q}'\n__hermes_ec=$?\nexit $__hermes_ec\n)\n__hermes_exec_rc=$?\nexit $__hermes_exec_rc"
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=120)
    return json.dumps({"output": done.stdout + done.stderr, "exit_code": done.returncode})


KERNEL = subprocess.Popen(
    [
        sys.executable,
        "-u",
        "-c",
        "import sys,json\nG={}\nfor l in sys.stdin:\n  exec(json.loads(l),G); print('DONE',flush=True)",
    ],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
)


def cell(args):
    KERNEL.stdin.write(json.dumps(args["code"]) + "\n")
    KERNEL.stdin.flush()
    out = []
    while (line := KERNEL.stdout.readline()) and line.strip() != "DONE":
        out.append(line)
    return json.dumps({"status": "success", "output": "".join(out)})


def call(tool, args):
    return json.loads(
        vigiles.tool_execution(
            tool_name=tool,
            args=args,
            session_id="smoke",
            task_id="",
            next_call=terminal if tool == "terminal" else cell,
        )
    )


def left(pattern):
    return sh("pgrep", "-f", pattern)


def labelled():
    return sh("docker", "ps", "-aq", "--filter", "label=vigiles.unit")


def refuse(msg):
    print("REFUSED: " + msg, file=sys.stderr)
    sys.exit(2)


def guard():
    """The reaper and its mutants run `docker rm -f`: only ever against a daemon that holds nothing but ours."""
    host = os.environ.get("DOCKER_HOST", "")
    if not host.startswith("unix://"):
        refuse(
            "DOCKER_HOST must name the isolated test daemon (run tests/vigiles/smoke_terminal.sh)"
        )
    # the reaper runs under systemd --user, which does not inherit this process' environment
    env = subprocess.run(
        ["systemctl", "--user", "show-environment"], capture_output=True, text=True
    ).stdout.split("\n")
    if f"DOCKER_HOST={host}" not in env:
        refuse("systemd --user has another DOCKER_HOST: the reaper would hit another daemon")
    ps = subprocess.run(
        ["docker", "ps", "-a", "--format", '{{.Names}}|{{.Label "vigiles.unit"}}'],
        capture_output=True,
        text=True,
    )
    if ps.returncode:
        refuse("docker does not answer on " + host)
    strangers = [r for r in ps.stdout.split() if not r.startswith("vgsmoke-") and r.endswith("|")]
    if strangers:
        refuse(
            f"the daemon has containers that are neither vgsmoke-* nor labelled vigiles.unit: {strangers}"
        )


def unit_of(cid):
    return subprocess.run(
        ["docker", "inspect", "-f", '{{index .Config.Labels "vigiles.unit"}}', cid],
        capture_output=True,
        text=True,
    ).stdout.strip()


def state(cid):
    return (
        subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", cid], capture_output=True, text=True
        ).stdout.strip()
        or "gone"
    )


def wait_gone(cid, secs=15):
    for _ in range(secs * 5):
        if state(cid) == "gone":
            return True
        time.sleep(0.2)
    return False


def unlabelled():
    return sorted(sh("docker", "ps", "-q", "--filter", "name=vgsmoke-ctl-"))


guard()


def project(name):
    return sh("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={name}")


def scope_state(unit):
    return subprocess.run(
        ["systemctl", "--user", "is-active", unit + ".scope"], capture_output=True, text=True
    ).stdout.strip()


work = tempfile.mkdtemp(prefix="vigiles-smoke-")
(Path(work) / "compose.yaml").write_text(
    "services:\n  s:\n    image: busybox:1.37\n    command: sleep 316\n"
)
old, new = "vgsmoke-old", "vgsmoke-new"
compose = f"docker compose -f {work}/compose.yaml"
subprocess.run(f"{compose} -p {old} up -d", shell=True, capture_output=True)
for n in ("vgsmoke-ctl-a", "vgsmoke-ctl-b"):
    subprocess.run(
        ["docker", "run", "-d", "--name", n, "busybox:1.37", "sleep", "317"], capture_output=True
    )
others = unlabelled()
print(f"== mode {MODE}; pre-existing unlabelled containers: {len(others)}", flush=True)
check("setup: the pre-existing compose project is up", len(project(old)) == 1)
check("setup: there are unlabelled containers to protect", len(others) == 2, str(others))


def intact():
    return len(others) == 2 and all(state(c) == "running" for c in others)


try:
    # 0. the user's command (not just the wrapper) runs inside hx-*.scope
    r = call("terminal", {"command": "echo unit=$VIGILES_UNIT cg=$(cat /proc/self/cgroup)"})
    f0 = dict(x.split("=", 1) for x in r["output"].split() if "=" in x)
    check(
        "terminal: the command's own process is in its hx-*.scope",
        f0.get("unit", "").startswith("hx-")
        and f0.get("cg", "").endswith("/" + f0.get("unit", "?") + ".scope"),
        r["output"].strip(),
    )

    # 1. terminal orphan
    r = call(
        "terminal", {"command": "cd /var; sleep 311 >/dev/null 2>&1 & echo unit=$VIGILES_UNIT"}
    )
    unit = r["output"].split("unit=")[1].split()[0]
    time.sleep(0.3)
    if ON:
        check(
            "fg orphan: stopped, ps empty, scope inactive",
            not left(r"^sleep 311$")
            and scope_state(unit) == "inactive"
            and "stopped at the end of the command" in r["output"],
            f"left={left('^sleep 311$')} scope={scope_state(unit)}",
        )
    else:
        check(
            "fg orphan (shadow): left running, says would stop",
            bool(left(r"^sleep 311$")) and "would stop at the end of the command" in r["output"],
            r["output"].strip().replace("\n", " | "),
        )

    # 2. execute_code cell
    r = call(
        "execute_code",
        {"code": "import subprocess\nsubprocess.Popen(['sleep','312'])\nprint('cell ok')"},
    )
    time.sleep(0.3)
    if ON:
        check(
            "cell: nothing left, kernel alive",
            not left(r"^sleep 312$") and KERNEL.poll() is None and "cell ok" in r["output"],
            f"left={left('^sleep 312$')} note={r.get('vigiles')}",
        )
    else:
        check(
            "cell (shadow): left running, says would stop",
            bool(left(r"^sleep 312$"))
            and "would stop at the end of the cell" in (r.get("vigiles") or ""),
            r.get("vigiles"),
        )

    # 3. docker run -d from the terminal and from a cell
    # the shim must label the container while the command still runs; then it must leave by ID, not by "no label found"
    r = call(
        "terminal",
        {
            "command": "id=$(docker run -d busybox:1.37 sleep 313); echo unit=$VIGILES_UNIT id=$id; "
            "echo label=$(docker inspect -f '{{index .Config.Labels \"vigiles.unit\"}}' $id)"
        },
    )
    time.sleep(3)
    fields = dict(x.split("=", 1) for x in r["output"].split() if "=" in x)
    cid = fields.get("id", "")
    check(
        "docker run: the container carried vigiles.unit=<its unit> during the command",
        bool(cid) and bool(fields.get("unit")) and fields.get("label") == fields.get("unit"),
        r["output"].strip().replace("\n", " | "),
    )
    if ON:
        check(
            "docker run: that container (by id) is gone",
            bool(cid) and state(cid) == "gone",
            state(cid),
        )
    else:
        check(
            "docker run (shadow): that container is kept, says would remove",
            state(cid) == "running" and "would remove the container" in r["output"],
            f"{state(cid)} {r['output'].strip()}",
        )
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
    r = call(
        "execute_code",
        {
            "code": "import subprocess\n"
            "i = subprocess.run(['docker','run','-d','busybox:1.37','sleep','314'], capture_output=True, text=True).stdout.strip()\n"
            "l = subprocess.run(['docker','inspect','-f','{{index .Config.Labels \"vigiles.unit\"}}',i], capture_output=True, text=True).stdout.strip()\n"
            "print('id=' + i, 'label=' + l)"
        },
    )
    time.sleep(1)
    fields = dict(x.split("=", 1) for x in r["output"].split() if "=" in x)
    cid = fields.get("id", "")
    check(
        "cell docker run: the container carried a vigiles.unit label during the cell",
        bool(cid) and bool(fields.get("label")),
        r["output"].strip(),
    )
    if ON:
        check(
            "cell docker run: that container (by id) is gone",
            bool(cid) and state(cid) == "gone",
            state(cid),
        )
    else:
        check("cell docker run (shadow): kept", state(cid) == "running", state(cid))
        subprocess.run(["docker", "rm", "-f", cid], capture_output=True)
    check("unlabelled containers intact", intact(), str([state(c) for c in others]))

    # 4. background command with a deadline
    call("terminal", {"command": "VIGILES_MAX_SEC=4 sleep 315", "background": True})
    time.sleep(1)
    check("bg: alive after the call", bool(left(r"^sleep 315$")))
    time.sleep(5)
    if ON:
        check("bg: gone after the deadline", not left(r"^sleep 315$"), str(left("^sleep 315$")))
    else:
        check("bg (shadow): nothing stopped at the deadline", bool(left(r"^sleep 315$")))

    # 5. compose projects
    r = call("terminal", {"command": f"{compose} -p {old} up -d; {compose} -p {new} up -d"})
    time.sleep(4)
    if ON:
        check("compose: the new project is removed", not project(new), str(project(new)))
    else:
        check(
            "compose (shadow): new project kept, says would remove",
            bool(project(new)) and f"would remove compose project {new}" in r["output"],
            r["output"].strip().replace("\n", " | ")[-200:],
        )
    check(
        "compose: the project that existed before is not removed",
        len(project(old)) == 1,
        str(project(old)),
    )
    check("unlabelled containers still intact", intact(), str([state(c) for c in others]))

    # 6. compose run does not mark the project (only up/create do): the project is not taken down
    run = "vgsmoke-run"
    call("terminal", {"command": f"{compose} -p {run} run -d s"})
    time.sleep(4)
    check("compose run: the project is not removed", len(project(run)) == 1, str(project(run)))
    check(
        "unlabelled containers intact after compose run", intact(), str([state(c) for c in others])
    )
finally:
    KERNEL.stdin.close()
    KERNEL.wait()
    subprocess.run(
        f"{compose} -p {old} down -t 0; {compose} -p {new} down -t 0; {compose} -p vgsmoke-run down -t 0",
        shell=True,
        capture_output=True,
    )
    if project("vgsmoke-run"):  # down leaves the one-off containers of `compose run`
        subprocess.run(["docker", "rm", "-f", *project("vgsmoke-run")], capture_output=True)
    subprocess.run(["docker", "rm", "-f", "vgsmoke-ctl-a", "vgsmoke-ctl-b"], capture_output=True)
    subprocess.run(["pkill", "-f", r"^sleep 31[0-9]$"])
    if labelled():
        subprocess.run(["docker", "rm", "-f", *labelled()], capture_output=True)
    subprocess.run(["rm", "-rf", work])

print(f"== mode {MODE}: {'FAILED ' + str(FAILS) if FAILS else 'all green'}")
sys.exit(1 if FAILS else 0)
