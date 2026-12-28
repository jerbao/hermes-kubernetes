import errno
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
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


def advance(upstream, project, release="new-release"):
    (upstream / "extra.py").write_text(f"print('{release}')\n")
    git(upstream, "commit", "-qam", "new upstream release")
    lock = json.loads((project / "upstream.lock.json").read_text())
    lock["revision"] = git(upstream, "rev-parse", "HEAD")
    (project / "upstream.lock.json").write_text(json.dumps(lock))
    return lock["revision"]


TIMER_REFUSAL = "local work that the timer does not move"


def release(upstream, project, tag):
    """Lock the current upstream HEAD as a published release."""
    git(upstream, "tag", tag)
    lock = json.loads((project / "upstream.lock.json").read_text())
    lock["revision"] = git(upstream, "rev-parse", "HEAD")
    url = f"{lock['repository'].rstrip('/')}/releases/tag/{tag}"
    lock["release"] = {"tag": tag, "commit": lock["revision"], "url": url}
    (project / "upstream.lock.json").write_text(json.dumps(lock))


def commit(root):
    identity = ("-c", "user.name=fixture", "-c", "user.email=fixture@example.test")
    git(root, *identity, "commit", "-q", "--allow-empty", "-m", "mine")


def commit_and_leave(root, *ref):
    head = git(root, "rev-parse", "HEAD")
    commit(root)
    if ref:
        git(root, *ref)
    git(root, "checkout", "-q", "--detach", head)


def commit_outside_head(root, ref):
    """A commit that only the ref holds: HEAD and its reflog never saw it."""
    identity = ("-c", "user.name=fixture", "-c", "user.email=fixture@example.test")
    made = git(root, *identity, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "mine")
    git(root, "update-ref", ref, made)


def nested_repository(root):
    (root / "plugins/mine").mkdir(parents=True)
    git(root / "plugins/mine", "init", "-q")
    (root / "plugins/mine/work.py").write_text("mine\n")


def index_only(root):
    original = (root / "agent.py").read_text()
    (root / "agent.py").write_text("print('staged')\n")
    git(root, "add", "agent.py")
    (root / "agent.py").write_text(original)


def missing_reflog(root):
    (root / ".git/logs/HEAD").unlink()


def ignored_environment(name):
    def leave(root):
        with (root / ".git/info/exclude").open("a") as stream:
            stream.write(".env\n")
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("TOKEN=fixture\n")

    return leave


def file_under_local(root):
    (root / ".local").mkdir()
    (root / ".local/notes.md").write_text("mine\n")


def own_hook(root):
    (root / ".git/hooks").mkdir(exist_ok=True)
    (root / ".git/hooks/pre-commit").write_text("#!/bin/sh\nexit 0\n")


# Rendered from lefthook 2.2.1 internal/templates/hook.tmpl; the body is shortened.
GENERATED_HOOK = """#!/bin/sh

if [ "$LEFTHOOK_VERBOSE" = "1" -o "$LEFTHOOK_VERBOSE" = "true" ]; then
  set -x
fi

if [ "$LEFTHOOK" = "0" ]; then
  exit 0
fi

call_lefthook()
{
  if test -n "$LEFTHOOK_BIN"
  then
    "$LEFTHOOK_BIN" "$@"
  elif lefthook -h >/dev/null 2>&1
  then
    lefthook "$@"
  else
    echo "Can't find lefthook in PATH"
  fi
}

call_lefthook run "pre-commit" "$@"
"""
LAST_CALL = 'call_lefthook run "pre-commit" "$@"'


def write_hook(root, body):
    (root / ".git/hooks").mkdir(exist_ok=True)
    (root / ".git/hooks/pre-commit").write_text(body)


def generated_hooks(root):
    write_hook(root, GENERATED_HOOK)
    (root / ".git/hooks/pre-push.sample").write_text("#!/bin/sh\nexit 0\n")


def broken_hook_link(root):
    (root / ".git/hooks").mkdir(exist_ok=True)
    (root / ".git/hooks/pre-commit").symlink_to("missing")


def hook_folder(root):
    (root / ".git/hooks/pre-commit").mkdir(parents=True)


def hooks_path(root):
    git(root, "config", "core.hooksPath", ".git/mine")


def included_hooks_path(root):
    (root / ".git/extra").write_text("[core]\n\thooksPath = .git/mine\n")
    git(root, "config", "include.path", "extra")


def worktree_hooks_path(root):
    git(root, "config", "extensions.worktreeConfig", "true")
    git(root, "config", "--worktree", "core.hooksPath", ".git/mine")


def conditional_include(root):
    """A hooks folder that only applies while the repository stays at this path."""
    (root / ".git/mine").mkdir()
    (root / ".git/mine/pre-commit").write_text("#!/bin/sh\nexit 0\n")
    (root / ".git/extra").write_text("[core]\n\thooksPath = .git/mine\n")
    git(root, "config", f"includeIf.gitdir:{root.resolve()}/.git.path", "extra")


def include_without_hooks_path(root):
    (root / ".git/extra").write_text("[user]\n\tname = mine\n")
    git(root, "config", "include.path", "extra")


HOOK_WORK = {
    "include without core.hooksPath": include_without_hooks_path,
    "worktree core.hooksPath": worktree_hooks_path,
    "conditional include of the copy in use": conditional_include,
    "own hook": own_hook,
    "hook that only mentions lefthook": lambda root: write_hook(
        root, "#!/bin/sh\ncall_lefthook run pre-commit\n"
    ),
    "line at the start of a generated hook": lambda root: write_hook(
        root, GENERATED_HOOK.replace("#!/bin/sh\n", "#!/bin/sh\necho mine\n")
    ),
    "line before the call of a generated hook": lambda root: write_hook(
        root, GENERATED_HOOK.replace(LAST_CALL, "echo mine\n" + LAST_CALL)
    ),
    "line at the end of a generated hook": lambda root: write_hook(
        root, GENERATED_HOOK + "echo mine\n"
    ),
    "broken hook symlink": broken_hook_link,
    "folder in hooks": hook_folder,
    "local core.hooksPath": hooks_path,
    "included core.hooksPath": included_hooks_path,
}


def annotated_tag(root):
    identity = ("-c", "user.name=fixture", "-c", "user.email=fixture@example.test")
    git(root, *identity, "tag", "-a", "mine", "-m", "mine")


def light_tag(root):
    git(root, "tag", "mine")


LOCAL_WORK = {
    "nested repository": nested_repository,
    "index only": index_only,
    "commit held by the reflog": commit_and_leave,
    "commit held by a tag": lambda root: commit_and_leave(root, "tag", "mine"),
    "commit held by an own ref": lambda root: commit_and_leave(
        root, "update-ref", "refs/wip/x", "HEAD"
    ),
    "commit only in an own ref": lambda root: commit_outside_head(root, "refs/wip/x"),
    "missing reflog": missing_reflog,
    ".env at the root": ignored_environment(".env"),
    ".env in a subfolder": ignored_environment("docker/.env"),
    "new file under .local": file_under_local,
    **HOOK_WORK,
    "annotated tag on HEAD": annotated_tag,
    "light tag on HEAD": light_tag,
}


