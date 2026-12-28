"""Seed PM's writable tool store from verified tools already shipped in the image."""

import fcntl
import json
import os
from pathlib import Path
import tempfile


def prepare_store(home, packaged=Path("/opt/hermes/tools")):
    store = home / "tools"
    store.mkdir(mode=0o700, exist_ok=True)
    with (store / ".seed.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        baseline = packaged.parent / "enabled-features.json"
        selected = home / baseline.name
        if baseline.is_file() and not selected.exists():
            features = json.loads(baseline.read_text())
            if (
                features.get("schema") != 1
                or not isinstance(features.get("extras"), list)
                or any(not isinstance(extra, str) for extra in features["extras"])
            ):
                raise ValueError("Invalid packaged feature baseline")
            with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as handle:
                json.dump(features, handle)
                temporary = Path(handle.name)
            temporary.chmod(0o600)
            temporary.replace(selected)
        source = json.loads((packaged / "facts.json").read_text())
        target = store / "facts.json"
        facts = (
            json.loads(target.read_text())
            if target.exists()
            else {"schema": source["schema"], "packages": {}}
        )
        for name, record in source["packages"].items():
            if "entry" not in record:
                # State records (the image's venv selection) carry no files to link.
                extras = record.get("extras")
                if (
                    not isinstance(record.get("stamp"), str)
                    or not isinstance(extras, list)
                    or any(not isinstance(extra, str) for extra in extras)
                ):
                    raise ValueError("Invalid packaged state record")
                if facts["packages"].get(name) is None:
                    facts["packages"][name] = record
                continue
            entry = record["entry"]
            if not entry or Path(entry).name != entry or not (packaged / entry).is_dir():
                raise ValueError("Invalid packaged tool record")
            image, destination = packaged / entry, store / entry
            current = facts["packages"].get(name) or {}
            # PM only accepts the exact pin of the image's lock, so any other selection reads as missing.
            differs = any(
                current.get(k) != record.get(k) for k in ("version", "target", "artifacts")
            )
            if differs and destination.resolve() != image.resolve():
                if destination.is_symlink():
                    destination.unlink()
                elif destination.exists():
                    destination.rename(Path(tempfile.mkdtemp(prefix=".aside-", dir=store)) / entry)
            if not destination.exists() and not destination.is_symlink():
                destination.symlink_to(image, target_is_directory=True)
            if differs:
                if current:
                    older = [{k: v for k, v in current.items() if k != "previous"}]
                    older += current.get("previous", [])
                    record = {**record, "previous": [o for o in older if o.get("entry") != entry]}
                facts["packages"][name] = record
        with tempfile.NamedTemporaryFile(mode="w", dir=store, delete=False) as handle:
            json.dump(facts, handle)
            temporary = Path(handle.name)
        temporary.chmod(0o600)
        temporary.replace(target)
    return store
