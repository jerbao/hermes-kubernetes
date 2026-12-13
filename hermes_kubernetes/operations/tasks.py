"""Pod-side work the terminal asks for by name; the code is this image's, never the client's."""

import sys as _sys
from pathlib import Path as _Path

if __name__ == "__main__" and "__file__" in globals():
    _sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
import hashlib
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath

REQUEST = re.compile(r"state/versioning/request-[0-9a-f]{32}\.tmp")
FIXTURE = re.compile(r"skills/((?:versioning|timer)-acceptance-[0-9a-f]{32})/SKILL\.md")
SOURCE = Path("/opt/hermes")


def inside(home, relative):
    if not isinstance(relative, str):
        raise ValueError("path-required")
    relative = PurePosixPath(relative)
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise ValueError("path-outside-home")
    path = home
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("symlink-in-path")
    return path


def received(home, payload, key):
    # Large maps travel as an uploaded file; a request frame is capped at 1 MiB.
    if "request" not in payload:
        return payload[key]
    if not isinstance(payload["request"], str) or not REQUEST.fullmatch(payload["request"]):
        raise ValueError("invalid-request-path")
    path = inside(home, payload["request"])
    try:
        return json.loads(path.read_text())
    finally:
        path.unlink(missing_ok=True)


def versioning_capture(home, payload):
    from hermes_kubernetes.state.versioning import capture

    return capture(home, known=received(home, payload, "known"))


def versioning_apply(home, payload):
    from hermes_kubernetes.state.versioning import apply

    return apply(home, received(home, payload, "changes"))


def fixture_mkdir(home, payload):
    inside(home, payload.get("path")).mkdir(parents=True, exist_ok=True, mode=0o700)
    return {"created": True}


def fixture_remove(home, payload):
    match = FIXTURE.fullmatch(str(payload.get("path")))
    if not match:
        raise ValueError("not-an-owned-fixture")
    path = inside(home, match[0])
    if not path.exists():
        if payload.get("sha256"):
            raise ValueError("fixture-missing")
        return {"removed": False}
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if payload.get("sha256", actual) != actual or match[1].encode() not in data:
        raise ValueError("fixture-changed")
    path.unlink()
    path.parent.rmdir()
    return {"removed": True}


def env_inventory(home, payload):
    roots = {"default": home}
    roots.update(
        {
            p.name: p
            for p in (home / "profiles").iterdir()
            if p.is_dir() and not p.is_symlink() and (p / "config.yaml").is_file()
        }
    )
    identities, valid = [], True
    for root in roots.values():
        path = root / ".env"
        valid = valid and path.is_file() and not path.is_symlink()
        if path.is_file():
            identities.append((path.stat().st_dev, path.stat().st_ino))
    return {
        "profiles": sorted(roots),
        "independent_envs": valid and len(set(identities)) == len(roots),
        "private_vault_present": (home / "state/versioning/secrets.json").is_file(),
    }


def pm_restore(home, payload):
    sys.path.insert(1, str(SOURCE))
    from pm.environments import install_state_dir, runtime_facts_path

    facts = runtime_facts_path(SOURCE)
    record = json.loads(facts.read_text())["packages"]["venv"]
    active = Path(record["environment"]).parent.resolve()
    generations = []
    for generation in (install_state_dir(SOURCE) / "environments").iterdir():
        lock = generation / "workspace/uv.lock"
        if lock.is_file():
            generations.append(
                {
                    "name": generation.name,
                    "active": generation.resolve() == active,
                    "mtime": generation.stat().st_mtime,
                    "lock": hashlib.sha256(lock.read_bytes()).hexdigest(),
                    "packages": len(
                        list((generation / "venv/lib").glob("python*/site-packages/*.dist-info"))
                    ),
                }
            )
    report = {
        "active": active.name,
        "extras": record["extras"],
        "generations": sorted(generations, key=lambda item: item["mtime"], reverse=True),
    }
    generation_id = payload.get("generation")
    if generation_id is None:
        return report
    if not isinstance(generation_id, str) or not re.fullmatch("[a-f0-9]{32}", generation_id):
        raise ValueError("invalid-generation")
    selection = received(home, payload, "selection")
    original, features = selection["original"], selection["features"]
    from pm.features import write_features
    from pm.lock import Facts
    from pm.packages import Venv
    from pm.workspace import enabled_member_dirs

    generation = install_state_dir(SOURCE) / "environments" / generation_id
    lock = generation / "workspace/uv.lock"
    expected = (
        original["lock"]
        .replace("${HERMES_HOME}", str(home))
        .replace("${HERMES_SOURCE}", str(SOURCE))
    )
    if lock.read_text() != expected:
        raise ValueError("Generation does not match prior dependency lock")
    if not (generation / "venv/bin/python").is_file():
        raise ValueError("Generation has no Python")
    private = home / "state/versioning/selection-recovery-preimage.json"
    private.write_bytes(facts.read_bytes())
    private.chmod(0o600)
    Facts(facts).record_state(
        "venv",
        Venv().expected_stamp(original["extras"], plugin_dirs=enabled_member_dirs()),
        original["extras"],
        environment=generation / "venv",
        resolved_lock=lock,
    )
    write_features(features["extras"], home)
    report["restored"] = {"generation": generation_id, "extras": original["extras"]}
    return report


def native_lock(home, payload):
    import shutil
    import tempfile

    sys.path.insert(1, str(SOURCE))
    from hermes_kubernetes.runtime.dependencies import prepare_store
    from hermes_kubernetes.state.versioning import restore_python_installation
    from pm.environments import runtime_facts_path

    live = runtime_facts_path(SOURCE)
    before = live.read_bytes() if live.exists() else None
    isolated = Path(tempfile.mkdtemp(prefix="hermes-native-lock-")).resolve()
    previous = os.environ.get("HERMES_RUNTIME_DIR")
    try:
        (isolated / "config.yaml").write_text("plugins: {}\n")
        os.environ["HERMES_RUNTIME_DIR"] = str(prepare_store(isolated))
        record = {
            "schema": 1,
            "extras": [],
            "lock": (SOURCE / "uv.lock").read_text(),
            "members": {},
        }
        restore_python_installation(isolated, record, SOURCE)
        key = hashlib.sha256(str(SOURCE.resolve()).encode()).hexdigest()[:16]
        facts = json.loads((isolated / "installs" / key / "facts.json").read_text())
        facts = facts["packages"]["venv"]
        if not Path(facts["environment"], "bin/python").is_file():
            raise ValueError("native-environment-missing")
        if Path(facts["resolved_lock"]).read_text() != record["lock"]:
            raise ValueError("frozen-lock-changed")
        if (live.read_bytes() if live.exists() else None) != before:
            raise ValueError("production-facts-changed")
        return {
            "passed": True,
            "frozen_lock_preserved": True,
            "production_facts_unchanged": True,
            "native_pm_environment_verified": True,
        }
    finally:
        if previous is None:
            os.environ.pop("HERMES_RUNTIME_DIR", None)
        else:
            os.environ["HERMES_RUNTIME_DIR"] = previous
        shutil.rmtree(isolated)


TASKS = {
    "versioning-capture": versioning_capture,
    "versioning-apply": versioning_apply,
    "pm-restore": pm_restore,
    "native-lock": native_lock,
    "fixture-mkdir": fixture_mkdir,
    "fixture-remove": fixture_remove,
    "env-inventory": env_inventory,
}


def main():
    payload = json.load(sys.stdin)
    print(json.dumps(TASKS[sys.argv[1]](Path(os.environ["HERMES_HOME"]), payload)))


if __name__ == "__main__":
    main()