def work_tree(root):
    """Every file of a checkout; Git rewrites the index when it only reads."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and path != root / ".git/index"
    }


class TimerLocalWorkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()

    def checkout_in_use(self, name):
        (self.base / name).mkdir()
        self.upstream, self.project, self.revision = fixture(self.base / name)
        self.source = self.project / "hermes-agent"
        self.history = self.project / ".local/source-history"
        ensure(self.project)

    def refresh(self):
        return refresh(self.project, self.source, self.project / ".local/source-refresh")

    def test_timer_refuses_and_a_manual_switch_archives_the_work(self):
        for number, (name, leave) in enumerate(LOCAL_WORK.items()):
            with self.subTest(name):
                self.checkout_in_use(str(number))
                leave(self.source)
                before = work_tree(self.source)
                staged = git(self.source, "diff", "--cached")
                latest = advance(self.upstream, self.project)

                result = self.refresh()

                self.assertEqual(result["state"], "failed", result)
                self.assertIn(TIMER_REFUSAL, result["error"])
                self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
                self.assertEqual(work_tree(self.source), before)
                self.assertFalse(self.history.exists())

                switched = ensure(self.project)

                self.assertEqual(switched["action"], "updated")
                self.assertEqual(git(self.source, "rev-parse", "HEAD"), latest)
                archived = Path(switched["previous_source"])
                self.assertEqual(work_tree(archived), before)
                self.assertEqual(git(archived, "diff", "--cached"), staged)

    def test_work_created_during_preparation_aborts_the_timer_switch(self):
        for name, leave in (("own hook", own_hook), ("index only", index_only)):
            with self.subTest(name):
                self.checkout_in_use(name)
                advance(self.upstream, self.project)

                def checkout_then_work(*args):
                    result = checkout(*args)
                    leave(self.source)
                    return result

                with patch.object(editable, "checkout", side_effect=checkout_then_work):
                    result = self.refresh()

                self.assertEqual(result["state"], "failed", result)
                self.assertIn("changed or entered use", result["error"])
                self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
                self.assertFalse(list(self.history.glob("*")))

    def test_timer_switches_a_copy_with_a_remote_tracking_ref(self):
        self.checkout_in_use("remote")
        commit_outside_head(self.source, "refs/remotes/origin/side")
        advance(self.upstream, self.project)
        self.assertEqual(self.refresh()["state"], "updated")

    def test_timer_switches_a_copy_with_only_generated_and_sample_hooks(self):
        self.checkout_in_use("hooks")
        generated_hooks(self.source)
        advance(self.upstream, self.project)
        self.assertEqual(self.refresh()["state"], "updated")

    def test_timer_switches_a_copy_tagged_with_its_recorded_release(self):
        self.checkout_in_use("release")
        advance(self.upstream, self.project)
        release(self.upstream, self.project, "v1.0.0")
        ensure(self.project)
        self.assertEqual(git(self.source, "tag", "--points-at", "HEAD"), "v1.0.0")
        advance(self.upstream, self.project, "third-release")
        release(self.upstream, self.project, "v1.1.0")
        result = self.refresh()
        self.assertEqual((result["state"], result.get("release")), ("updated", "v1.1.0"), result)

    def test_documented_limit_previous_release_tag_stays_and_stops_the_timer(self):
        cases = {
            "untouched": (lambda: None, True),
            "rewritten as annotated": (
                lambda: git(
                    self.source,
                    "-c",
                    "user.name=fixture",
                    "-c",
                    "user.email=fixture@example.test",
                    "tag",
                    "-f",
                    "-a",
                    "v1.0.0",
                    "-m",
                    "mine",
                ),
                True,
            ),
            "moved to an own commit": (
                lambda: commit_outside_head(self.source, "refs/tags/v1.0.0"),
                False,
            ),
        }
        for number, (name, (change, on_head)) in enumerate(cases.items()):
            with self.subTest(name):
                self.checkout_in_use(f"tag{number}")
                advance(self.upstream, self.project)
                release(self.upstream, self.project, "v1.0.0")
                ensure(self.project)
                change()
                tag = git(self.source, "rev-parse", "refs/tags/v1.0.0")
                release(self.upstream, self.project, "v1.1.0")

                self.assertEqual(self.refresh()["state"], "unchanged")

                self.assertEqual(git(self.source, "rev-parse", "refs/tags/v1.0.0"), tag)
                advance(self.upstream, self.project, "third-release")
                release(self.upstream, self.project, "v1.2.0")
                result = self.refresh()
                if on_head:
                    self.assertEqual(result["state"], "failed", result)
                    self.assertIn(TIMER_REFUSAL, result["error"])
                    switched = ensure(self.project)
                    self.assertEqual(switched["action"], "updated")
                    archived = Path(switched["previous_source"])
                else:
                    self.assertEqual(result["state"], "updated", result)
                    archived = max(self.history.iterdir())
                self.assertEqual(git(archived, "rev-parse", "refs/tags/v1.0.0"), tag)

    def test_global_hooks_path_and_conditional_include_are_not_local_work(self):
        config = self.base / "gitconfig"
        config.write_text(
            f"[core]\n\thooksPath = {self.base}/hooks\n"
            f'[includeIf "gitdir:{self.base}/"]\n\tpath = {self.base}/extra\n'
            f"[include]\n\tpath = {self.base}/extra\n"
        )
        (self.base / "extra").write_text(f"[core]\n\thooksPath = {self.base}/other\n")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            self.checkout_in_use("global")
            self.assertEqual(git(self.source, "config", "core.hooksPath"), f"{self.base}/other")
            self.assertFalse(editable.has_local_work(self.source))
            advance(self.upstream, self.project)
            result = self.refresh()
        self.assertEqual(result["state"], "updated", result)

    def test_user_git_template_and_reflog_setting_do_not_become_local_work(self):
        template = self.base / "template"
        (template / "hooks").mkdir(parents=True)
        (template / "hooks/pre-commit").write_text("#!/bin/sh\nexit 0\n")
        (template / "hooks/pre-commit").chmod(0o755)
        config = self.base / "gitconfig"
        config.write_text(
            f"[init]\n\ttemplateDir = {template}\n[core]\n\tlogAllRefUpdates = false\n"
        )
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            git(self.base, "init", "-q", "probe")
            self.assertTrue((self.base / "probe/.git/hooks/pre-commit").is_file())
            self.checkout_in_use("isolated")
            self.assertFalse(editable.has_local_work(self.source))
            advance(self.upstream, self.project)
            result = self.refresh()
        self.assertEqual(result["state"], "updated", result)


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
        self.assertEqual(self.refresh(), {"state": "updated", "release": "v2.0.0", "discarded": 0})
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
        self.assertEqual(
            self.marker.read_text(), f"{inputs_digest(self.project)}\n{result['error']}"
        )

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
        first = self.refresh()
        self.assertEqual(first["state"], "failed")
        self.assertIn("Local work", first["error"])
        later = {"state": "retry-later", "error": first["error"]}
        with self.watched("ensure") as ensured:
            age(RETRY_SECONDS - 60)
            self.assertEqual(self.refresh(), later)
            ensured.assert_not_called()
            age(RETRY_SECONDS + 1)
            self.assertEqual(self.refresh()["state"], "failed")
            self.assertEqual(ensured.call_count, 1)
            self.assertEqual(self.refresh(), later)
            lock = self.project / "upstream.lock.json"
            lock.write_text(lock.read_text() + "\n")
            self.assertEqual(self.refresh()["state"], "failed")
            self.assertEqual(ensured.call_count, 2)

    def test_marker_exists_before_the_attempt_so_a_killed_run_is_remembered(self):
        ensure(self.project)
        advance(self.upstream, self.project)
        seen = []

        def killed(*args, **kwargs):
            seen.append(self.marker.read_text() if self.marker.exists() else None)
            raise SystemExit("service timeout")

        with patch.object(editable, "ensure", side_effect=killed):
            with self.assertRaises(SystemExit):
                self.refresh()
        self.assertEqual(seen, [inputs_digest(self.project)])
        self.assertEqual(
            self.refresh(), {"state": "retry-later", "error": "The last attempt was killed"}
        )

    def assert_local_git_state_blocks_the_timer(self):
        head = git(self.source, "rev-parse", "HEAD")
        refs = git(self.source, "for-each-ref")
        tree = fingerprint(self.source)
        advance(self.upstream, self.project)
        result = self.refresh()
        self.assertEqual(result["state"], "failed")
        self.assertIn("Local work", result["error"])
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.source, "for-each-ref"), refs)
        self.assertEqual(fingerprint(self.source), tree)
        self.assertFalse((self.project / ".local/source-history").exists())
        return result["error"]

    def assert_preserve_existing_still_switches(self):
        refs = git(self.source, "for-each-ref", "refs/heads", "refs/stash")
        result = ensure(self.project, preserve_existing=True)
        self.assertEqual((result["state"], result["action"]), ("current", "updated"))
        old = Path(result["previous_source"])
        self.assertEqual(git(old, "for-each-ref", "refs/heads", "refs/stash"), refs)

    def test_local_branch_is_not_archived_by_the_timer(self):
        ensure(self.project)
        git(self.source, "branch", "feature")
        self.assert_local_git_state_blocks_the_timer()
        self.assert_preserve_existing_still_switches()

    def test_stash_is_not_archived_by_the_timer(self):
        ensure(self.project)
        git(self.source, "config", "user.name", "fixture")
        git(self.source, "config", "user.email", "fixture@example.test")
        (self.source / "agent.py").write_text("print('stashed')\n")
        git(self.source, "stash")
        self.assert_local_git_state_blocks_the_timer()
        self.assert_preserve_existing_still_switches()

    def test_git_notes_are_not_archived_by_the_timer(self):
        ensure(self.project)
        git(self.source, "config", "user.name", "fixture")
        git(self.source, "config", "user.email", "fixture@example.test")
        git(self.source, "notes", "add", "-m", "mine")
        self.assertIn("note", self.assert_local_git_state_blocks_the_timer())
        self.assert_preserve_existing_still_switches()

    def test_linked_worktree_is_not_broken_by_the_timer(self):
        ensure(self.project)
        linked = self.project / "linked"
        git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        self.assert_local_git_state_blocks_the_timer()
        self.assertEqual(git(linked, "status", "--porcelain"), "")
        self.assert_preserve_existing_still_switches()

    def test_process_run_through_a_venv_linked_outside_the_copy_blocks_the_switch(self):
        ensure(self.project)
        advance(self.upstream, self.project)
        outside = self.project.parent.resolve() / "venv"
        (outside / "bin").mkdir(parents=True)
        (outside / "bin/python").symlink_to(Path(sys.executable).resolve())
        (self.source / "venv").symlink_to(outside)
        process = subprocess.Popen(
            [
                str(self.source.resolve() / "venv/bin/python"),
                "-c",
                "import sys; sys.stdin.read()",
            ],
            cwd=outside,
            stdin=subprocess.PIPE,
        )
        try:
            self.assertEqual(self.refresh(), {"state": "in-use"})
            self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
        finally:
            process.communicate(timeout=30)

    def test_deleted_linked_worktree_blocks_the_switch_until_pruned(self):
        ensure(self.project)
        linked = self.project / "linked"
        git(self.source, "worktree", "add", "-q", "--detach", str(linked))
        shutil.rmtree(linked)
        revision = advance(self.upstream, self.project)
        result = self.refresh()
        self.assertEqual(result["state"], "failed")
        self.assertIn("`git worktree prune`", result["error"])
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
        git(self.source, "worktree", "prune")
        then = time.time() - RETRY_SECONDS - 1
        os.utime(self.marker, (then, then))
        self.assertEqual(self.refresh()["state"], "updated")
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), revision)

    def test_branch_created_during_preparation_aborts_the_switch(self):
        ensure(self.project)
        advance(self.upstream, self.project)

        def checkout_then_branch(*args):
            result = checkout(*args)
            git(self.source, "branch", "late")
            return result

        with patch.object(editable, "checkout", side_effect=checkout_then_branch):
            result = self.refresh()
        self.assertEqual(result["state"], "failed")
        self.assertIn("changed or entered use", result["error"])
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.revision)
        self.assertTrue(git(self.source, "rev-parse", "late"))
        self.assertEqual(list((self.project / ".local").glob("source-history/*")), [])

    def test_marker_removed_by_another_process_does_not_turn_success_into_failure(self):
        ensure(self.project)
        advance(self.upstream, self.project)

        def ensure_then_lose_marker(*args, **kwargs):
            result = ensure(*args, **kwargs)
            self.marker.unlink()
            return result

        with patch.object(editable, "ensure", side_effect=ensure_then_lose_marker):
            self.assertEqual(self.refresh()["state"], "updated")


# Runs refresh in its own process and sends it a real SIGTERM at the requested point.
INTERRUPTED_REFRESH = """
import json, os, shutil, signal, sys
from pathlib import Path
from hermes_kubernetes.source import editable

