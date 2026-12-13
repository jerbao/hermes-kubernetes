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
guards.trailing_amp_background_command = lambda c: c.rstrip()[:-1] if c.rstrip().endswith("&") and c.count("&") == 1 else None
cfg = types.ModuleType("agent.secret_scope")
cfg.get_secret = lambda name: MODE if name == "VIGILES_MODE" else None
sys.modules.update({"tools": types.ModuleType("tools"), "tools.terminal_tool": tt, "tools.terminal_tool_guards": guards,
                    "agent": types.ModuleType("agent"), "agent.secret_scope": cfg})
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
        p = subprocess.Popen(["bash", "-c", cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return json.dumps({"output": "", "pid": p.pid})
    q = cmd.replace("'", "'\\''")
    done = subprocess.run(["bash", "-c", f"eval '{q}'"], capture_output=True, text=True, timeout=120)
    return json.dumps({"output": done.stdout + done.stderr, "exit_code": done.returncode})


KERNEL = subprocess.Popen([sys.executable, "-u", "-c",
                           "import sys,json\nG={}\nfor l in sys.stdin:\n  exec(json.loads(l),G); print('DONE',flush=True)"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)


def cell(args):
    KERNEL.stdin.write(json.dumps(args["code"]) + "\n")
    KERNEL.stdin.flush()
    out = []
    while (line := KERNEL.stdout.readline()) and line.strip() != "DONE":
        out.append(line)
    return json.dumps({"status": "success", "output": "".join(out)})


def call(tool, args):
    return json.loads(vigiles.tool_execution(tool_name=tool, args=args, session_id="smoke", task_id="",
                                             next_call=terminal if tool == "terminal" else cell))


def left(pattern):
    return sh("pgrep", "-f", pattern)


def labelled():
    return sh("docker", "ps", "-aq", "--filter", "label=vigiles.unit")


def unlabelled():
    names = sh("docker", "ps", "--format", "{{.ID}}={{.Names}}")
    return sorted(i for i, n in (x.split("=", 1) for x in names) if n.startswith(("krosm-", "hermes-sandbox-", "vgsmoke-ctl")))


def project(name):
    return sh("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={name}")


def scope_state(unit):
    return subprocess.run(["systemctl", "--user", "is-active", unit + ".scope"], capture_output=True, text=True).stdout.strip()


work = tempfile.mkdtemp(prefix="vigiles-smoke-")
(Path(work) / "compose.yaml").write_text("services:\n  s:\n    image: busybox:1.37\n    command: sleep 316\n")
old, new = "vgsmoke-old", "vgsmoke-new"
compose = f"docker compose -f {work}/compose.yaml"
subprocess.run(f"{compose} -p {old} up -d", shell=True, capture_output=True)
subprocess.run(["docker", "run", "-d", "--name", "vgsmoke-ctl", "busybox:1.37", "sleep", "317"], capture_output=True)
others = unlabelled()
print(f"== mode {MODE}; pre-existing unlabelled containers: {len(others)}", flush=True)
check("setup: the pre-existing compose project is up", len(project(old)) == 1)
check("setup: there are unlabelled containers to protect", len(others) >= 2, str(len(others)))

try:
    # 1. terminal orphan
    r = call("terminal", {"command": "cd /var; sleep 311 >/dev/null 2>&1 & echo unit=$VIGILES_UNIT"})
    unit = r["output"].split("unit=")[1].split()[0]
    time.sleep(0.3)
    if ON:
        check("fg orphan: stopped, ps empty, scope inactive",
              not left(r"^sleep 311$") and scope_state(unit) == "inactive" and "stopped at the end of the command" in r["output"],
              f"left={left('^sleep 311$')} scope={scope_state(unit)}")
    else:
        check("fg orphan (shadow): left running, says would stop", bool(left(r"^sleep 311$")) and "would stop at the end of the command" in r["output"],
              r["output"].strip().replace("\n", " | "))

    # 2. execute_code cell
    r = call("execute_code", {"code": "import subprocess\nsubprocess.Popen(['sleep','312'])\nprint('cell ok')"})
    time.sleep(0.3)
    if ON:
        check("cell: nothing left, kernel alive", not left(r"^sleep 312$") and KERNEL.poll() is None and "cell ok" in r["output"],
              f"left={left('^sleep 312$')} note={r.get('vigiles')}")
    else:
        check("cell (shadow): left running, says would stop", bool(left(r"^sleep 312$")) and "would stop at the end of the cell" in (r.get("vigiles") or ""),
              r.get("vigiles"))

    # 3. docker run -d from the terminal and from a cell
    r = call("terminal", {"command": "docker run -d busybox:1.37 sleep 313 >/dev/null; echo started"})
    time.sleep(3)
    if ON:
        check("docker run: no labelled container left", not labelled(), str(labelled()))
    else:
        check("docker run (shadow): labelled container kept, says would remove", len(labelled()) == 1 and "would remove the container" in r["output"],
              f"{labelled()} {r['output'].strip()}")
        subprocess.run(["docker", "rm", "-f", *labelled()], capture_output=True)
    r = call("execute_code", {"code": "import subprocess\nsubprocess.run(['docker','run','-d','busybox:1.37','sleep','314'], capture_output=True)\nprint('c2')"})
    time.sleep(1)
    if ON:
        check("cell docker run: no labelled container left", not labelled(), str(labelled()))
    else:
        check("cell docker run (shadow): kept, says would remove", len(labelled()) == 1, f"{labelled()}")
        subprocess.run(["docker", "rm", "-f", *labelled()], capture_output=True)
    check("unlabelled containers intact", all(c in unlabelled() for c in others))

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
        check("compose (shadow): new project kept, says would remove", bool(project(new)) and f"would remove compose project {new}" in r["output"],
              r["output"].strip().replace("\n", " | ")[-200:])
    check("compose: the project that existed before is not removed", len(project(old)) == 1, str(project(old)))
    check("unlabelled containers still intact", all(c in unlabelled() for c in others))
finally:
    KERNEL.stdin.close()
    KERNEL.wait()
    subprocess.run(f"{compose} -p {old} down -t 0; {compose} -p {new} down -t 0", shell=True, capture_output=True)
    subprocess.run(["docker", "rm", "-f", "vgsmoke-ctl"], capture_output=True)
    subprocess.run(["pkill", "-f", r"^sleep 31[0-9]$"])
    if labelled():
        subprocess.run(["docker", "rm", "-f", *labelled()], capture_output=True)
    subprocess.run(["rm", "-rf", work])

print(f"== mode {MODE}: {'FAILED ' + str(FAILS) if FAILS else 'all green'}")
sys.exit(1 if FAILS else 0)
