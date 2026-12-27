import errno
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

from hermes_kubernetes.source import editable
from hermes_kubernetes.source.editable import (
    RETRY_SECONDS,
    SourceUpdateError,
    ensure,
    refresh,
    running_processes,
    status,
)
from hermes_kubernetes.source.patches import export
from hermes_kubernetes.source.tree import fingerprint
from hermes_kubernetes.source.upstream import checkout, git as source_git, inputs_digest
from tests.source.test_upstream_source import fixture, git


def advance(upstream, project):
    (upstream / "extra.py").write_text("print('new-release')\n")
    git(upstream, "commit", "-qam", "new upstream release")
    lock = json.loads((project / "upstream.lock.json").read_text())
    lock["revision"] = git(upstream, "rev-parse", "HEAD")
    (project / "upstream.lock.json").write_text(json.dumps(lock))
    return lock["revision"]


class WindowsTests(unittest.TestCase):
    def test_processes_match_the_source_path_but_not_siblings_or_own_ancestors(self):
        inside = r"C:\Repo\Hermes-Agent\venv\python.exe"
        sibling = r"C:\repo\hermes-agent-old\python.exe"
        rows = [
            (100, 50, None, inside + " update"),
            (50, 1, inside, None),
            (200, 1, None, f'"{inside}" -m hermes'),
            (201, 1, inside, None),
            (300, 1, sibling, sibling + r" C:\repo\hermes-agent-old\x.py"),
            (301, 1, None, None),
        ]
        keys = ("ProcessId", "ParentProcessId", "ExecutablePath", "CommandLine")
        out = json.dumps([dict(zip(keys, row)) for row in rows])
        with (
            patch.object(editable.subprocess, "run") as run,
            patch.object(editable.os, "getpid", return_value=100),
        ):
            run.return_value.stdout = out
            found = editable.windows_processes("C:/repo/hermes-agent")
        self.assertEqual(found, [200, 201])
        self.assertEqual(run.call_args.args[0][0], "powershell")

    def lock(self, *outcomes):
        with (
            patch.object(editable, "fcntl", None),
            patch.object(editable, "msvcrt", create=True) as msvcrt,
            tempfile.TemporaryFile() as handle,
        ):
            msvcrt.locking.side_effect = outcomes
            try:
                editable.lock(handle)
            finally:
                self.calls = msvcrt.locking.call_count

    def test_lock_retries_while_the_holder_keeps_it(self):
        self.lock(OSError(errno.EDEADLK, "busy"), OSError(errno.EDEADLK, "busy"), None)
        self.assertEqual(self.calls, 3)

    def test_lock_raises_other_errors(self):
        with self.assertRaises(OSError) as caught:
            self.lock(OSError(errno.EBADF, "bad"), None)
        self.assertEqual((caught.exception.errno, self.calls), (errno.EBADF, 1))


