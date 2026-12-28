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
# set by smoke_terminal.sh: the install, the project marks and the reap timers live there, never in ~/.local/state
STATE = os.environ.get("XDG_STATE_HOME", "")
sock_dir = os.path.dirname(os.environ["DOCKER_HOST"][len("unix://") :])
if not STATE.startswith(sock_dir + "/"):
    refuse("XDG_STATE_HOME must be the smoke's own (run tests/vigiles/smoke_terminal.sh)")
VDIR = Path(STATE, "vigiles", vigiles._TAG)
TIMER = f"vigiles-reap-{vigiles._TAG}"


def stop_timer():
    subprocess.run(
        ["systemctl", "--user", "stop", TIMER + ".timer", TIMER + ".service"], capture_output=True
    )


def timer_state():
    return sh("systemctl", "--user", "is-active", TIMER + ".timer")


def reap():
    """The timer's job, run now: DOCKER_HOST is the isolated daemon guard() checked."""
    done = subprocess.run([str(VDIR / "reap")], capture_output=True, text=True, timeout=60)
    print(f"-- reap rc={done.returncode} {done.stdout.strip()} {done.stderr.strip()}", flush=True)
    return done.returncode


def until_of(cid):
    out = sh("docker", "inspect", "-f", '{{index .Config.Labels "vigiles.until"}}', cid)
    return int(out[0]) if out else 0


def period(cid):
    made = sh("docker", "inspect", "-f", "{{.Created}}", cid)
    return until_of(cid) - int(sh("date", "-d", made[0], "+%s")[0]) if made else 0


def project(name):
    return sh("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={name}")


def scope_state(unit):
    return subprocess.run(
        ["systemctl", "--user", "is-active", unit + ".scope"], capture_output=True, text=True
    ).stdout.strip()


work = tempfile.mkdtemp(prefix="vigiles-smoke-")
(Path(work) / "compose.yaml").write_text(
    "services:\n  s:\n    image: busybox:1.37\n    command: sleep 316\n"
    "    volumes: [data:/data]\nvolumes:\n  data: {}\n"
)
old, new, short = "vgsmoke-old", "vgsmoke-new", "vgsmoke-short"
KEEP = 20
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

    # 3. docker run -d from the terminal and from a cell: outlives the command, leaves at its deadline
    def fields(r):
        return dict(x.split("=", 1) for x in r["output"].split() if "=" in x)

    def run_in_terminal(prefix):
        return call(
            "terminal",
            {
                "command": f"id=$({prefix}docker run -d busybox:1.37 sleep 313); echo unit=$VIGILES_UNIT id=$id; "
                "echo label=$(docker inspect -f '{{index .Config.Labels \"vigiles.unit\"}}' $id)"
            },
        )

    def run_in_cell(env):
        return call(
            "execute_code",
            {
                "code": "import os, subprocess\n"
                f"i = subprocess.run(['docker','run','-d','busybox:1.37','sleep','314'], capture_output=True, text=True, env=dict(os.environ, **{env!r})).stdout.strip()\n"
                "l = subprocess.run(['docker','inspect','-f','{{index .Config.Labels \"vigiles.unit\"}}',i], capture_output=True, text=True).stdout.strip()\n"
                "print('id=' + i, 'label=' + l)"
            },
        )

    r = run_in_terminal("")
    f = fields(r)
    cid = f.get("id", "")
    cell_f = fields(run_in_cell({}))
    cell_cid = cell_f.get("id", "")
    time.sleep(3)
    check(
        "docker run: the container carried vigiles.unit=<its unit> during the command",
        bool(cid) and bool(f.get("unit")) and f.get("label") == f.get("unit"),
        r["output"].strip().replace("\n", " | "),
    )
    check(
        "cell docker run: the container carried a vigiles.unit label during the cell",
        bool(cell_cid) and bool(cell_f.get("label")),
        str(cell_f),
    )
    check("docker run: that container outlives the command", state(cid) == "running", state(cid))
    check(
        "cell docker run: that container outlives the cell",
        state(cell_cid) == "running",
        state(cell_cid),
    )
    if ON:
        for name, c in (("docker run", cid), ("cell docker run", cell_cid)):
            check(f"{name}: vigiles.until is 3 days out", abs(period(c) - 259200) <= 5, str(period(c)))
        check(
            "reap timer: active, running the smoke's own reap",
            timer_state() == ["active"]
            and str(VDIR / "reap")
            in " ".join(sh("systemctl", "--user", "show", "-p", "ExecStart", TIMER + ".service")),
            str(timer_state()),
        )
        shorts = [
            fields(run_in_terminal(f"VIGILES_KEEP_SEC={KEEP} ")).get("id", ""),
            fields(run_in_cell({"VIGILES_KEEP_SEC": str(KEEP)})).get("id", ""),
        ]
        check("reap before the deadline: rc 0", reap() == 0)
        check(
            "reap before the deadline: short-lived containers still running",
            all(state(c) == "running" for c in shorts),
            str([state(c) for c in shorts]),
        )
        time.sleep(max(0, max(until_of(c) for c in shorts) - time.time()) + 1.5)
        check("reap after the deadline: rc 0", reap() == 0)
        check(
            "reap after the deadline: terminal and cell containers gone",
            all(state(c) == "gone" for c in shorts),
            str([state(c) for c in shorts]),
        )
        check(
            "reap: containers inside their period stay",
            state(cid) == "running" and state(cell_cid) == "running",
        )
    else:
        check(
            "docker run (shadow): says would remove, no vigiles.until",
            "would remove the container" in r["output"]
            and until_of(cid) == 0
            and until_of(cell_cid) == 0,
            r["output"].strip().replace("\n", " | "),
        )
        check("shadow: no reap timer", timer_state() != ["active"], str(timer_state()))
    subprocess.run(["docker", "rm", "-f", cid, cell_cid], capture_output=True)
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

    # 5. compose: a foreground `up -d` outlives the command; only a new project gets a deadline
    r = call(
        "terminal",
        {
            "command": f"{compose} -p {new} up -d; VIGILES_KEEP_SEC={KEEP} {compose} -p {short} up -d; "
            f"VIGILES_KEEP_SEC={KEEP} {compose} -p {old} up -d"
        },
    )
    time.sleep(4)
    marks = Path(STATE, "vigiles", "projects")
    for name in (old, new, short):
        check(f"compose: {name} is up after the command", len(project(name)) == 1, str(project(name)))
    if ON:
        check(
            "compose: only the new projects are marked, each with its period",
            {p.name: p.read_text() for p in marks.glob("*")}
            == {new: "259200\n", short: f"{KEEP}\n"},
            str(sorted(p.name for p in marks.glob("*"))),
        )
        time.sleep(KEEP)
        check("compose reap: rc 0", reap() == 0)
        check("compose reap: the expired project is removed", not project(short), str(project(short)))
        check(
            "compose reap: its network is removed",
            not sh(
                "docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={short}"
            ),
        )
        check("compose reap: its volume stays", f"{short}_data" in sh("docker", "volume", "ls", "-q"))
        check("compose reap: the project inside its period stays", len(project(new)) == 1)
    else:
        check(
            "compose (shadow): says would remove, marks nothing",
            f"would remove compose project {new}" in r["output"] and not marks.exists(),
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
    stop_timer()
    KERNEL.stdin.close()
    KERNEL.wait()
    subprocess.run(
        "; ".join(f"{compose} -p {p} down -v -t 0" for p in (old, new, short, "vgsmoke-run")),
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
