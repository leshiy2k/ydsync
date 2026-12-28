import os
import sys
import tempfile
import unittest
import importlib.util

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
ROOT = os.path.dirname(os.path.dirname(__file__))
MAKE_VERSION_PATH = os.path.join(ROOT, "packaging", "desktop", "make-version.py")
SPEC = importlib.util.spec_from_file_location("ydsync_make_version", MAKE_VERSION_PATH)
make_version = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(make_version)


class TestWindowsVersion(unittest.TestCase):
    def test_make_version_writes_all_program_metadata_files(self):
        with tempfile.TemporaryDirectory() as outdir:
            make_version.main("0.46.7", outdir)
            for name in ("ydsync", "ydsync-daemon", "ydsync-tray"):
                path = os.path.join(outdir, name + ".txt")
                self.assertTrue(os.path.isfile(path), path)
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
                self.assertIn("ProductName", text)
                self.assertIn("'0.46.7'", text)

    def test_windows_build_uses_absolute_version_directory(self):
        workflow_path = os.path.join(ROOT, ".github", "workflows", "build-desktop.yml")
        spec_path = os.path.join(ROOT, "packaging", "desktop", "ydsync.spec")
        with open(workflow_path, "r", encoding="utf-8") as f:
            workflow = f.read()
        with open(spec_path, "r", encoding="utf-8") as f:
            spec = f.read()

        self.assertIn("YDSYNC_WIN_VERSION_DIR: ${{ github.workspace }}/build-desktop/version", workflow)
        self.assertIn("make-version.py $env:VER $env:YDSYNC_WIN_VERSION_DIR", workflow)
        self.assertIn("os.path.abspath(vdir if os.path.isabs(vdir) else os.path.join(root, vdir))", spec)