class EditableSourceTests(unittest.TestCase):
    def test_managed_update_archives_old_git_environment_and_keeps_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            original_inode = source.stat().st_ino
            (source / "venv").mkdir()
            (source / "venv/marker").write_text("preserve dependencies")
            (source / ".env").write_text("private environment")
            (project / "state.db").write_bytes(b"private state")
            next_revision = advance(upstream, project)
            self.assertEqual(status(project)["state"], "outdated")
            result = ensure(project)
            self.assertEqual(result["state"], "current")
            self.assertEqual(result["actual_revision"], next_revision)
            self.assertEqual(source.stat().st_ino, original_inode)
            old = Path(result["previous_source"])
            self.assertEqual(git(old, "rev-parse", "HEAD"), revision)
            self.assertEqual((old / "venv/marker").read_text(), "preserve dependencies")
            self.assertEqual((old / ".env").read_text(), "private environment")
            self.assertEqual((project / "state.db").read_bytes(), b"private state")

    def test_patched_source_is_clean_and_updating_preserves_its_derived_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, _ = fixture(Path(temporary))
            editor = project / "editor"
            checkout(project, editor)
            (editor / "agent.py").write_text("print('patched')\n")
            export(project, editor)
            source = project / "hermes-agent"
            ensure(project)
            self.assertEqual(git(source, "status", "--porcelain"), "")
            derived = git(source, "rev-parse", "HEAD")
            self.assertEqual(
                git(source, "rev-parse", "HEAD^"),
                json.loads((project / "upstream.lock.json").read_text())["revision"],
            )
            before = (source / ".git/index").read_bytes()
            self.assertEqual(ensure(project)["state"], "current")
            self.assertEqual((source / ".git/index").read_bytes(), before)
            (editor / "agent.py").write_text("print('updated-patch')\n")
            export(project, editor)
            self.assertEqual(status(project)["state"], "patches-outdated")
            result = ensure(project)
            self.assertEqual(result["state"], "current")
            self.assertEqual(git(Path(result["previous_source"]), "rev-parse", "HEAD"), derived)
            self.assertEqual(git(source, "status", "--porcelain"), "")
            self.assertEqual((source / "agent.py").read_text(), "print('updated-patch')\n")

    def test_existing_staged_patch_checkout_migrates_without_changing_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, revision = fixture(Path(temporary))
            editor = project / "editor"
            checkout(project, editor)
            (editor / "agent.py").write_text("print('patched')\n")
            export(project, editor)
            source = project / "hermes-agent"
            ensure(project)
            expected = git(source, "rev-parse", "HEAD")
            git(source, "update-ref", "HEAD", revision, expected)
            metadata = source / ".git/hermes-personal-source.json"
            record = json.loads(metadata.read_text())
            record.pop("derived_revision")
            metadata.write_text(json.dumps(record))
            original = fingerprint(source)
            self.assertTrue(git(source, "status", "--porcelain"))
            self.assertEqual(ensure(project)["state"], "current")
            self.assertEqual(fingerprint(source), original)
            self.assertEqual(git(source, "status", "--porcelain"), "")
            self.assertEqual(git(source, "rev-parse", "HEAD"), expected)

    def test_old_revision_with_local_edits_cannot_be_used_silently(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, _ = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            (source / "agent.py").write_text("print('unpublished')\n")
            old_tree = fingerprint(source)
            advance(upstream, project)
            with self.assertRaisesRegex(SourceUpdateError, "Local work"):
                ensure(project, allow_local_edits=True)
            self.assertEqual(fingerprint(source), old_tree)
            with self.assertRaisesRegex(ValueError, "locked revision"):
                export(project, source)
            result = ensure(project, preserve_existing=True)
            self.assertEqual(
                (Path(result["previous_source"]) / "agent.py").read_text(),
                "print('unpublished')\n",
            )
            self.assertEqual(result["state"], "current")

    def test_intentional_edits_allowed_only_on_current_locked_base(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, _ = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            (source / "agent.py").write_text("print('developing')\n")
            self.assertEqual(status(project)["state"], "local-edits")
            self.assertEqual(ensure(project, allow_local_edits=True)["state"], "local-edits")
            export(project, source)
            self.assertEqual(ensure(project)["state"], "current")

    def test_local_commits_on_the_current_base_remain_editable_and_exportable(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, _ = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            git(source, "config", "user.name", "fixture")
            git(source, "config", "user.email", "fixture@example.test")
            (source / "agent.py").write_text("print('local-commit')\n")
            git(source, "commit", "-qam", "local development")
            self.assertEqual(ensure(project, allow_local_edits=True)["state"], "local-edits")
            export(project, source)
            self.assertEqual(ensure(project, allow_local_edits=True)["state"], "local-edits")
            (source / "agent.py").write_text("print('continue-developing')\n")
            self.assertEqual(ensure(project, allow_local_edits=True)["state"], "local-edits")

    def test_active_source_is_not_switched_even_with_preserve_existing(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            advance(upstream, project)
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"], cwd=source
            )
            try:
                # Linux detects cwd as well as command paths. Mock the same
                # positive detection on macOS, where /proc is unavailable.
                active = running_processes(source)
                with patch(
                    "hermes_kubernetes.source.editable.running_processes",
                    return_value=active or [process.pid],
                ):
                    with self.assertRaisesRegex(SourceUpdateError, "in use"):
                        ensure(project, preserve_existing=True)
                self.assertEqual(git(source, "rev-parse", "HEAD"), revision)
                alternate = project / ".local/new-source"
                self.assertEqual(ensure(project, alternate)["state"], "current")
            finally:
                process.terminate()
                process.wait(timeout=5)

    def test_failed_candidate_keeps_old_source_and_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            old = fingerprint(source)
            advance(upstream, project)
            with patch(
                "hermes_kubernetes.source.editable.checkout",
                side_effect=OSError("fetch failure"),
            ):
                with self.assertRaises(OSError):
                    ensure(project)
            self.assertEqual(git(source, "rev-parse", "HEAD"), revision)
            self.assertEqual(fingerprint(source), old)

    def test_process_started_during_fetch_aborts_before_switch(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            advance(upstream, project)
            with patch(
                "hermes_kubernetes.source.editable.running_processes",
                side_effect=[[], [12345]],
            ):
                with self.assertRaisesRegex(SourceUpdateError, "entered use"):
                    ensure(project)
            self.assertEqual(git(source, "rev-parse", "HEAD"), revision)

    def test_switch_failure_restores_the_original_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            advance(upstream, project)
            rename = Path.rename
            old_tree = fingerprint(source)
            moved = []

            def fail_candidate(path, target):
                if path.parent.name == "checkout":
                    moved.append(path.name)
                    if len(moved) == 2:
                        raise OSError("fixture switch failure")
                return rename(path, target)

            with patch.object(Path, "rename", fail_candidate):
                with self.assertRaisesRegex(OSError, "switch failure"):
                    ensure(project)
            self.assertEqual(git(source, "rev-parse", "HEAD"), revision)
            self.assertEqual(fingerprint(source), old_tree)

    def test_changed_lock_during_fetch_never_switches_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            advance(upstream, project)

            def prepare_then_change(*args):
                result = checkout(*args)
                lock = project / "upstream.lock.json"
                lock.write_text(lock.read_text() + "\n")
                return result

            with patch(
                "hermes_kubernetes.source.editable.checkout",
                side_effect=prepare_then_change,
            ):
                with self.assertRaisesRegex(SourceUpdateError, "lock or patches changed"):
                    ensure(project)
            self.assertEqual(git(source, "rev-parse", "HEAD"), revision)

    def test_symlink_and_parent_repository_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, _ = fixture(Path(temporary))
            ensure(project)
            alias = project / "alias"
            alias.symlink_to(project / "hermes-agent")
            with self.assertRaisesRegex(SourceUpdateError, "symlink"):
                ensure(project, alias)
            with self.assertRaisesRegex(SourceUpdateError, "project root"):
                ensure(project, project)

    def test_locked_release_tag_is_installed_and_missing_tag_is_repaired(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, revision = fixture(Path(temporary))
            git(upstream, "tag", "v1.0.0")
            lock = project / "upstream.lock.json"
            value = json.loads(lock.read_text())
            value["release"] = {
                "tag": "v1.0.0",
                "commit": revision,
                "url": str(upstream) + "/releases/tag/v1.0.0",
            }
            lock.write_text(json.dumps(value))
            source = project / "hermes-agent"
            ensure(project)
            self.assertEqual(git(source, "describe", "--tags", "--exact-match", "HEAD"), "v1.0.0")
            git(source, "tag", "-d", "v1.0.0")
            self.assertEqual(status(project)["state"], "release-tag-missing")
            with patch("hermes_kubernetes.source.upstream.git", wraps=source_git) as operations:
                self.assertEqual(ensure(project)["state"], "current")
            self.assertFalse(any(call.args[1] == "fetch" for call in operations.call_args_list))
            self.assertEqual(git(source, "describe", "--tags", "--exact-match", "HEAD"), "v1.0.0")
            (upstream / "extra.py").write_text("another upstream commit\n")
            git(upstream, "commit", "-qam", "different commit")
            git(source, "fetch", "--depth", "1", "origin", "main")
            different = git(source, "rev-parse", "FETCH_HEAD")
            git(source, "tag", "-f", "v1.0.0", different)
            self.assertEqual(status(project)["state"], "release-tag-mismatch")
            with self.assertRaisesRegex(SourceUpdateError, "Local release tag differs"):
                ensure(project)
            self.assertEqual(git(source, "rev-parse", "refs/tags/v1.0.0"), different)
            self.assertEqual(git(source, "rev-parse", "HEAD"), revision)


class RefreshTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.upstream, self.project, self.revision = fixture(Path(temporary.name))
        self.source = self.project / "hermes-agent"
        self.marker = self.project / ".local/source-refresh"

    def refresh(self):
        return refresh(self.project, self.source, self.marker)

    def watched(self, name):
        return patch.object(editable, name, wraps=getattr(editable, name))

    def edited_and_outdated(self):
        ensure(self.project)
        (self.source / "agent.py").write_text("print('unpublished')\n")
        advance(self.upstream, self.project)

    def test_checkout_without_record_is_left_alone_and_never_created(self):
        with self.watched("ensure") as ensured:
            self.assertEqual(self.refresh(), {"state": "not-managed"})
            self.assertFalse(self.source.exists())
            ensure(self.project)
            (self.source / ".git/hermes-personal-source.json").unlink()
            advance(self.upstream, self.project)
            self.assertEqual(self.refresh(), {"state": "not-managed"})
        ensured.assert_not_called()
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)

    def test_matching_digest_returns_without_scanning_the_tree(self):
        ensure(self.project)
        with (
            self.watched("ensure") as ensured,
            self.watched("status") as inspected,
            self.watched("fingerprint") as hashed,
        ):
            self.assertEqual(self.refresh(), {"state": "unchanged"})
        ensured.assert_not_called()
        inspected.assert_not_called()
        hashed.assert_not_called()

    def test_changed_lock_installs_the_new_release_and_archives_the_old_copy(self):
        lock = self.project / "upstream.lock.json"

        def release(tag):
            value = json.loads(lock.read_text())
            git(self.upstream, "tag", tag)
            value["release"] = {
                "tag": tag,
                "commit": value["revision"],
                "url": f"{self.upstream}/releases/tag/{tag}",
            }
            lock.write_text(json.dumps(value))

        release("v1.0.0")
        ensure(self.project)
        revision = advance(self.upstream, self.project)
        release("v2.0.0")
        self.marker.parent.mkdir(exist_ok=True)
        self.marker.write_text("digest of an earlier failed attempt")
        self.assertEqual(self.refresh(), {"state": "updated", "release": "v2.0.0"})
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), revision)
        (old,) = (self.project / ".local/source-history").iterdir()
        self.assertEqual(git(old, "rev-parse", "HEAD"), self.revision)
        self.assertFalse(self.marker.exists())

    def test_new_digest_with_identical_content_is_recorded_without_switching(self):
        ensure(self.project)
        lock = self.project / "upstream.lock.json"
        lock.write_text(lock.read_text() + "\n")
        self.assertEqual(self.refresh()["state"], "unchanged")
        self.assertFalse((self.project / ".local/source-history").exists())
        self.assertFalse(self.marker.exists())
        record = json.loads((self.source / ".git/hermes-personal-source.json").read_text())
        self.assertEqual(record["source_inputs_sha256"], inputs_digest(self.project))
        with self.watched("ensure") as ensured:
            self.assertEqual(self.refresh(), {"state": "unchanged"})
        ensured.assert_not_called()

    def test_running_process_keeps_the_copy_and_leaves_no_marker(self):
        ensure(self.project)
        before = fingerprint(self.source)
        advance(self.upstream, self.project)
        with (
            patch.object(editable, "running_processes", return_value=[12345]),
            self.watched("ensure") as ensured,
        ):
            self.assertEqual(self.refresh(), {"state": "in-use"})
        ensured.assert_not_called()
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
        self.assertEqual(fingerprint(self.source), before)
        self.assertFalse(self.marker.exists())

    def test_local_edit_fails_is_preserved_and_records_the_attempt(self):
        self.edited_and_outdated()
        result = self.refresh()
        self.assertEqual(result["state"], "failed")
        self.assertIn("Local work", result["error"])
        self.assertEqual((self.source / "agent.py").read_text(), "print('unpublished')\n")
        self.assertEqual(self.marker.read_text(), inputs_digest(self.project))

    def assert_fails_without_ensure(self, message):
        before = fingerprint(self.source)
        with self.watched("ensure") as ensured:
            result = self.refresh()
        self.assertEqual(result["state"], "failed")
        self.assertIn(message, result["error"])
        ensured.assert_not_called()
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
        self.assertEqual(fingerprint(self.source), before)

    def test_record_that_is_not_an_object_fails_without_raising(self):
        ensure(self.project)
        (self.source / ".git/hermes-personal-source.json").write_text("[]")
        self.assert_fails_without_ensure("'list' object has no attribute 'get'")

    def test_process_listing_timeout_fails_without_switching(self):
        ensure(self.project)
        advance(self.upstream, self.project)
        timeout = subprocess.TimeoutExpired("ps", 15)
        with patch.object(editable, "running_processes", side_effect=timeout):
            self.assert_fails_without_ensure("timed out")

    def test_unreadable_record_fails_without_switching(self):
        ensure(self.project)
        advance(self.upstream, self.project)
        read_text = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path.name == "hermes-personal-source.json":
                raise OSError("fixture read failure")
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", unreadable):
            self.assert_fails_without_ensure("fixture read failure")

    def test_failure_is_retried_only_after_the_delay_or_a_new_digest(self):
        def age(seconds):
            then = time.time() - seconds
            os.utime(self.marker, (then, then))

        self.edited_and_outdated()
        self.assertEqual(self.refresh()["state"], "failed")
        with self.watched("ensure") as ensured:
            age(RETRY_SECONDS - 60)
            self.assertEqual(self.refresh(), {"state": "retry-later"})
            ensured.assert_not_called()
            age(RETRY_SECONDS + 1)
            self.assertEqual(self.refresh()["state"], "failed")
            self.assertEqual(ensured.call_count, 1)
            self.assertEqual(self.refresh(), {"state": "retry-later"})
            lock = self.project / "upstream.lock.json"
            lock.write_text(lock.read_text() + "\n")
            self.assertEqual(self.refresh()["state"], "failed")
            self.assertEqual(ensured.call_count, 2)

    def test_marker_exists_before_the_attempt_so_a_killed_run_is_remembered(self):
        ensure(self.project)
        advance(self.upstream, self.project)
        seen = []

        def killed(*args):
            seen.append(self.marker.read_text() if self.marker.exists() else None)
            raise SystemExit("service timeout")

        with patch.object(editable, "ensure", side_effect=killed):
            with self.assertRaises(SystemExit):
                self.refresh()
        self.assertEqual(seen, [inputs_digest(self.project)])
        self.assertEqual(self.refresh(), {"state": "retry-later"})


if __name__ == "__main__":
    unittest.main()
