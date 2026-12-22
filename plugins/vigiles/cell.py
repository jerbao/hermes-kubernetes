def cell(name, mode, home):
    """Run in the execute_code kernel at the start of a cell: what the cell starts lands in <scope>/<name>."""
    import os
    import re
    import subprocess
    import sys
    import time

    def group():
        with open("/proc/self/cgroup") as f:
            return f.read().split("::", 1)[1].strip()

    try:
        here = group()
        base = here.rsplit("/", 1)[0] if re.search(r"/hx-c-[0-9a-f]+$", here) else here
        if not re.search(r"/hx-k-\d+\.scope$", base):
            unit = "hx-k-%d.scope" % os.getpid()
            # Delegate: the user may create the per-cell groups under the kernel's scope
            subprocess.run(
                [
                    "busctl",
                    "--user",
                    "call",
                    "org.freedesktop.systemd1",
                    "/org/freedesktop/systemd1",
                    "org.freedesktop.systemd1.Manager",
                    "StartTransientUnit",
                    "ssa(sv)a(sa(sv))",
                    unit,
                    "fail",
                    "3",
                    "PIDs",
                    "au",
                    "1",
                    str(os.getpid()),
                    "Delegate",
                    "b",
                    "true",
                    "CollectMode",
                    "s",
                    "inactive-or-failed",
                    "0",
                ],
                capture_output=True,
                timeout=10,
            )
            for _ in range(100):
                if group().endswith("/" + unit):
                    break
                time.sleep(0.01)
            base = group()
            if not base.endswith("/" + unit):
                print(
                    "vigiles: could not start %s; this cell runs unwatched" % unit, file=sys.stderr
                )
                return
        os.mkdir("/sys/fs/cgroup%s/%s" % (base, name))
        with open("%s/cells/%s.cell" % (home, name), "w") as f:
            f.write("%d %s\n" % (os.getpid(), base))
        with open("/sys/fs/cgroup%s/%s/cgroup.procs" % (base, name), "w") as f:
            f.write("0")
        old = os.environ.get("PATH", "")  # process env: this runs in the kernel, not in the gateway
        path = re.sub(r":[^:]*/vigiles/[^:]*/bin(?=:)", "", ":" + old + ":").strip(":")
        os.environ.update(  # process env
            PATH=home + "/bin:" + path, VIGILES_UNIT=name, VIGILES_MODE=mode, VIGILES_DIR=home
        )
    except Exception as exc:
        print("vigiles: this cell runs unwatched: %r" % exc, file=sys.stderr)
