"""Which files a download writes: none when the output is standard output."""

import unittest

from fundamentum.shell import parse


class DownloadTest(unittest.TestCase):
    def test_planned_files(self):
        for command, files in (
            ("wget -qO- http://x", []),
            ("wget -qOout http://x", ["/w/out"]),
            ("curl -soout http://x", ["/w/out"]),
            ("curl -sO http://x/f", ["/w/f"]),
        ):
            with self.subTest(command=command):
                self.assertEqual(parse(command, "/w").files, files)