project, point = Path(sys.argv[1]), sys.argv[2]
source = Path(sys.argv[3]) if len(sys.argv) > 3 else project / "hermes-agent"
point, _, again = point.partition("+")
fired, renames, repeated = [], [], []

def previous(*_):
    raise AssertionError("the previous handler must not run during the update")

def stop():
    fired.append(True)
    os.kill(os.getpid(), signal.SIGTERM)

def stop_again():
    if again and fired and not repeated:
        repeated.append(True)
        os.kill(os.getpid(), signal.SIGTERM)

rmtree = shutil.rmtree

def interrupted_cleanup(path, *args, **kwargs):
    if Path(path).name.startswith(".hermes-source-"):
        stop_again()
    return rmtree(path, *args, **kwargs)

def download(root, candidate):
    candidate.mkdir()
    (candidate / "partial").write_text("half a download")
    stop()

rename = Path.rename

def interrupted(path, target):
    # The first rename after the signal belongs to the rollback.
    stop_again()
    if path.parent != source and path.parent.name != "checkout":
        return rename(path, target)
    renames.append(path)
    hit = not fired and point.endswith(f":{len(renames)}")
    if hit and point.startswith("before"):
        stop()
    result = rename(path, target)
    if hit and point.startswith("after"):
        stop()
    return result

