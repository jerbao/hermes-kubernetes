from contextlib import contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess

UID = "10000:10000"
MARKER = "hermes-sandbox:"
PROFILE_FILES = {
    "config.json": "config.yaml",
    "features.json": "enabled-features.json",
    "installations.json": "plugins/.install-metadata.json",
}
PERSONA = {"SOUL.md", "AGENTS.md", "USER.md", "TOOLS.md"}


def docker(*args, check=True, **options):
    return subprocess.run(["docker", *args], check=check, text=True, **options)


def image_reference(root, registry=None):
    reference = json.loads((root / "platform.lock.json").read_text())["images"]["hermes"]
    name, digest = reference.split("@")
    if registry:
        name = registry.rstrip("/") + "/" + name.rsplit("/", 1)[1]
    return name + "@" + digest


def key_line(public_key, subnet, sandbox):
    return f'from="{subnet}" {public_key.strip()} {MARKER}{sandbox}\n'


def drop_key(text, sandbox):
    marker = MARKER + sandbox
    return "".join(
        line for line in text.splitlines(keepends=True) if not line.rstrip().endswith(" " + marker)
    )


def authorized_keys():
    return Path.home() / ".ssh/authorized_keys"


@contextmanager
def keys_locked():
    # Lock the .ssh directory: sandboxes from different roots share one authorized_keys.
    path = authorized_keys()
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield path
    finally:
        os.close(fd)


def bridge_subnet():
    out = docker(
        "network",
        "inspect",
        "bridge",
        "--format",
        "{{range .IPAM.Config}}{{.Subnet}} {{end}}",
        capture_output=True,
    ).stdout.split()
    if not out:
        raise RuntimeError("Docker bridge network has no subnet")
    return ",".join(out)


def materialize(root, profile, home, plugins):
    source = root / "customizations" / profile
    if not re.fullmatch(r"[A-Za-z0-9_-]+", profile) or not source.is_dir():
        raise ValueError(f"Unknown profile: {profile}")
    home.mkdir()
    for name in ("plugins", "skills"):
        if (source / name).is_dir():
            shutil.copytree(source / name, home / name, symlinks=False)
    for name, target in PROFILE_FILES.items():
        if (source / name).is_file():
            (home / target).parent.mkdir(parents=True, exist_ok=True)
            if name == "installations.json":
                # Hermes reads only the plugin map here, not the whole recipe.
                recipe = json.loads((source / name).read_text())
                (home / target).write_text(json.dumps(recipe.get("plugins", {})))
            else:
                shutil.copyfile(source / name, home / target)
    for name in PERSONA:
        if (source / "persona" / name).is_file():
            shutil.copyfile(source / "persona" / name, home / name)
    for spec in plugins:
        name, _, directory = spec.partition("=")
        if (
            name in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
            or not directory
            or not Path(directory).is_dir()
        ):
            raise ValueError(f"--plugin expects NAME=DIRECTORY, got: {spec}")
        target = home / "plugins" / name
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(
            directory,
            target,
            symlinks=False,
            ignore=shutil.ignore_patterns("__pycache__", ".env", ".env.*"),
        )


def write_config(home, work, plugins=()):
    path = home / "config.yaml"
    config = json.loads(path.read_text()) if path.is_file() else {}
    config["terminal"] = config.get("terminal") or {}
    config["terminal"].update(
        backend="ssh",
        ssh_host="host.docker.internal",
        ssh_port=22,
        ssh_user=getpass.getuser(),
        ssh_key="/sandbox/key/id",
        cwd=str(work),
    )
    # A plugin under test must run even when the profile disables it.
    section = config.get("plugins") or {}
    config["plugins"] = section
    names = list(dict.fromkeys(spec.partition("=")[0] for spec in plugins))
    enabled = section.get("enabled") or []
    section["disabled"] = [n for n in section.get("disabled") or [] if n not in names]
    section["enabled"] = enabled + [n for n in names if n not in enabled]
    path.write_text(json.dumps(config))


def make_key(directory):
    directory.mkdir()
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(directory / "id")],
        check=True,
    )
    (directory / "id").chmod(0o644)
    return (directory / "id.pub").read_text()


def sandboxes():
    out = docker(
        "ps",
        "-a",
        "--filter",
        "label=hermes.sandbox",
        "--format",
        '{{.Label "hermes.sandbox"}} {{.State}}',
        capture_output=True,
    ).stdout
    return dict(line.split() for line in out.splitlines())


def scratch(root):
    return root / ".local/sandbox"


def checked(sandbox):
    if not re.fullmatch(r"[0-9a-f]{8}", sandbox):
        raise ValueError(f"Invalid sandbox id: {sandbox}")
    return sandbox


