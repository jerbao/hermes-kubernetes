import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_kubernetes.source import desktop
from hermes_kubernetes.source.desktop import ICONS, brand, unbrand

ROOT = Path(__file__).resolve().parents[2]


def icons():
    return sorted(p.relative_to(ICONS) for p in ICONS.rglob("*") if p.is_file())


def fake_checkout(folder):
    for rel in icons():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"upstream-art")


class BrandTests(unittest.TestCase):
    def test_thirteen_icons_ship(self):
        self.assertEqual(len(icons()), 13)

    def test_brand_overwrites_every_destination_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            fake_checkout(source)
            brand(source)
            for rel in icons():
                self.assertEqual((source / rel).read_bytes(), (ICONS / rel).read_bytes(), rel)

    def test_missing_destination_raises_and_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            fake_checkout(source)
            missing = icons()[3]
            (source / missing).unlink()
            with self.assertRaises(FileNotFoundError) as caught:
                brand(source)
            self.assertIn(str(source / missing), str(caught.exception))
            self.assertFalse((source / missing).exists())

    def test_every_icon_has_a_destination_in_pinned_upstream(self):
        upstream = ROOT / "hermes-agent"
        if not upstream.is_dir():
            self.skipTest(f"{upstream} missing: the pinned upstream checkout was not done")
        for rel in icons():
            self.assertTrue((upstream / rel).is_file(), f"upstream does not have {rel}")


def git(source, *args):
    return subprocess.run(
        ["git", "-C", str(source), *args], check=True, capture_output=True, text=True
    ).stdout


def committed_checkout(folder):
    fake_checkout(folder)
    git(folder, "init", "-q")
    git(folder, "add", "-A")
    git(folder, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "upstream")


def snapshot(source):
    return {source / rel: (source / rel).read_bytes() for rel in icons()}


class UnbrandTests(unittest.TestCase):
    def test_brand_dirties_thirteen_files_and_unbrand_restores_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            committed_checkout(source)
            originals = snapshot(source)
            brand(source)
            self.assertEqual(len(git(source, "status", "--porcelain").splitlines()), 13)
            unbrand(originals)
            self.assertEqual(git(source, "status", "--porcelain"), "")


def run_build(source):
    """main --build with a build step that only brands the checkout."""
    with (
        patch.object(sys, "argv", ["desktop", "--build", "--source", str(source)]),
        patch.object(desktop, "ensure"),
        patch.object(desktop, "build", lambda root, source, target: brand(source)),
    ):
        desktop.main()


class MainTests(unittest.TestCase):
    def test_uncommitted_icon_edit_survives_brand_and_unbrand(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp).resolve()
            committed_checkout(source)
            (source / icons()[0]).write_bytes(b"my-own-art")
            before = snapshot(source)
            run_build(source)
            self.assertEqual(snapshot(source), before)

    def test_icon_missing_before_brand_does_not_break_the_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp).resolve()
            committed_checkout(source)
            gone = source / icons()[-1]
            gone.unlink()
            with self.assertRaises(FileNotFoundError):
                run_build(source)
            self.assertFalse(gone.exists())
            for rel in icons()[:-1]:
                self.assertEqual((source / rel).read_bytes(), b"upstream-art", rel)

    def test_art_left_by_an_interrupted_build_is_restored_from_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp).resolve()
            committed_checkout(source)
            brand(source)  # the interrupted build never reached unbrand
            run_build(source)
            self.assertEqual(git(source, "status", "--porcelain"), "")

    def test_failing_build_still_unbrands(self):
        argv = ["desktop", "--build", "--source", "/nonexistent"]
        with (
            patch.object(sys, "argv", argv),
            patch.object(desktop, "ensure"),
            patch.object(desktop, "build", side_effect=RuntimeError("boom")),
            patch.object(desktop, "unbrand") as unbrand_mock,
        ):
            with self.assertRaises(RuntimeError):
                desktop.main()
        unbrand_mock.assert_called_once_with({})


if __name__ == "__main__":
    unittest.main()