mkdir = Path.mkdir

def interrupted_mkdir(path, *args, **kwargs):
    mkdir(path, *args, **kwargs)
    if not fired and path.parent.name == "source-history":
        stop()

install, status, switched = editable.install_candidate, editable.status, []

def noted_install(*args):
    install(*args)
    switched.append(True)

def interrupted_status(*args):
    if switched and not fired:
        stop()
    return status(*args)

if point == "status":
    editable.install_candidate, editable.status = noted_install, interrupted_status
elif point == "download":
    editable.checkout = download
    shutil.rmtree = interrupted_cleanup
elif point == "mkdir":
    Path.mkdir = interrupted_mkdir
else:
    Path.rename = interrupted
signal.signal(signal.SIGTERM, previous)
result = editable.refresh(project, source, project / ".local/source-refresh")
restored = signal.getsignal(signal.SIGTERM) is previous
report = {"result": result, "fired": bool(fired), "restored": restored}
print(json.dumps({**report, "repeated": bool(repeated)}))
"""


def contents(source):
    """Every file except the Git index, which read-only commands may rewrite."""
    return {
        path.relative_to(source).as_posix(): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file() and path != source / ".git/index"
    }


class TerminationTests(unittest.TestCase):
    def interrupt(self, point):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, _ = fixture(Path(temporary))
            source = project / "hermes-agent"
            marker = project / ".local/source-refresh"
            ensure(project)
            (source / "venv").mkdir()
            (source / "venv/marker").write_text("dependencies")
            before, inode = contents(source), source.stat().st_ino
            revision = advance(upstream, project)
            child = subprocess.run(
                [sys.executable, "-B", "-c", INTERRUPTED_REFRESH, str(project), point],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            report = json.loads(child.stdout)
            cause = "The service stopped the update before it finished"
            self.assertEqual(
                report,
                {
                    "result": {"state": "failed", "error": cause},
                    "fired": True,
                    "restored": True,
                    "repeated": point.endswith("+again"),
                },
            )
            self.assertEqual(contents(source), before)
            self.assertEqual(source.stat().st_ino, inode)
            self.assertEqual(list(project.glob(".hermes-source-*")), [])
            self.assertEqual(list((project / ".local").glob("source-history/*")), [])
            self.assertEqual(marker.read_text(), f"{inputs_digest(project)}\n{cause}")

            then = time.time() - RETRY_SECONDS - 1
            os.utime(marker, (then, then))
            handler = signal.getsignal(signal.SIGTERM)
            self.assertEqual(refresh(project, source, marker)["state"], "updated")
            self.assertIs(signal.getsignal(signal.SIGTERM), handler)
            self.assertEqual(git(source, "rev-parse", "HEAD"), revision)
            self.assertFalse(marker.exists())

    def test_ensure_run_by_hand_keeps_the_callers_sigterm_handler(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, _ = fixture(Path(temporary))
            ensure(project)
            advance(upstream, project)

            def handler(*_):
                pass

            self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, handler))
            self.assertEqual(ensure(project)["action"], "updated")
            self.assertIs(signal.getsignal(signal.SIGTERM), handler)

    def test_sigterm_during_the_download_keeps_the_copy(self):
        self.interrupt("download")

    def test_sigterm_right_after_the_archive_folder_is_created_leaves_no_folder(self):
        self.interrupt("mkdir")

    def test_second_sigterm_during_the_download_cleanup_leaves_nothing_behind(self):
        self.interrupt("download+again")

    def test_second_sigterm_during_the_rollback_restores_the_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, _ = fixture(Path(temporary))
            ensure(project)
            children = len(list((project / "hermes-agent").iterdir()))
        # The first install rename: the rollback has both directions left to undo.
        self.interrupt(f"after:{children + 2}+again")

    def test_sigterm_around_every_rename_of_the_switch_restores_the_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            _, project, _ = fixture(Path(temporary))
            ensure(project)
            children = len(list((project / "hermes-agent").iterdir()))
        # The fixture adds venv/ to the old copy only: n + 1 renames out, n renames in.
        for number in range(1, 2 * children + 2):
            for moment in ("before", "after"):
                with self.subTest(moment=moment, rename=number):
                    self.interrupt(f"{moment}:{number}")


class RunningProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.source = self.base / "hermes-agent"
        self.source.mkdir()

    def start(self, *command):
        """Start outside the copy, so only the command line can reveal the process."""
        process = subprocess.Popen(
            [str(part) for part in command], cwd=self.base, stdin=subprocess.PIPE
        )
        self.addCleanup(process.communicate, timeout=30)
        return process.pid

    def script(self, folder):
        path = folder / "wait.py"
        path.write_text("import sys\nsys.stdin.read()\n")
        return path

    def test_script_reached_through_a_symlinked_folder_is_seen(self):
        self.script(self.source)
        (self.base / "alias").symlink_to(self.source)
        pid = self.start(sys.executable, self.base / "alias/wait.py")
        self.assertIn(pid, running_processes(self.source))

    def test_link_outside_pointing_into_the_copy_is_seen(self):
        (self.base / "shortcut.py").symlink_to(self.script(self.source))
        pid = self.start(sys.executable, self.base / "shortcut.py")
        self.assertIn(pid, running_processes(self.source))

    def test_interpreter_linking_outside_the_copy_is_seen(self):
        python = self.source / "venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        pid = self.start(python, "-c", "import sys; sys.stdin.read()")
        self.assertIn(pid, running_processes(self.source))

    def test_sibling_folder_sharing_the_prefix_is_ignored(self):
        sibling = self.base / "hermes-agent-old"
        sibling.mkdir()
        pid = self.start(sys.executable, self.script(sibling))
        self.assertNotIn(pid, running_processes(self.source))


class SharedSourceTests(unittest.TestCase):
    def test_second_distribution_waits_for_the_first_to_finish(self):
        with tempfile.TemporaryDirectory() as temporary:
            upstream, project, _ = fixture(Path(temporary))
            source = project / "hermes-agent"
            ensure(project)
            advance(upstream, project)
            other = Path(temporary) / "other"
            shutil.copytree(project, other, ignore=shutil.ignore_patterns("hermes-agent", ".local"))
            downloading, release, progressed = (threading.Event() for _ in range(3))
            blocked, results = [], {}
            real = editable.fcntl

            class Observed:
                LOCK_EX = real.LOCK_EX

                @staticmethod
                def flock(handle, operation):
                    try:
                        real.flock(handle, operation | real.LOCK_NB)
                    except BlockingIOError:
                        blocked.append(threading.current_thread().name)
                        progressed.set()
                        real.flock(handle, operation)

            def held_checkout(*args):
                if threading.current_thread().name == "first":
                    downloading.set()
                    release.wait(60)
                return checkout(*args)

            def run(root):
                name = threading.current_thread().name
                try:
                    results[name] = ensure(root, source)
                finally:
                    if name == "second":
                        progressed.set()

            first = threading.Thread(target=run, args=(project,), name="first")
            second = threading.Thread(target=run, args=(other,), name="second")
            with (
                patch.object(editable, "fcntl", Observed),
                patch.object(editable, "checkout", side_effect=held_checkout),
            ):
                first.start()
                try:
                    self.assertTrue(downloading.wait(60))
                    second.start()
                    self.assertTrue(progressed.wait(60))
                    self.assertEqual((blocked, list(results)), (["second"], []))
                finally:
                    release.set()
                    first.join(60)
                    if second.ident:
                        second.join(60)
            self.assertEqual(results["first"]["action"], "updated")
            self.assertEqual(results["second"]["state"], "current")
            self.assertNotIn("action", results["second"])


class HistoryTests(unittest.TestCase):
    """Instance layout: one hermes-agent shared by the .local/platform/<revision> roots."""

    OLDEST = "20000101T000000.000000Z-aaaaaaaaaaaa"
    OLDER = "20010101T000000.000000Z-bbbbbbbbbbbb"
    NEWEST = "20020101T000000.000000Z-cccccccccccc"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.upstream, project, self.revision = fixture(self.base)
        self.instance = self.base / "instance"
        self.project = self.instance / ".local/platform/rev-a"
        self.project.parent.mkdir(parents=True)
        project.rename(self.project)
        self.source = self.instance / "hermes-agent"
        self.marker = self.project / ".local/source-refresh"
        ensure(self.project, self.source)

    def history(self, distribution="rev-a"):
        return self.instance / ".local/platform" / distribution / ".local/source-history"

    def archive(self, name, distribution="rev-a"):
        path = self.history(distribution) / name
        shutil.copytree(self.source, path)
        git(path, "config", "user.name", "fixture")
        git(path, "config", "user.email", "fixture@example.test")
        return path

    def prune(self, instance=None):
        return editable.prune_history(instance or self.instance, self.NEWEST)

    def refresh(self):
        return refresh(self.project, self.source, self.marker)

    def test_only_the_newest_copy_of_all_distributions_remains(self):
        # The newest sits between the others by path, so only the date can pick it.
        older = self.archive(self.OLDER, "rev-a")
        newest = self.archive(self.NEWEST, "rev-b")
        oldest = self.archive(self.OLDEST, "rev-c")
        self.assertEqual(self.prune(), {"discarded": 2})
        self.assertEqual([oldest.exists(), older.exists(), newest.exists()], [False, False, True])
        self.assertEqual(list(self.history("rev-a").iterdir()), [])
        self.assertEqual(list(self.history("rev-c").iterdir()), [])

    def assert_stop_after_the_switch_finishes_the_update(self, discarded):
        revision = advance(self.upstream, self.project)
        arguments = [str(self.project), "status", str(self.source)]
        child = subprocess.run(
            [sys.executable, "-B", "-c", INTERRUPTED_REFRESH, *arguments],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(
            json.loads(child.stdout),
            {
                "result": {"state": "updated", "release": None, "discarded": discarded},
                "fired": True,
                "restored": True,
                "repeated": False,
            },
        )
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), revision)
        self.assertFalse(self.marker.exists())
        (previous,) = self.history().iterdir()
        self.assertEqual(git(previous, "rev-parse", "HEAD"), self.revision)

    def test_sigterm_during_the_final_status_reports_the_update(self):
        self.assert_stop_after_the_switch_finishes_the_update(discarded=0)

    def test_sigterm_during_the_final_status_still_cleans_the_history(self):
        old = self.archive(self.OLDEST)
        self.assert_stop_after_the_switch_finishes_the_update(discarded=1)
        self.assertFalse(old.exists())

    def assert_kept(self, change):
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        change(old)
        before = contents(old)
        self.assertEqual(self.prune(), {"discarded": 0})
        self.assertEqual(contents(old), before)
        self.assertEqual(
            sorted(path.name for path in self.history().iterdir()), [self.OLDEST, self.NEWEST]
        )

    def include_hooks_from(self, include, extra):
        (self.source / ".git/mine").mkdir()
        (self.source / ".git/mine/pre-commit").write_text("#!/bin/sh\nexit 0\n")
        extra.write_text("[core]\n\thooksPath = .git/mine\n")
        git(self.source, "config", "include.path", include)
        self.assertEqual(git(self.source, "config", "core.hooksPath"), ".git/mine")

    def test_archive_with_an_absolute_include_survives_the_next_timer_switch(self):
        extra = self.source.resolve() / ".git/extra"
        self.include_hooks_from(str(extra), extra)
        self.assert_archive_survives_the_next_timer_switch()

    def test_archive_with_a_relative_include_outside_survives_the_next_timer_switch(self):
        self.include_hooks_from("../../extra.cfg", self.source.parent / "extra.cfg")
        self.assert_archive_survives_the_next_timer_switch()

    def test_archive_with_a_conditional_include_survives_the_next_timer_switch(self):
        conditional_include(self.source)
        self.assert_archive_survives_the_next_timer_switch()

    def assert_archive_survives_the_next_timer_switch(self):
        advance(self.upstream, self.project)
        first = Path(ensure(self.project, self.source)["previous_source"])
        advance(self.upstream, self.project, "third-release")

        result = self.refresh()

        self.assertEqual(result, {"state": "updated", "release": None, "discarded": 0})
        self.assertTrue((first / ".git/mine/pre-commit").is_file())

    def test_edited_tracked_file_is_kept(self):
        self.assert_kept(lambda old: (old / "agent.py").write_text("print('mine')\n"))

    def test_untracked_file_is_kept(self):
        self.assert_kept(lambda old: (old / "notes.py").write_text("mine\n"))

    def test_commit_on_detached_head_is_kept(self):
        # Empty, so the tree still matches the record and only HEAD tells.
        self.assert_kept(lambda old: git(old, "commit", "-q", "--allow-empty", "-m", "mine"))

    def test_branch_is_kept(self):
        self.assert_kept(lambda old: git(old, "branch", "mine"))

    def test_stash_is_kept(self):
        def stash(old):
            (old / "agent.py").write_text("print('stashed')\n")
            git(old, "stash", "-q")

        self.assert_kept(stash)

    def test_git_notes_are_kept(self):
        self.assert_kept(lambda old: git(old, "notes", "add", "-m", "mine"))

    def arm_fsmonitor(self):
        """Point the live copy at a command that leaves a trace, after proving Git runs it."""
        ran = self.base / "ran"
        hook = self.base / "hook.sh"
        hook.write_text(f"#!/bin/sh\necho ran >> '{ran}'\nexit 1\n")
        hook.chmod(0o755)
        git(self.source, "config", "core.fsmonitor", str(hook))
        git(self.source, "status", "--porcelain")
        self.assertTrue(ran.exists(), "this Git ignores the hook, so the test proves nothing")
        ran.unlink()
        return ran

    def test_fsmonitor_command_of_a_checkout_never_runs(self):
        for release, discarded in (("second-release", 0), ("third-release", 1)):
            ran = self.arm_fsmonitor()
            advance(self.upstream, self.project, release)
            self.assertEqual(
                self.refresh(), {"state": "updated", "release": None, "discarded": discarded}
            )
            self.assertFalse(ran.exists())

    def test_fsmonitor_command_never_runs_when_only_the_patches_change(self):
        editor = self.base / "editor"
        checkout(self.project, editor)
        for text, discarded in (("print('one')\n", 0), ("print('two')\n", 1)):
            (editor / "agent.py").write_text(text)
            export(self.project, editor)
            ran = self.arm_fsmonitor()
            self.assertEqual(
                self.refresh(), {"state": "updated", "release": None, "discarded": discarded}
            )
            self.assertFalse(ran.exists())
            self.assertEqual((self.source / "agent.py").read_text(), text)
            self.assertEqual(git(self.source, "rev-parse", "HEAD^"), self.revision)

    def assert_locks_are_free(self):
        locks = list(self.instance.glob(".local/platform/*/.local/source-update.lock"))
        self.assertTrue(locks)
        code = (
            "import fcntl, sys\n"
            "for name in sys.argv[1:]:\n"
            "    fcntl.flock(open(name, 'a'), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        )
        child = subprocess.run(
            [sys.executable, "-c", code, *map(str, locks)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr)

    def test_cleanup_releases_the_locks_even_after_a_removal_error(self):
        self.archive(self.OLDEST, "rev-b")
        self.archive(self.NEWEST)
        with patch.object(editable.shutil, "rmtree", side_effect=OSError("fixture")):
            self.assertEqual(self.prune(), {"discarded": 0, "history_error": "fixture"})
            self.assert_locks_are_free()
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assert_locks_are_free()

    def test_linked_worktree_is_kept(self):
        linked = str(self.base / "linked")
        self.assert_kept(lambda old: git(old, "worktree", "add", "-q", "--detach", linked))

    def test_local_commit_held_only_by_a_tag_is_kept(self):
        def tag(old):
            git(old, "commit", "-q", "--allow-empty", "-m", "mine")
            git(old, "tag", "mine")
            git(old, "checkout", "-q", "--detach", self.revision)

        self.assert_kept(tag)

    def test_local_commit_held_only_by_the_head_reflog_is_kept(self):
        def commit_and_leave(old):
            git(old, "commit", "-q", "--allow-empty", "-m", "mine")
            git(old, "checkout", "-q", "--detach", self.revision)

        self.assert_kept(commit_and_leave)

    def test_clean_copy_with_a_fetched_tag_outside_its_history_is_discarded(self):
        git(self.upstream, "checkout", "-q", "--detach")
        git(self.upstream, "commit", "-q", "--allow-empty", "-m", "side release")
        git(self.upstream, "tag", "side")
        git(self.upstream, "checkout", "-q", "main")
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        git(old, "fetch", "-q", "--depth", "1", "origin", "refs/tags/side:refs/tags/side")
        self.assertNotEqual(git(old, "rev-parse", "side"), self.revision)
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_change_held_only_by_the_index_is_kept(self):
        def stage(old):
            original = (old / "agent.py").read_text()
            (old / "agent.py").write_text("print('staged')\n")
            git(old, "add", "agent.py")
            (old / "agent.py").write_text(original)

        self.assert_kept(stage)

    def test_clean_copy_with_locked_patches_is_discarded(self):
        editor = self.base / "editor"
        checkout(self.project, editor)
        (editor / "agent.py").write_text("print('patched')\n")
        export(self.project, editor)
        ensure(self.project, self.source)
        shutil.rmtree(self.history())
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        self.assertNotEqual(git(old, "rev-parse", "HEAD"), self.revision)
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_broken_git_repository_is_kept(self):
        self.assert_kept(lambda old: (old / ".git/HEAD").write_text("broken\n"))

    def nested_repository(self, root):
        folder = root / "plugins/mine"
        folder.mkdir(parents=True)
        git(folder, "init", "-q")
        (folder / "work.py").write_text("mine\n")

    def test_nested_repository_is_kept(self):
        self.assert_kept(self.nested_repository)

    def test_nested_repository_survives_timer_switches_after_a_manual_one(self):
        self.nested_repository(self.source)
        advance(self.upstream, self.project)
        refused = self.refresh()
        self.assertEqual(refused["state"], "failed")
        self.assertIn(TIMER_REFUSAL, refused["error"])
        first = Path(ensure(self.project, self.source)["previous_source"])
        for release in ("third-release", "fourth-release"):
            advance(self.upstream, self.project, release)
            self.assertEqual(self.refresh()["state"], "updated")
        self.assertEqual((first / "plugins/mine/work.py").read_text(), "mine\n")

    def test_own_hook_or_tag_on_head_keeps_the_copy(self):
        self.archive(self.NEWEST)
        for name, leave in (
            *HOOK_WORK.items(),
            ("annotated tag", annotated_tag),
            ("light tag", light_tag),
        ):
            with self.subTest(name):
                old = self.archive(self.OLDEST)
                leave(old)
                self.assertEqual(self.prune(), {"discarded": 0})
                self.assertTrue(old.is_dir())
                shutil.rmtree(old)

    def test_commit_only_in_an_own_ref_keeps_the_copy(self):
        self.assert_kept(lambda old: commit_outside_head(old, "refs/wip/x"))

    def assert_discarded_with_ref(self, ref):
        self.archive(self.NEWEST)
        old = self.archive(self.OLDEST)
        commit_outside_head(old, ref)
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_remote_tracking_ref_does_not_keep_the_copy(self):
        self.assert_discarded_with_ref("refs/remotes/origin/side")

    def test_documented_limit_own_tag_outside_head_does_not_keep_the_copy(self):
        self.assert_discarded_with_ref("refs/tags/mine")

    def test_generated_and_sample_hooks_do_not_keep_the_copy(self):
        self.archive(self.NEWEST)
        old = self.archive(self.OLDEST)
        generated_hooks(old)
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_documented_limit_edit_inside_call_lefthook_does_not_keep_the_copy(self):
        self.archive(self.NEWEST)
        old = self.archive(self.OLDEST)
        write_hook(old, GENERATED_HOOK.replace("{\n", "{\n  echo mine\n"))
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_tag_of_the_recorded_release_does_not_keep_the_copy(self):
        advance(self.upstream, self.project)
        release(self.upstream, self.project, "v1.0.0")
        ensure(self.project, self.source)
        shutil.rmtree(self.history())
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        self.assertEqual(git(old, "tag", "--points-at", "HEAD"), "v1.0.0")
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_documented_limit_recorded_release_tag_rewritten_as_annotated_is_discarded(self):
        advance(self.upstream, self.project)
        release(self.upstream, self.project, "v1.0.0")
        ensure(self.project, self.source)
        shutil.rmtree(self.history())
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        identity = ("-c", "user.name=fixture", "-c", "user.email=fixture@example.test")
        git(old, *identity, "tag", "-f", "-a", "v1.0.0", "-m", "mine")
        self.assertEqual(git(old, "cat-file", "-t", "refs/tags/v1.0.0"), "tag")
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertFalse(old.exists())

    def test_untracked_file_under_local_is_kept(self):
        def note(old):
            (old / ".local").mkdir()
            (old / ".local/notes.md").write_text("mine\n")

        self.assert_kept(note)

    def test_edit_hidden_from_git_status_is_kept(self):
        def hide(old):
            git(old, "update-index", "--assume-unchanged", "agent.py")
            (old / "agent.py").write_text("print('mine')\n")

        self.assert_kept(hide)

    def ignored_environment(self, root, name):
        with (root / ".git/info/exclude").open("a") as stream:
            stream.write(".env\nnode_modules/\n.venv/\n")
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("TOKEN=fixture\n")
        self.assertEqual(git(root, "status", "--porcelain"), "")

    def test_ignored_environment_file_is_kept(self):
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        for name in (".env", "docker/.env"):
            with self.subTest(name=name):
                self.ignored_environment(old, name)
                self.assertEqual(self.prune(), {"discarded": 0})
                self.assertEqual((old / name).read_text(), "TOKEN=fixture\n")
                (old / name).unlink()

    def test_environment_file_of_a_dependency_does_not_keep_the_copy(self):
        self.archive(self.NEWEST)
        for name in ("apps/node_modules/pkg/.env", "tools/.venv/.env", "tools/venv/.env"):
            with self.subTest(name=name):
                old = self.archive(self.OLDEST)
                self.ignored_environment(old, name)
                self.assertEqual(self.prune(), {"discarded": 1})
                self.assertFalse(old.exists())

    def tagged_commit(self, old):
        git(old, "commit", "-q", "--allow-empty", "-m", "mine")
        git(old, "tag", "mine")
        git(old, "checkout", "-q", "--detach", self.revision)

    def test_tagged_commit_without_a_head_reflog_is_kept(self):
        def missing(old):
            self.tagged_commit(old)
            (old / ".git/logs/HEAD").unlink()

        self.assert_kept(missing)

    def test_tagged_commit_made_with_reflogs_disabled_is_kept(self):
        def disabled(old):
            git(old, "config", "core.logAllRefUpdates", "false")
            shutil.rmtree(old / ".git/logs")
            self.tagged_commit(old)
            self.assertFalse((old / ".git/logs/HEAD").exists())

        self.assert_kept(disabled)

    def test_tagged_commit_with_a_fully_expired_reflog_is_kept(self):
        def expired(old):
            self.tagged_commit(old)
            git(old, "reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
            self.assertEqual((old / ".git/logs/HEAD").read_bytes(), b"")

        self.assert_kept(expired)

    def test_tagged_commit_with_a_partly_expired_reflog_is_kept(self):
        def expired(old):
            self.tagged_commit(old)
            log = old / ".git/logs/HEAD"
            log.write_bytes(log.read_bytes().splitlines(True)[-1])

        self.assert_kept(expired)

    def test_copy_just_archived_survives_a_clock_that_went_back(self):
        future = self.archive("20990101T000000.000000Z-cccccccccccc", "rev-b")
        advance(self.upstream, self.project)
        self.assertEqual(self.refresh(), {"state": "updated", "release": None, "discarded": 0})
        (archived,) = self.history().iterdir()
        self.assertEqual(git(archived, "rev-parse", "HEAD"), self.revision)
        self.assertTrue(future.is_dir())

    def test_alias_of_a_distribution_does_not_count_its_folders_twice(self):
        only = self.archive(self.NEWEST)
        (self.history() / ".discarded-old").mkdir()
        (self.instance / ".local/platform/current").symlink_to("rev-a")
        self.assertEqual(self.prune(), {"discarded": 1})
        self.assertEqual(list(self.history().iterdir()), [only])

    def test_linked_distribution_or_private_folder_is_not_cleaned(self):
        self.archive(self.NEWEST)
        outside = self.base / "outside"
        platform = self.instance / ".local/platform"
        for name in ("distribution", "private"):
            history = outside / name / ".local/source-history"
            shutil.copytree(self.source, history / self.OLDEST)
            (history / ".discarded-old").mkdir()
        (platform / "rev-b").symlink_to(outside / "distribution")
        (platform / "rev-c").mkdir()
        (platform / "rev-c/.local").symlink_to(outside / "private/.local")
        before = contents(outside)
        self.assertEqual(self.prune(), {"discarded": 0})
        self.assertEqual(contents(outside), before)
        self.assertEqual(len(list(outside.glob("*/.local/source-history/.discarded-old"))), 2)

    def test_instance_reached_through_a_symlink_is_still_cleaned(self):
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        alias = self.base / "alias"
        alias.symlink_to(self.instance)
        self.assertEqual(self.prune(alias), {"discarded": 1})
        self.assertFalse(old.exists())

    @unittest.skipIf(os.geteuid() == 0, "root ignores folder permissions")
    def test_folder_that_cannot_be_removed_does_not_stop_the_others(self):
        old = self.archive(self.OLDEST, "rev-b")
        stuck = self.history("rev-b") / ".discarded-stuck"
        (stuck / "locked").mkdir(parents=True)
        (stuck / "locked/file").write_text("x")
        (stuck / "locked").chmod(0o500)
        self.addCleanup((stuck / "locked").chmod, 0o700)
        advance(self.upstream, self.project)
        result = self.refresh()
        self.assertIn("Permission denied", result.pop("history_error", ""))
        self.assertEqual(result, {"state": "updated", "release": None, "discarded": 1})
        self.assertFalse(old.exists())
        self.assertTrue(stuck.is_dir())

    def test_environment_file_is_kept(self):
        self.assert_kept(lambda old: (old / ".env").write_text("TOKEN=fixture\n"))

    def test_missing_record_is_kept(self):
        self.assert_kept(lambda old: (old / ".git/hermes-personal-source.json").unlink())

    def test_unusable_record_is_kept(self):
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        for text in ("{not json", "[]", "{}", "null"):
            with self.subTest(record=text):
                (old / ".git/hermes-personal-source.json").write_text(text)
                self.assertEqual(self.prune(), {"discarded": 0})
                self.assertTrue(old.is_dir())

    def test_copy_with_a_running_process_is_kept(self):
        old = self.archive(self.OLDEST)
        self.archive(self.NEWEST)
        script = self.base / "wait.py"
        script.write_text("import sys\nsys.stdin.read()\n")
        # The path on the command line also works where /proc is unavailable.
        process = subprocess.Popen(
            [sys.executable, str(script), str(old)], cwd=self.base, stdin=subprocess.PIPE
        )
        try:
            self.assertEqual(self.prune(), {"discarded": 0})
            self.assertTrue(old.is_dir())
        finally:
            process.communicate(timeout=30)
        self.assertEqual(self.prune(), {"discarded": 1})

    def test_other_names_and_symlinks_are_not_touched(self):
        self.archive(self.NEWEST)
        other = self.archive("manual-backup")
        suffixed = self.archive(self.OLDEST + ".bak")
        outside = self.base / "outside"
        shutil.copytree(self.source, outside / "copy")
        shutil.copytree(self.source, outside / "history" / self.OLDEST)
        (outside / "history/.discarded-old").mkdir()
        link = self.history() / self.OLDER
        link.symlink_to(outside / "copy")
        leftover = self.history() / ".discarded-link"
        leftover.symlink_to(outside / "copy")
        linked_history = self.history("rev-b")
        linked_history.parent.mkdir(parents=True)
        linked_history.symlink_to(outside / "history")
        before = contents(outside)
        self.assertEqual(self.prune(), {"discarded": 0})
        self.assertEqual(contents(outside), before)
        self.assertTrue((outside / "history/.discarded-old").is_dir())
        for path in (link, leftover, linked_history):
            self.assertTrue(path.is_symlink(), path)
        self.assertTrue(other.is_dir() and suffixed.is_dir())

    def test_removal_failure_is_reported_and_finished_by_the_next_switch(self):
        old = self.archive(self.OLDEST, "rev-b")
        leftover = old.with_name(".discarded-" + self.OLDEST)
        remove = shutil.rmtree

        def interrupted(path, *args, **kwargs):
            if Path(path) != leftover:
                return remove(path, *args, **kwargs)
            # Half removed: the record is already gone.
            (leftover / ".git/hermes-personal-source.json").unlink()
            raise OSError("fixture removal failure")

        advance(self.upstream, self.project)
        with patch.object(editable.shutil, "rmtree", interrupted):
            result = self.refresh()
        self.assertEqual(
            result,
            {
                "state": "updated",
                "release": None,
                "discarded": 0,
                "history_error": "fixture removal failure",
            },
        )
        self.assertFalse(self.marker.exists())
        self.assertTrue(leftover.is_dir())
        self.assertFalse(old.exists())
        advance(self.upstream, self.project, "third-release")
        # The leftover and the copy archived by the first switch.
        self.assertEqual(self.refresh(), {"state": "updated", "release": None, "discarded": 2})
        self.assertFalse(leftover.exists())
        self.assertEqual(len(list(self.history().iterdir())), 1)

    def test_nothing_is_discarded_unless_the_timer_switched(self):
        kept = [self.archive(self.OLDEST, "rev-b"), self.archive(self.OLDER, "rev-b")]
        kept.append(self.history("rev-b") / ".discarded-old")
        kept[-1].mkdir()

        def assert_untouched(state):
            self.assertEqual(self.refresh()["state"], state)
            self.assertTrue(all(path.is_dir() for path in kept), state)

        assert_untouched("unchanged")
        lock = self.project / "upstream.lock.json"
        lock.write_text(lock.read_text() + "\n")
        assert_untouched("unchanged")  # new digest: ensure runs without switching
        advance(self.upstream, self.project)
        with patch.object(editable, "running_processes", return_value=[12345]):
            assert_untouched("in-use")
        (self.source / "agent.py").write_text("print('unpublished')\n")
        assert_untouched("failed")
        assert_untouched("retry-later")
        result = ensure(self.project, self.source, preserve_existing=True)
        self.assertEqual(result["action"], "updated")
        self.assertTrue(all(path.is_dir() for path in kept))

    def test_timer_switch_discards_an_old_copy_of_another_distribution(self):
        old = self.archive(self.OLDEST, "rev-b")
        advance(self.upstream, self.project)
        self.assertEqual(self.refresh(), {"state": "updated", "release": None, "discarded": 1})
        self.assertFalse(old.exists())
        (archived,) = self.history().iterdir()
        self.assertEqual(git(archived, "rev-parse", "HEAD"), self.revision)


# One side of a race in its own process: it reports on stdout and pauses until a line on stdin.
RACER = """
import fcntl, json, sys
from pathlib import Path
from hermes_kubernetes.source import editable

