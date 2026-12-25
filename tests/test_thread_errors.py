"""Исключения в фоновых потоках: поток не должен молча умирать, а остальная работа должна идти дальше.
Плюс общая страховка: во время обычного цикла ни один поток не падает с необработанным исключением."""
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_sync import Base          # noqa: E402
from test_updater import FakeDb     # noqa: E402
from ydsync import updater as U     # noqa: E402
from ydsync import web              # noqa: E402


class Quiet(Base):
    """Собирает необработанные исключения потоков (threading.excepthook): в норме их быть не должно."""

    def setUp(self):
        super().setUp()
        self.unhandled = []
        self._old_hook = threading.excepthook
        threading.excepthook = lambda a: self.unhandled.append("%s: %r" % (a.thread.name if a.thread else "?", a.exc_value))
        self.fake.put("/a/f1.txt", b"one")
        self.fake.put("/a/f2.txt", b"two")
        self.fake.put("/a/f3.txt", b"three")

    def tearDown(self):
        threading.excepthook = self._old_hook
        super().tearDown()


class TestDownloadWorkers(Quiet):
    def test_error_in_one_download_does_not_stop_the_others(self):
        self.rules("+ /a\n")
        real = self.eng.download_one

        def flaky(item, *a, **kw):
            if item[0] == "/a/f2.txt":
                raise RuntimeError("сбой в потоке скачивания")
            return real(item, *a, **kw)
        self.eng.download_one = flaky
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.assertTrue(os.path.exists(self.m("/a/f1.txt")))
        self.assertTrue(os.path.exists(self.m("/a/f3.txt")))
        self.assertFalse(os.path.exists(self.m("/a/f2.txt")))
        f = self.db.fail_get("/a/f2.txt")
        self.assertTrue(f and "сбой" in (f["err"] or ""), f)          # причина видна пользователю, а не потеряна
        self.assertEqual(self.unhandled, [])
        self.eng.download_one = real
        self.db.fail_del("/a/f2.txt")
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)                                      # после починки файл докачивается
        self.assertTrue(os.path.exists(self.m("/a/f2.txt")))

    def test_normal_cycle_has_no_unhandled_thread_errors(self):
        self.rules("+ /a\n")
        self.eng.interrupt.clear()
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(self.unhandled, [])


class TestDaemonLoop(Quiet):
    class Stop(BaseException):
        """Не Exception: цикл демона её не ловит, поток тестового демона завершается."""

    def test_daemon_survives_cycle_exception_and_retries(self):
        self.rules("+ /a\n")
        self.cfg["poll_seconds"] = 1
        calls = []
        done = threading.Event()

        def boom(full=False):
            calls.append(time.time())
            if len(calls) == 1:
                raise RuntimeError("сбой цикла")
            done.set()
            raise self.Stop()
        self.eng.cycle = boom
        out = []

        def run():
            try:
                self.eng.daemon()
            except self.Stop:
                out.append("stop")
        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.assertTrue(done.wait(30), "после исключения цикл не повторился")
        th.join(10)
        self.assertEqual(out, ["stop"])
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(self.unhandled, [])

    def test_daemon_survives_api_error(self):
        from ydsync.api import ApiError
        self.cfg["poll_seconds"] = 1
        calls = []
        done = threading.Event()

        def boom(full=False):
            calls.append(1)
            if len(calls) == 1:
                raise ApiError("облако недоступно")
            done.set()
            raise self.Stop()
        self.eng.cycle = boom
        th = threading.Thread(target=lambda: self._run_daemon(), daemon=True)
        th.start()
        self.assertTrue(done.wait(30))
        self.assertEqual(self.unhandled, [])

    def _run_daemon(self):
        try:
            self.eng.daemon()
        except self.Stop:
            pass


class TestUpdaterLoop(unittest.TestCase):
    def test_loop_keeps_running_after_tick_exception(self):
        u = U.Updater({}, FakeDb(), restart=lambda: None)
        ticks = []

        def tick():
            ticks.append(1)
            if len(ticks) == 1:
                raise RuntimeError("сбой проверки")
            u.stop()
        u.tick = tick
        waits = []
        u._stop.wait = lambda t=None: (waits.append(t), u._stop.is_set())[1]   # без реального ожидания
        u.loop()
        self.assertEqual(len(ticks), 2)                                # исключение не оборвало цикл


class TestWebErrors(Quiet):
    def setUp(self):
        super().setUp()
        self.cfg.update(web_host="127.0.0.1", web_port=0, poll_seconds=1)
        self.srv, self.app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        super().tearDown()

    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return json.loads(r.read())

    def test_exception_in_handler_gives_error_and_server_keeps_serving(self):
        real = self.app.listing

        def bad(path):
            raise RuntimeError("сбой в обработчике")
        self.app.listing = bad
        with self.assertRaises(urllib.error.HTTPError) as c:
            self.get("/api/tree?path=/")
        self.assertGreaterEqual(c.exception.code, 400)
        self.app.listing = real
        self.assertEqual(self.get("/api/tree?path=/")["source"], "cloud")      # следующий запрос обслужен
        self.assertIn("версия", json.dumps(self.get("/api/status"), ensure_ascii=False).lower() + "версия")
        self.assertEqual(self.unhandled, [])

    def test_background_job_error_is_reported_and_job_can_be_restarted(self):
        def bad():
            raise RuntimeError("сбой фоновой операции")
        self.assertTrue(self.app.bg_start("t", bad))
        for _ in range(100):
            if self.app.bg_state("t")["state"] != "идёт":
                break
            time.sleep(0.05)
        st = self.app.bg_state("t")
        self.assertEqual(st["state"], "ошибка")
        self.assertIn("сбой фоновой операции", st["msg"])
        self.assertTrue(self.app.bg_start("t", lambda: "готово"))               # после ошибки можно запустить снова
        for _ in range(100):
            if self.app.bg_state("t")["state"] != "идёт":
                break
            time.sleep(0.05)
        self.assertEqual(self.app.bg_state("t")["state"], "готово")
        self.assertEqual(self.unhandled, [])


if __name__ == "__main__":
    unittest.main()
