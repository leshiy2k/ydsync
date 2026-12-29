"""Панель мониторинга (0.48.0) и поведение при заполнении диска."""
import errno
import json
import os
import sys
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_sync import Base          # noqa: E402
from ydsync import web  # noqa: E402
from ydsync.enghelp import DiskFull  # noqa: E402


class TestDiskFull(Base):
    def setUp(self):
        super().setUp()
        self.fake.put("/a/big.bin", b"x" * 5000)
        self.rules("+ /a\n")

    def test_enospc_while_writing_is_fatal_not_retried(self):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(self.eng.api, "fetch", boom), mock.patch("time.sleep") as sl:
            with self.assertRaises(DiskFull):
                self.eng.download_one(("/a/big.bin", self.fake.md5("/a/big.bin") if hasattr(self.fake, "md5") else None, 5000, None))
        self.assertEqual(len(calls), 1)                  # повторов нет
        sl.assert_not_called()
        self.assertFalse(os.path.exists(self.m("/a/big.bin")))      # на место ничего не встало

    def test_batch_sets_fatal_and_keeps_other_files_intact(self):
        self.fake.put("/a/ok.txt", b"ok")
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(open(self.m("/a/ok.txt"), "rb").read(), b"ok")
        self.fake.put("/a/second.bin", b"y" * 100)
        with mock.patch.object(self.eng.api, "fetch", side_effect=OSError(errno.ENOSPC, "full")):
            self.eng.cycle(full=False)
        self.assertTrue(self.eng.fatal)
        self.assertEqual(open(self.m("/a/ok.txt"), "rb").read(), b"ok")      # уже скачанное цело
        self.assertFalse(os.path.exists(self.m("/a/second.bin")))

    def test_low_free_space_stops_before_download(self):
        class DU:
            free = 1 << 20
            total = 1 << 30
            used = 1 << 30
        self.cfg["min_free_gb"] = 1
        with mock.patch("shutil.disk_usage", return_value=DU()):
            with self.assertRaises(DiskFull):
                self.eng.download_one(("/a/big.bin", None, 5000, None))
        self.assertFalse(os.path.exists(self.m("/a/big.bin")))

    def test_other_oserror_is_still_retried(self):
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise OSError(errno.EIO, "io")
        with mock.patch.object(self.eng.api, "fetch", boom), mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError):
                self.eng.download_one(("/a/big.bin", None, 5000, None))
        self.assertEqual(len(calls), 4)


class TestMonitor(Base):
    def setUp(self):
        super().setUp()
        self.cfg.update(web_host="127.0.0.1", web_port=0, poll_seconds=1)
        self.srv, self.app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.app.mon.stop()
        super().tearDown()

    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return json.loads(r.read())

    def test_monitor_endpoint_and_samples(self):
        j = self.get("/api/monitor")
        for k in ("samples", "errors_by_day", "db", "disk", "scan", "failed", "api"):
            self.assertIn(k, j)
        self.assertEqual({f["name"] for f in j["db"]}, {"cloud.db", "state.db", "events.db"})
        mon = self.app.mon
        mon._stop.set()
        time.sleep(0.2)
        mon._last = None
        mon.sample(now=1000.0)                                   # первый замер только запоминает счётчики
        self.eng.bytes_done += 3_000_000
        self.eng.up_bytes += 1_000_000
        s = mon.sample(now=1060.0)
        self.assertAlmostEqual(s["dl"], 50000.0)
        self.assertAlmostEqual(s["up"], 1_000_000 / 60)
        self.assertEqual(len(self.get("/api/monitor")["samples"]), 1)

    def test_errors_counted_by_day(self):
        import logging
        lg = logging.getLogger("ydsync")
        lg.warning("проверка предупреждения")
        lg.error("проверка ошибки")
        d = self.get("/api/monitor")["errors_by_day"][0]
        self.assertEqual(d["day"], time.strftime("%Y-%m-%d"))
        self.assertGreaterEqual(d["warn"], 1)
        self.assertGreaterEqual(d["err"], 1)

    def test_page_has_monitor_tab(self):
        with urllib.request.urlopen(self.url + "/") as r:
            html = r.read().decode("utf-8")
        self.assertIn('data-t="mon"', html)
        self.assertIn("async function loadMon(", html)
        self.assertIn("s.upload.pending.new", html)          # pending - словарь, а не число

    def test_full_scan_attempts_are_recorded(self):
        self.eng.note_full("завершён", time.time() - 90)
        self.eng.errors = 2
        self.eng.note_full("ошибки (2)", time.time() - 10)
        a = self.get("/api/monitor")["full_attempts"]
        self.assertEqual([x["result"] for x in a], ["ошибки (2)", "завершён"])      # новые сверху
        self.assertEqual(a[0]["errors"], 2)
        for i in range(25):
            self.eng.note_full("прерван", time.time())
        self.assertEqual(len(self.get("/api/monitor")["full_attempts"]), 20)

    def test_cycle_full_with_error_records_attempt(self):
        self.fake.put("/a/x.txt", b"x")
        self.rules("+ /a\n")
        with mock.patch.object(self.eng.api, "fetch", side_effect=OSError(errno.ENOSPC, "full")):
            self.eng.cycle(full=True)
        a = self.get("/api/monitor")["full_attempts"]
        self.assertTrue(a and a[0]["result"] != "завершён")

    def test_recent_errors_have_text(self):
        import logging
        logging.getLogger("ydsync").error("тестовая ошибка обхода")
        r = self.get("/api/monitor")["recent"]
        self.assertEqual(r[0]["msg"], "тестовая ошибка обхода")

    def test_sample_upload_queue_is_a_number(self):
        self.app.mon._stop.set()                 # фоновый поток не мешает ручным замерам
        time.sleep(0.2)
        self.app.mon._last = None
        self.app.mon.sample(now=1000.0)
        self.eng.bytes_done += 1
        s = self.app.mon.sample(now=1060.0)
        self.assertIsInstance(s["upq"], int)


if __name__ == "__main__":
    unittest.main()
