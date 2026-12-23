import hashlib
import json
import struct
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = ROOT / "hermes-agent"
GROUP = "patches/0035-dashboard-nyra-favicon.patch"
ICO = "web/public/favicon.ico"
# read from the lock: the shallow checkout only holds the pinned commit
OLD_REVISION = json.loads((ROOT / "upstream.lock.json").read_text())["revision"]
GENERATE = "generate_icons.py"
COPY = f"COPY {ICO} /tmp/hermes-icons/{ICO}"
NEXT_STAGE = "FROM runtime_base AS frontend_build"


def ico_frames(data):
    reserved, kind, count = struct.unpack_from("<HHH", data, 0)
    assert (reserved, kind) == (0, 1), "not an ICO"
    frames = {}
    for i in range(count):
        w, h, _, _, _, _, size, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
        frames[(w or 256, h or 256)] = data[offset : offset + size]
    return frames


def line_of(lines, text, startswith=False):
    hits = [
        i for i, line in enumerate(lines) if (line.startswith(text) if startswith else text in line)
    ]
    assert len(hits) == 1, f"{text!r}: {len(hits)} lines"
    return hits[0]


class FaviconLockTests(unittest.TestCase):
    def test_group_is_in_series_and_lock_with_matching_sha256(self):
        series = json.loads((ROOT / "patches/series.json").read_text())
        group = [g for g in series["groups"] if g["path"] == GROUP]
        self.assertEqual(len(group), 1)
        self.assertIn(ICO, group[0]["files"])
        lock = json.loads((ROOT / "upstream.lock.json").read_text())
        entry = [p for p in lock["patches"] if p["path"] == GROUP]
        self.assertEqual(len(entry), 1)
        digest = hashlib.sha256((ROOT / GROUP).read_bytes()).hexdigest()
        self.assertEqual(entry[0]["sha256"], digest)


@unittest.skipUnless(
    UPSTREAM.is_dir(), f"{UPSTREAM} missing: the pinned upstream checkout was not done"
)
class FaviconCheckoutTests(unittest.TestCase):
    def test_favicon_is_ico_with_exactly_16_32_48(self):
        frames = ico_frames((UPSTREAM / ICO).read_bytes())
        self.assertEqual({w for w, _ in frames}, {16, 32, 48})
        self.assertTrue(all(w == h for w, h in frames))

    def test_48px_frame_differs_from_old_upstream_art(self):
        old = subprocess.run(
            ["git", "-C", str(UPSTREAM), "show", f"{OLD_REVISION}:{ICO}"],
            check=True,
            capture_output=True,
        ).stdout
        new = ico_frames((UPSTREAM / ICO).read_bytes())[(48, 48)]
        self.assertNotEqual(new, ico_frames(old)[(48, 48)])

    def test_dockerfile_copies_favicon_after_generate_and_before_frontend_stage(self):
        lines = (UPSTREAM / "Dockerfile").read_text().splitlines()
        generate = line_of([l if l.startswith("RUN") else "" for l in lines], GENERATE)
        copy = line_of(lines, COPY, startswith=True)
        stage = line_of(lines, NEXT_STAGE, startswith=True)
        self.assertLess(generate, copy)
        self.assertLess(copy, stage)


if __name__ == "__main__":
    unittest.main()
