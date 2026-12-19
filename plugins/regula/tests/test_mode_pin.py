"""regula: mode() pins OFF/SHADOW on the first read; only /regula (_set_mode) moves the pin."""

import importlib.util
import stat
import sys
import threading

from test_hooks import PLUGIN, hooks  # noqa: F401  (fixture)
from test_mode_switch import audit_lines, regula_dir  # noqa: F401  (fixture)


def changes(regula_dir):
    return [(r["reason"], r["tool"]) for r in audit_lines(regula_dir) if r["reason"] == "outside_change"]


def test_first_read_with_off_present_is_off(hooks, regula_dir):
    (regula_dir / "OFF").write_text("")
    assert hooks.mode() == "off"
    assert changes(regula_dir) == []


def test_off_touched_after_the_first_read_is_ignored_and_audited_once(hooks, regula_dir):
    assert hooks.mode() == "on"
    (regula_dir / "OFF").write_text("")
    assert hooks.mode() == "on"
    assert hooks.mode() == "on"
    assert changes(regula_dir) == [("outside_change", "OFF")]


def test_shadow_touched_after_the_first_read_is_ignored_and_audited_once(hooks, regula_dir):
    assert hooks.mode() == "on"
    (regula_dir / "SHADOW").write_text("")
    assert hooks.mode() == "on" and hooks.mode() == "on"
    assert changes(regula_dir) == [("outside_change", "SHADOW")]


def test_set_mode_off_writes_a_private_file_in_a_private_folder(hooks, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "fresh"))
    hooks._set_mode("off")
    folder = tmp_path / "fresh" / "regula"
    assert hooks.mode() == "off"
    assert stat.S_IMODE((folder / "OFF").stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_set_mode_tightens_an_existing_loose_file(hooks, regula_dir):
    (regula_dir / "OFF").write_text("")
    (regula_dir / "OFF").chmod(0o644)
    hooks._set_mode("off")
    assert stat.S_IMODE((regula_dir / "OFF").stat().st_mode) == 0o600


def test_set_mode_on_after_shadow_removes_shadow(hooks, regula_dir):
    hooks._set_mode("shadow")
    assert hooks.mode() == "shadow" and (regula_dir / "SHADOW").exists()
    hooks._set_mode("on")
    assert hooks.mode() == "on" and not (regula_dir / "SHADOW").exists()
    assert changes(regula_dir) == []


def test_set_mode_shadow_removes_off(hooks, regula_dir):
    hooks._set_mode("off")
    hooks._set_mode("shadow")
    assert hooks.mode() == "shadow"
    assert not (regula_dir / "OFF").exists() and (regula_dir / "SHADOW").exists()


def test_trust_json_edited_on_disk_is_audited(hooks, regula_dir):
    assert hooks.hooks._read() == {}
    (regula_dir / "trust.json").write_text('{"x": true}')
    assert hooks.hooks._read() == {}
    assert changes(regula_dir) == [("outside_change", "trust.json")]


def test_a_new_import_reads_the_disk_again(hooks, regula_dir):
    # accepted ceiling: the pin lives in the process, so a restart (or a second import) trusts the disk
    assert hooks.mode() == "on"
    (regula_dir / "OFF").write_text("")
    assert hooks.mode() == "on"
    spec = importlib.util.spec_from_file_location("regula_pkg2", PLUGIN / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN)])
    fresh = importlib.util.module_from_spec(spec)
    sys.modules["regula_pkg2"] = fresh
    try:
        spec.loader.exec_module(fresh)
        assert fresh.mode() == "off"
    finally:
        del sys.modules["regula_pkg2"]


def test_two_threads_racing_on_the_first_read_get_one_pin(hooks, regula_dir, monkeypatch):
    gate, seen = threading.Barrier(2, timeout=5), []

    def disk(base):
        seen.append(1)
        out = (len(seen) == 1, False)  # the first reader sees OFF, the second sees nothing
        if len(seen) <= 2:
            gate.wait()
        return out

    monkeypatch.setattr(hooks, "_disk", disk)
    results = []
    threads = [threading.Thread(target=lambda: results.append(hooks.mode())) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert len(results) == 2 and results[0] == results[1]
    assert len(hooks._MODE_PIN) == 1
