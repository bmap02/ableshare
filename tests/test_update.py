"""Finding a newer release on GitHub and swapping the exe for it."""

import hashlib
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from companion import update  # noqa: E402


def release(tag, digest=None):
    asset = {"name": "AbleShare.exe", "browser_download_url": "https://example/AbleShare.exe", "size": 3}
    if digest:
        asset["digest"] = digest
    return lambda: {"tag_name": tag, "assets": [{"name": "LICENSE"}, asset]}


class Latest(unittest.TestCase):

    def test_only_a_newer_version_is_offered(self):
        self.assertEqual(update.latest("0.6.17", release("v0.6.18", "sha256:ab")),
                         {"version": "0.6.18", "url": "https://example/AbleShare.exe", "size": 3, "sha256": "ab"})
        self.assertEqual(update.latest("0.6.9", release("v0.6.10"))["sha256"], None)  # 10 > 9, not as text
        self.assertIsNone(update.latest("0.6.17", release("v0.6.17")))
        self.assertIsNone(update.latest("0.7.0", release("v0.6.18")))

    def test_a_bad_answer_or_no_network_is_no_update(self):
        self.assertIsNone(update.latest("0.6.17", release("nightly")))
        self.assertIsNone(update.latest("0.6.17", lambda: {"tag_name": "v1.0.0", "assets": []}))
        self.assertIsNone(update.latest("0.6.17", mock.Mock(side_effect=OSError("offline"))))


class Swap(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ableshare-update-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.exe = os.path.join(self.tmp, "AbleShare.exe")
        with open(self.exe, "wb") as f:
            f.write(b"old")
        self.download = os.path.join(self.tmp, "download.exe")
        with open(self.download, "wb") as f:
            f.write(b"new")

    def rel(self, sha256):
        return {"version": "9.9.9", "url": pathlib.Path(self.download).as_uri(), "size": 3, "sha256": sha256}

    def test_the_new_exe_takes_the_old_ones_place_and_starts(self):
        with mock.patch("subprocess.Popen") as started:
            update.install_update(self.rel(hashlib.sha256(b"new").hexdigest()), self.exe)
        self.assertEqual(open(self.exe, "rb").read(), b"new")
        self.assertEqual(open(self.exe + ".old", "rb").read(), b"old")
        self.assertEqual(started.call_args[0][0], [self.exe])
        update.remove_old(self.exe)
        self.assertFalse(os.path.exists(self.exe + ".old"))

    def test_a_download_that_doesnt_match_changes_nothing(self):
        with mock.patch("subprocess.Popen") as started, self.assertRaises(OSError):
            update.install_update(self.rel("0" * 64), self.exe)
        self.assertEqual(open(self.exe, "rb").read(), b"old")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["AbleShare.exe", "download.exe"])
        started.assert_not_called()


if __name__ == "__main__":
    unittest.main()
