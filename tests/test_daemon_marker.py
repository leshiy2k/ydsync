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


class TestRestartMarker(unittest.TestCase):
    def test_restart_from_web_removes_marker(self):
        """Перезапуск из веб-интерфейса выходит через os._exit (atexit не вызывается): метка снимается заранее,
        и следующий запуск не пишет «завершился без чистой остановки»."""
        from ydsync import autostart
        old = list(autostart.PRE_EXIT)
        try:
            with tempfile.TemporaryDirectory() as d:
                mk = os.path.join(d, "daemon.run")
                with self.assertLogs("ydsync", level="INFO") as cm:
                    cli._daemon_marker({"state_dir": d})
                    self.assertTrue(os.path.exists(mk))
                    for fn in autostart.PRE_EXIT:
                        fn()
                self.assertFalse(os.path.exists(mk))
                self.assertIn("перезапуск по просьбе веб-интерфейса", "\n".join(cm.output))
        finally:
            autostart.PRE_EXIT[:] = old


class TestGracefulTerm(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "SIGTERM-обработчик только для POSIX")
    def test_sigterm_handler_exits_cleanly(self):
        import signal
        from unittest import mock
        old = signal.getsignal(signal.SIGTERM)
        try:
            cli._graceful_term(logging.getLogger("ydsync"))
            h = signal.getsignal(signal.SIGTERM)
            self.assertTrue(callable(h) and h is not old)
            with mock.patch.object(cli, "_HARD_EXIT") as hard, \
                    self.assertLogs("ydsync", level="INFO") as lg, self.assertRaises(SystemExit) as cm:
                h(signal.SIGTERM, None)
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("получен сигнал остановки", "\n".join(lg.output))
            for t in cli._TERM_TIMER:
                t.cancel()                                # иначе через 8 с настоящий os._exit убил бы сам pytest
            hard.assert_not_called()                      # страховочный таймер ещё не сработал (8 с)
        finally:
            signal.signal(signal.SIGTERM, old)


if __name__ == "__main__":
    unittest.main()