role, root, source = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])

def say(text):
    print(text, flush=True)

lock = editable.lock

def reporting(handle):
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        say("blocked")
    lock(handle)

editable.lock = reporting

if role == "manual-pausing":
    rename, iterdir = Path.rename, Path.iterdir

    def paused(path, target):
        if path == source / "mine":
            say("moving")
            sys.stdin.readline()
        return rename(path, target)

    def mine_last(path):
        found = iterdir(path)
        return sorted(found, key=lambda child: child.name == "mine") if path == source else found

    Path.rename, Path.iterdir = paused, mine_last

if role == "timer-pausing":
    running = editable.running_processes

    def checked(path):
        found = running(path)
        if path.parent.parts[-3:] == ("rev-a", ".local", "source-history"):
            say("checked")
            sys.stdin.readline()
        return found

    editable.running_processes = checked

if role.startswith("manual"):
    say(editable.ensure(root, source, preserve_existing=True)["action"])
else:
    say(json.dumps(editable.refresh(root, source, root / ".local/source-refresh")))
"""


class CleanupRaceTests(unittest.TestCase):
    """A manual update of another --output against the timer of a second distribution."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        upstream, project, _ = fixture(base)
        instance = base / "instance"
        self.manual = instance / ".local/platform/rev-a"
        self.manual.parent.mkdir(parents=True)
        project.rename(self.manual)
        self.source = instance / "hermes-agent"
        ensure(self.manual, self.source)
        self.output = base / "elsewhere/copy"
        self.output.parent.mkdir()
        ensure(self.manual, self.output)
        advance(upstream, self.manual)
        self.timer = self.manual.with_name("rev-b")
        shutil.copytree(self.manual, self.timer)
        self.history = self.manual / ".local/source-history"

    def start(self, role, root, source):
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", RACER, role, str(root), str(source)],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def stop():
            process.kill()
            process.communicate()

        self.addCleanup(stop)
        return process

    def said(self, process):
        # Unbuffered reads, one byte at a time, so select never misses a buffered line.
        line = b""
        while not line.endswith(b"\n"):
            self.assertTrue(select.select([process.stdout], [], [], 60)[0], "no report in 60 s")
            byte = os.read(process.stdout.fileno(), 1)
            if not byte:
                self.fail(process.communicate(timeout=60)[1].decode())
            line += byte
        return line.decode().strip()

    def resume(self, process):
        process.stdin.write(b"\n")
        process.stdin.flush()

    def assert_manual_archive_survives(self, timer_role):
        (self.output / "mine").mkdir()
        (self.output / "mine/notes").write_text("untracked")
        manual = self.start("manual-pausing", self.manual, self.output)
        self.assertEqual(self.said(manual), "moving")
        timer = self.start(timer_role, self.timer, self.source)
        first = self.said(timer)
        self.resume(manual)
        outcome = self.said(manual)
        self.resume(timer)
        report = json.loads(self.said(timer))
        self.assertEqual((first, outcome), ("blocked", "updated"))
        self.assertEqual(report, {"state": "updated", "release": None, "discarded": 0})
        (archived,) = self.history.iterdir()
        self.assertEqual((archived / "mine/notes").read_text(), "untracked")

    def test_cleanup_waits_for_a_manual_update_that_is_still_archiving(self):
        self.assert_manual_archive_survives("timer")

    def test_copy_is_not_checked_while_a_manual_update_is_still_filling_it(self):
        self.assert_manual_archive_survives("timer-pausing")

    def test_manual_update_waits_while_the_cleanup_holds_a_checked_copy(self):
        old = self.history / "20000101T000000.000000Z-aaaaaaaaaaaa"
        shutil.copytree(self.output, old)
        timer = self.start("timer-pausing", self.timer, self.source)
        self.assertEqual(self.said(timer), "checked")
        manual = self.start("manual", self.manual, self.output)
        first = self.said(manual)
        self.resume(timer)
        report = json.loads(self.said(timer))
        self.assertEqual(first, "blocked")
        self.assertEqual(report, {"state": "updated", "release": None, "discarded": 1})
        self.assertEqual(self.said(manual), "updated")
        self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
