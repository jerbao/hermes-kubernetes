"""Seed PM's writable tool store from verified tools already shipped in the image."""

import fcntl
import json
import os
from pathlib import Path
import tempfile


def _select(record, current):
    # The core's lock pins the image's tools, so a selection kept from another release fails its check.
    if not isinstance(current, dict):
        return record
    if all(
        current.get(key) == record.get(key) for key in ("entry", "version", "target", "artifacts")
    ):
        return current
    # Same rules as PM's _with_history: "previous" holds the entries that other installs still pin.
    ours = list(record.get("owners") or ())
    owners = list(ours)
    history = {}
    previous = current.get("previous")
    for row in (current, *(previous if isinstance(previous, list) else ())):
        if not isinstance(row, dict) or not isinstance(row.get("entry"), str):
            continue
        claims = row.get("owners")
        others = (
            [owner for owner in claims if owner not in ours] if isinstance(claims, list) else []
        )
        if not others:
            continue
        if row["entry"] == record["entry"]:
            owners += [owner for owner in others if owner not in owners]
            continue
        kept = {key: value for key, value in row.items() if key != "previous"}
        history.setdefault(row["entry"], {**kept, "owners": others})
    selected = {**record, "owners": owners} if owners else dict(record)
    if history:
        selected["previous"] = list(history.values())
    return selected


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
                facts["packages"].setdefault(name, record)
                continue
            entry = record["entry"]
            if not entry or Path(entry).name != entry or not (packaged / entry).is_dir():
                raise ValueError("Invalid packaged tool record")
            destination = store / entry
            current = facts["packages"].get(name)
            chosen = _select(record, current)
            if chosen is not current and destination.is_dir() and not destination.is_symlink():
                # The new record must not describe older files; PM's gc collects ".staging-*".
                aside = Path(tempfile.mkdtemp(prefix=".staging-", dir=store))
                destination.rename(aside / entry)
            if not destination.exists() and not destination.is_symlink():
                destination.symlink_to(packaged / entry, target_is_directory=True)
            facts["packages"][name] = chosen
        with tempfile.NamedTemporaryFile(mode="w", dir=store, delete=False) as handle:
            json.dump(facts, handle)
            temporary = Path(handle.name)
        temporary.chmod(0o600)
        temporary.replace(target)
    return store
