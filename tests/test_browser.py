import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ydsync import browser  # noqa: E402


class TestBrowser(unittest.TestCase):
    def test_chromium_like(self):
        for n in ("/usr/bin/yandex-browser", "/usr/bin/google-chrome-stable", "C:\\Y\\Application\\browser.exe",
                  "C:\\E\\msedge.exe", "/opt/brave.com/brave/brave-browser"):
            self.assertTrue(browser.is_chromium_like(n), n)
        for n in ("/usr/bin/firefox", "/Applications/Safari.app/Contents/MacOS/Safari", "", None):
            self.assertFalse(browser.is_chromium_like(n), n)

    @unittest.skipIf(os.name == "nt", "разбор .desktop для Linux")
    def test_exec_from_desktop_file(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "applications"))
            with open(os.path.join(d, "applications", "ydb.desktop"), "w") as f:
                f.write('[Desktop Entry]\nName=Y\nExec=env FOO=1 "/opt/yandex/browser/yandex-browser" %U\n')
            old = os.environ.get("XDG_DATA_DIRS")
            os.environ["XDG_DATA_DIRS"] = d
            try:
                self.assertEqual(browser._linux_exec_from_desktop("ydb.desktop"), "/opt/yandex/browser/yandex-browser")
                self.assertIsNone(browser._linux_exec_from_desktop("nope.desktop"))
            finally:
                if old is None:
                    os.environ.pop("XDG_DATA_DIRS")
                else:
                    os.environ["XDG_DATA_DIRS"] = old