@contextmanager
def creation_locked(root):
    # A workspace without a container is stale only if no other up() is still creating it.
    scratch(root).mkdir(parents=True, exist_ok=True)
    with (scratch(root) / "up.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def up(root, profile, plugins, registry):
    with creation_locked(root):
        return create(root, profile, plugins, registry)


def create(root, profile, plugins, registry):
    known = sandboxes()
    for stale in scratch(root).glob("sandbox-*"):
        if stale.name[8:] not in known:
            down(root, stale.name[8:])
    image = image_reference(root, registry)
    if docker("image", "inspect", image, check=False, capture_output=True).returncode:
        docker("pull", image, capture_output=True)
    sandbox = secrets.token_hex(4)
    workspace = scratch(root) / f"sandbox-{sandbox}"
    try:
        workspace.mkdir(parents=True, mode=0o700)
        work = workspace / "work"
        work.mkdir()
        materialize(root, profile, workspace / "home", plugins)
        write_config(workspace / "home", work, plugins)
        public = make_key(workspace / "key")
        (workspace / "image").write_text(image)
        subprocess.run(["chmod", "-R", "a+rwX", workspace / "home"], check=True)
        subnet = bridge_subnet()
        with keys_locked() as path, path.open("a+b") as keys:
            keys.seek(0)
            existing = keys.read()
            # Without a final newline the entry would join the last key, and down() drops whole lines.
            separator = "\n" if existing and not existing.endswith(b"\n") else ""
            keys.write((separator + key_line(public, subnet, sandbox)).encode())
        docker(
            "run",
            "-d",
            "--name",
            f"hermes-sandbox-{sandbox}",
            "--label",
            f"hermes.sandbox={sandbox}",
            "--user",
            UID,
            "--add-host=host.docker.internal:host-gateway",
            "--entrypoint",
            "sleep",
            "-v",
            f"{workspace / 'home'}:/sandbox/home:z",
            "-v",
            f"{workspace / 'key'}:/sandbox/key:z,ro",
            "-e",
            "HERMES_HOME=/sandbox/home",
            image,
            "infinity",
            capture_output=True,
        )
    except BaseException:
        down(root, sandbox)
        raise
    return sandbox


def down(root, sandbox):
    docker("rm", "-f", f"hermes-sandbox-{sandbox}", check=False, capture_output=True)
    workspace = scratch(root) / f"sandbox-{sandbox}"
    image = workspace / "image"
    if (workspace / "home").exists() and image.is_file():
        docker(
            "run",
            "--rm",
            "--user",
            "0",
            "--entrypoint",
            "rm",
            "-v",
            f"{workspace}:/w:z",
            image.read_text(),
            "-rf",
            "/w/home",
            check=False,
            capture_output=True,
        )
    shutil.rmtree(workspace, ignore_errors=True)
    # no .ssh: nothing to lock or read, as before the lock existed
    if not authorized_keys().parent.is_dir():
        return
    with keys_locked() as path:
        if path.is_file():
            text = path.read_text()
            kept = drop_key(text, sandbox)
            if kept != text:
                # sshd may read mid-write: swap whole file; a fixed tmp name is safe under the lock.
                # A symlinked authorized_keys keeps its link: the swap happens at the target.
                target = path.resolve()
                tmp = target.with_name(target.name + ".tmp")
                with open(tmp, "w") as out:
                    out.write(kept)
                    out.flush()
                    os.fsync(out.fileno())
                shutil.copymode(target, tmp)
                os.replace(tmp, target)
                dirfd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(dirfd)
                finally:
                    os.close(dirfd)


def resolve(root, sandbox):
    running = [name for name, state in sandboxes().items() if state == "running"]
    if sandbox:
        return checked(sandbox)
    if len(running) != 1:
        raise ValueError(f"Expected one running sandbox, found {len(running)}: pass --id")
    return running[0]


def dispatch(
    root, action, scenario=None, profile="default", plugins=(), registry=None, sandbox=None
):
    if action == "up":
        print(up(root, profile, list(plugins), registry))
        return 0
    if action == "down":
        if sandbox:
            down(root, checked(sandbox))
            return 0
        with creation_locked(root):
            found = list(sandboxes())
            if len(found) > 1:
                raise ValueError("Several sandboxes exist: pass --id")
            # A container removed by hand still leaves its key and workspace behind.
            stale = [path.name[8:] for path in scratch(root).glob("sandbox-*")]
            for name in dict.fromkeys(found + stale):
                down(root, name)
        return 0
    from hermes_kubernetes.sandbox.scenario import run

    return run(root, resolve(root, sandbox), scenario)
