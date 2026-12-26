import logging
import os
import tempfile
import unittest

from ydsync import cli


class TestDaemonMarker(unittest.TestCase):
    def test_unclean_previous_start_is_reported_and_clean_exit_removes_marker(self):
        with tempfile.TemporaryDirectory() as d:
            mk = os.path.join(d, "daemon.run")
            with open(mk, "w", encoding="utf-8") as f:
                f.write("версия 0.0.1, PID 1, с 2026-01-01 00:00:00")
            with self.assertLogs("ydsync", level="INFO") as cm:
                cli._daemon_marker({"state_dir": d})
            text = "\n".join(cm.output)
            self.assertIn("завершился без чистой остановки", text)
            self.assertIn("демон запущен", text)
            self.assertTrue(os.path.exists(mk))
            with open(mk, encoding="utf-8") as f:
                self.assertIn("PID %d" % os.getpid(), f.read())

    def test_first_start_has_no_warning(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertLogs("ydsync", level="INFO") as cm:
                cli._daemon_marker({"state_dir": d})
            self.assertNotIn("без чистой остановки", "\n".join(cm.output))


if __name__ == "__main__":
    unittest.main()
