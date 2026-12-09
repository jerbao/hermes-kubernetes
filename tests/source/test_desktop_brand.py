import tempfile
import unittest
from pathlib import Path

from hermes_kubernetes.source.desktop import ICONS, brand

ROOT = Path(__file__).resolve().parents[2]


def icons():
    return sorted(p.relative_to(ICONS) for p in ICONS.rglob("*") if p.is_file())


def fake_checkout(folder):
    for rel in icons():
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"upstream-art")


class BrandTests(unittest.TestCase):
    def test_nine_icons_ship(self):
        self.assertEqual(len(icons()), 9)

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
            self.skipTest(f"{upstream} ausente: checkout do upstream fixado não foi feito")
        for rel in icons():
            self.assertTrue((upstream / rel).is_file(), f"upstream não tem {rel}")


if __name__ == "__main__":
    unittest.main()
