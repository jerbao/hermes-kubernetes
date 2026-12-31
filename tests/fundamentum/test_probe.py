"""fundamentum.probe._snapshot: which changed source files of a repo it fingerprints."""

import hashlib
import os
import pwd
import subprocess
import tempfile
import threading
import unittest
import unittest.mock

from fundamentum import probe


def git(root, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-C", root, *args], check=True, capture_output=True, env=env)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.root, "init", "-q", "-b", "main")
        git(
            self.root,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        )

    def snapshot(self):
        return probe._snapshot(self.root, {".py"}, set(), [], 100, 10000)

    def write(self, name):
        path = os.path.join(self.root, name)
        with open(path, "w") as f:
            f.write("x = 1\n")
        return path

    def test_staged_new_file_is_in_the_snapshot(self):
        path = self.write("staged.py")
        git(self.root, "add", "staged.py")
        self.assertIn(path, self.snapshot())

    def test_untracked_file_is_in_the_snapshot(self):
        path = self.write("loose.py")
        self.assertIn(path, self.snapshot())


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())

    def fingerprint(self, path, max_bytes):
        """_fingerprint in a thread, so that opening a FIFO fails the test instead of hanging it."""
        out = []
        worker = threading.Thread(
            target=lambda: out.append(probe._fingerprint(path, max_bytes)), daemon=True
        )
        worker.start()
        worker.join(5)
        if worker.is_alive():
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))  # lets the blocked reader go
            worker.join(5)
            self.fail(f"_fingerprint blocked on {path}")
        return out[0]

    def test_what_is_not_a_regular_file_is_described_without_being_opened(self):
        fifo, link = os.path.join(self.root, "fifo.py"), os.path.join(self.root, "link.py")
        os.mkfifo(fifo)
        os.symlink(fifo, link)
        for path in (fifo, link, self.root):
            for max_bytes in (0, 10000):  # a directory has a size too: not "big"
                with self.subTest(path=path, max_bytes=max_bytes):
                    self.assertRegex(self.fingerprint(path, max_bytes), r"^special:")

    def test_a_missing_path_has_no_fingerprint(self):
        self.assertIsNone(self.fingerprint(os.path.join(self.root, "gone.py"), 10000))

    def test_a_regular_file_is_hashed_and_a_big_one_is_described(self):
        path = os.path.join(self.root, "a.py")
        with open(path, "wb") as f:
            f.write(b"x = 1\n")
        self.assertEqual(self.fingerprint(path, 6), hashlib.sha1(b"x = 1\n").hexdigest())
        self.assertEqual(self.fingerprint(path, 5), f"big:6:{os.stat(path).st_mtime_ns}")


class ScratchTests(unittest.TestCase):
    def test_tilde_in_scratch_dirs_is_expanded(self):
        home = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        with unittest.mock.patch.dict(os.environ, {"HOME": home}):
            facts = probe.inspect({"scratch": ["~/bench"]})
        self.assertEqual(facts["scratch"], [os.path.join(home, "bench")])


class GoneFoldersTests(unittest.TestCase):
    def test_only_the_folders_that_cannot_be_entered_are_gone(self):
        with tempfile.TemporaryDirectory() as root:
            file, shut = os.path.join(root, "f"), os.path.join(root, "shut")
            open(file, "w").close()
            os.mkdir(shut, 0o600)
            missing = os.path.join(root, "missing")
            gone = [missing, file, "~/missing"]
            if not os.access(shut, os.X_OK):  # root enters anything
                gone.append(shut)
            with unittest.mock.patch.dict(os.environ, {"HOME": root}):
                facts = probe.inspect({"cwd": root, "folders": [root, "~", *gone]})
            self.assertEqual(facts["gone"], gone)

    def test_nothing_is_gone_when_no_folder_is_asked_for(self):
        self.assertEqual(probe.inspect({"cwd": "/nonexistent-aegis"})["gone"], [])


class TopsAndPhysicalTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))

    def source(self, *parts):
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("x = 1\n")
        return path

    def inspect(self, **request):
        return probe.inspect({"cwd": self.root, "suffixes": [".py"], **request})

    def test_tops_answers_for_the_folder_of_each_source_found(self):
        repo = os.path.join(self.root, "repo")
        named = self.source("repo", "named", "a.py")
        self.source("repo", "globbed", "b.py")
        loose = self.source("loose", "c.py")
        self.source("repo", "other", "notes.txt")
        git(repo, "init", "-q")
        request = {
            "paths": [named, loose, "repo/other/notes.txt", "repo/absent/d.py"],
            "globs": ["repo/globbed/*.py"],
        }
        before = self.inspect(**request)
        self.assertEqual(before["repos"], {})
        after = self.inspect(**request, tops=True)
        self.assertEqual(
            after.pop("repos"),
            {
                os.path.join(repo, "named"): repo,
                os.path.join(repo, "globbed"): repo,
                os.path.dirname(loose): None,
            },
        )
        before.pop("repos")
        self.assertEqual(after, before)

    def test_tops_stops_at_its_limit_and_keeps_the_repos_asked_for(self):
        paths = [self.source(f"d{n:02}", "a.py") for n in range(probe.MAX_TOPS + 3)]
        asked = os.path.join(self.root, "asked")
        repos = self.inspect(paths=paths, repos=[asked], tops=True)["repos"]
        near = [os.path.dirname(p) for p in paths[: probe.MAX_TOPS]]
        self.assertEqual(list(repos), [asked, *near])

    def test_tops_runs_no_git_for_a_folder_in_scratch(self):
        repo = os.path.join(self.root, "repo")
        paths = [
            self.source("repo", "bench", "a.py"),
            self.source("repo", "bench", "deep", "b.py"),
            self.source("repo", "bench2", "c.py"),  # a sibling that only starts alike
        ]
        git(repo, "init", "-q")
        scratch = [os.path.join(repo, "bench")]
        repos = self.inspect(paths=paths, scratch=scratch, tops=True)["repos"]
        self.assertEqual(repos, {os.path.join(repo, "bench2"): repo})

    def test_tops_starts_no_git_once_its_budget_is_spent(self):
        paths = [self.source(f"d{n}", "a.py") for n in range(4)]
        now = [100.0]

        def slow_git(folder):
            now[0] += probe.TOPS_BUDGET / 2

        clock = unittest.mock.patch.object(probe.time, "monotonic", lambda: now[0])
        toplevel = unittest.mock.patch.object(probe, "_toplevel", side_effect=slow_git)
        with clock, toplevel as ran:
            repos = self.inspect(paths=paths, tops=True)["repos"]
        near = [os.path.dirname(p) for p in paths[:2]]
        self.assertEqual((list(repos), ran.call_count), (near, 2))

    def test_physical_resolves_the_link_of_cwd_before_dot_dot(self):
        target = self.source("repo", "src", "a.py")
        os.mkdir(os.path.join(self.root, "repo", "sub"))
        link = os.path.join(self.root, "link")
        os.symlink(os.path.join(self.root, "repo", "sub"), link)
        request = {"cwd": link, "paths": ["../src/a.py"]}
        plain = self.inspect(**request)
        found = plain["paths"]["../src/a.py"]
        self.assertEqual(
            (found["real"], found["exists"]), (os.path.join(self.root, "src", "a.py"), False)
        )
        physical = self.inspect(**request, physical=True)
        found = physical["paths"]["../src/a.py"]
        self.assertEqual(
            (physical["cwd"], found["real"], found["exists"]),
            (os.path.join(self.root, "repo", "sub"), target, True),
        )


class UserHomeTests(unittest.TestCase):
    def test_tilde_with_a_user_name_is_expanded_only_for_a_real_user(self):
        root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        path = os.path.join(root, "a.py")
        with open(path, "w") as f:
            f.write("x = 1\n")
        me = pwd.getpwuid(os.getuid())
        mine = f"~{me.pw_name}/{os.path.relpath(path, me.pw_dir)}"
        nobody = "~aegis-nobody/a.py"
        found = probe.inspect({"cwd": root, "paths": [mine, nobody]})["paths"]
        self.assertEqual((found[mine]["real"], found[mine]["exists"]), (path, True))
        self.assertEqual(found[nobody]["real"], os.path.join(root, nobody))


if __name__ == "__main__":
    unittest.main()
