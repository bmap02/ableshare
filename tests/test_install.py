"""The exe installing the Remote Script into Live's User Library."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from companion import install  # noqa: E402


class Install(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ableshare-install-")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.lib = os.path.join(self.tmp, "User Library")  # no Remote Scripts folder yet, like a fresh Live
        self.target = os.path.join(self.lib, "Remote Scripts", "AbleShare")

    def test_installs_then_leaves_the_same_version_alone(self):
        [msg] = install.install([self.lib])
        self.assertIn("Installed", msg)
        self.assertEqual(install.script_version(self.target), install.script_version(install.SOURCE))
        self.assertFalse(os.path.exists(os.path.join(self.target, "__pycache__")))
        self.assertEqual(install.install([self.lib]), [])

    def test_replaces_another_version_completely(self):
        install.install([self.lib])
        with open(os.path.join(self.target, "surface.py"), "w", encoding="utf-8") as f:
            f.write('VERSION = "0.0.1"\n')
        open(os.path.join(self.target, "old.py"), "w").close()
        [msg] = install.install([self.lib])
        self.assertIn("Updated", msg)
        self.assertFalse(os.path.exists(os.path.join(self.target, "old.py")))
        self.assertEqual(install.script_version(self.target), install.script_version(install.SOURCE))

    def test_reads_the_user_library_live_is_set_to(self):
        cfg = os.path.join(self.tmp, "Ableton", "Live 12.1", "Preferences")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "Library.cfg"), "w", encoding="utf-8") as f:
            f.write('<Ableton><ContentLibrary><UserLibrary><LibraryProject Id="0"><ProjectName Value="User Library" />'
                    '<ProjectPath Value="D:/Music/Ableton" /></LibraryProject></UserLibrary></ContentLibrary></Ableton>')
        old = os.environ.get("APPDATA")
        os.environ["APPDATA"] = self.tmp
        try:
            self.assertEqual(install.user_libraries(), [os.path.normpath("D:/Music/Ableton/User Library")])
        finally:
            os.environ["APPDATA"] = old

    def test_uninstall_removes_the_script_and_settings_but_not_a_developers_link(self):
        install.install([self.lib])
        data = os.path.join(self.tmp, "AppData", "AbleShare")
        os.makedirs(data)
        open(os.path.join(data, "node_key"), "w").close()
        self.assertEqual(install.uninstall(data, [self.lib]), [])
        self.assertFalse(os.path.exists(self.target) or os.path.exists(data))
        self.assertEqual(install.uninstall(data, [self.lib]), [])  # already gone: nothing to report

        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(repo, "keep"))
        os.makedirs(os.path.dirname(self.target), exist_ok=True)
        if os.name == "nt":
            import subprocess
            subprocess.run(["cmd", "/c", "mklink", "/J", self.target, repo], check=True, capture_output=True)
        else:
            os.symlink(repo, self.target)
        install.uninstall(data, [self.lib])
        self.assertTrue(os.path.isdir(os.path.join(repo, "keep")))


if __name__ == "__main__":
    unittest.main()
