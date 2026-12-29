"""Панель мониторинга (0.48.0) и поведение при заполнении диска."""
import errno
import json
import urllib.error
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


class _Srv(Base):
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


class TestCopiesIndex(unittest.TestCase):
    def test_query_uses_partial_index(self):
        from ydsync import db as _db
        import sqlite3
        c = sqlite3.connect(":memory:")
        c.executescript(_db.SCHEMA_CLOUD)
        plan = c.execute("EXPLAIN QUERY PLAN SELECT path FROM nodes WHERE type='file' AND path LIKE '% (облако до замены %'").fetchall()
        self.assertIn("nodes_copies", str(plan))


class TestMonitor(_Srv):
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
        self.assertIn("s.upload.pending.new", html)
        self.assertIn("function fillTree(", html)
        self.assertIn("lgCopy", html)
        self.assertIn("/api/dlq/purge", html)
        self.assertNotIn("byDir", html)          # pending - словарь, а не число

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


class TestReveal(_Srv):
    """Показать в проводнике: запуск файлового менеджера подменяется, проверяются пути и ограничения."""

    def post(self, path, body):
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-YD": "1", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_status_flag_follows_platform(self):
        with mock.patch("ydsync.reveal.available", return_value=True):
            self.assertTrue(self.get("/api/status")["reveal"])
        with mock.patch("ydsync.reveal.available", return_value=False):
            self.assertFalse(self.get("/api/status")["reveal"])

    def test_reveal_existing_file_and_folder(self):
        d = os.path.join(self.cfg["mirror_root"], "a")
        os.makedirs(d)
        f = os.path.join(d, "f.txt")
        open(f, "w").close()
        with mock.patch("ydsync.reveal.available", return_value=True), mock.patch("ydsync.reveal.show", return_value=None) as sh:
            self.assertEqual(self.post("/api/reveal", {"path": "/a/f.txt"})[0], 200)
            self.assertEqual(self.post("/api/reveal", {"path": "/a"})[0], 200)
        self.assertEqual([c.args[0] for c in sh.call_args_list], [f, d])

    def test_missing_local_copy_gives_error_and_traversal_is_refused(self):
        with mock.patch("ydsync.reveal.available", return_value=True):
            code, j = self.post("/api/reveal", {"path": "/a/нет.txt"})
            self.assertEqual(code, 400)
            self.assertIn("нет на этом компьютере", j["error"])
            self.assertEqual(self.post("/api/reveal", {"path": "/a/../../etc"})[0], 400)

    def test_refused_without_desktop(self):
        with mock.patch("ydsync.reveal.available", return_value=False), mock.patch("ydsync.reveal.show") as sh:
            self.assertEqual(self.post("/api/reveal", {"path": "/a"})[0], 403)
        sh.assert_not_called()

    def test_commands_per_platform(self):
        from ydsync import reveal
        with mock.patch.object(reveal.sys, "platform", "win32"):
            c = reveal.command("C:/x/a b.txt")
            self.assertTrue(c[0][0].startswith('explorer /select,"') and c[0][0].endswith('a b.txt"'))
        with mock.patch.object(reveal.sys, "platform", "darwin"):
            self.assertEqual(reveal.command("/x/a")[0][0], ["open", "-R", "/x/a"])
        with mock.patch.object(reveal.sys, "platform", "linux"), mock.patch("shutil.which", return_value="/usr/bin/dbus-send"):
            c = reveal.command("/x/a b")
            self.assertIn("array:string:file:///x/a%20b", c[0][0])
            self.assertEqual(c[-1][0], ["xdg-open", "/x"])

    def test_show_falls_back_to_next_command(self):
        from ydsync import reveal
        calls = []

        class R:
            def __init__(self, rc):
                self.returncode, self.stderr = rc, b"boom"

        def run(cmd, **k):
            calls.append(cmd[0])
            return R(1 if cmd[0] == "dbus-send" else 0)
        with mock.patch.object(reveal.sys, "platform", "linux"), mock.patch("shutil.which", return_value="/x"), \
                mock.patch("subprocess.run", run), mock.patch("os.path.lexists", return_value=True):
            self.assertIsNone(reveal.show("/x/a"))
        self.assertEqual(calls, ["dbus-send", "xdg-open"])


class TestUploadDeleted(Base):
    def test_upload_stops_when_file_removed_mid_transfer(self):
        lp = self.m("/a/big.bin")
        os.makedirs(os.path.dirname(lp))
        open(lp, "wb").write(b"x" * 5000)
        sent = []

        def put(href, path, size, progress=None, cancel=None):
            for i in range(1, 6):
                progress(i * 1000)
                sent.append(i)
                if i == 2:
                    os.remove(lp)
                time.sleep(2.1)                      # проверка наличия файла идёт не чаще раза в 2 с
        with mock.patch.object(self.eng.api, "put_file", put), \
                mock.patch.object(self.eng.api, "upload_href", return_value="http://h"), \
                mock.patch.object(self.eng.api, "ensure_dirs"):
            res = self.eng.up.upload_one("/a/big.bin", lp, False)
        self.assertIsNone(res)
        self.assertLess(len(sent), 5)                # не досылали до конца
        self.assertNotIn("/a/big.bin", self.eng.active)


class TestArchiveCloudNames(Base):
    def test_windows_sanitized_names_show_cloud_names(self):
        from ydsync import archive, names
        eng = self.eng
        eng.fs_win = True
        day = "2026-12-29"
        cp = '/видео/Ролик "Ракета": v3.mov'
        comps = [names.sanitize_win(x) for x in cp.split("/") if x]
        ap = os.path.join(eng.archive_root, day, *comps)
        os.makedirs(os.path.dirname(ap))
        open(ap, "wb").write(b"x")
        eng.db.arch_put(ap, cp, "m" * 32, 1, 1.0)
        d = archive.list_dir(eng, day + "/видео", fresh=True)
        it = d["items"][0]
        self.assertEqual(it["name"], 'Ролик "Ракета": v3.mov')
        self.assertEqual(it["disk"], comps[-1])
        self.assertNotEqual(it["name"], it["disk"])
        # папка без собственной записи берёт имя из записи внутри
        cp2 = '/a:b/f.txt'
        ap2 = os.path.join(eng.archive_root, day, names.sanitize_win("a:b"), "f.txt")
        os.makedirs(os.path.dirname(ap2))
        open(ap2, "wb").write(b"y")
        eng.db.arch_put(ap2, cp2, "n" * 32, 1, 1.0)
        top = archive.list_dir(eng, day, fresh=True)["items"]
        self.assertIn("a:b", [x["name"] for x in top])

    def test_non_windows_names_unchanged(self):
        from ydsync import archive
        self.eng.fs_win = False
        day = "2026-12-29"
        ap = os.path.join(self.eng.archive_root, day, "f.txt")
        os.makedirs(os.path.dirname(ap))
        open(ap, "wb").write(b"x")
        it = archive.list_dir(self.eng, day, fresh=True)["items"][0]
        self.assertEqual(it["name"], "f.txt")
        self.assertNotIn("disk", it)


class TestDlqPurge(_Srv):
    def post(self, path, body):
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-YD": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def test_purge_from_queue_trashes_file_and_empty_folder(self):
        db = self.eng.db
        db.dlq_add([("/z/sub/f1.txt", "m1", 5, "2026-01-01T00:00:00+00:00"), ("/z/sub/f2.txt", "m2", 6, "2026-01-01T00:00:00+00:00"),
                    ("/z/other/f3.txt", "m3", 7, "2026-01-01T00:00:00+00:00")])
        calls = []
        state = {"/z/sub": [], "/z": [{"name": "other"}]}              # sub опустела, в /z ещё есть other
        with mock.patch.object(self.eng.api, "trash", lambda p: calls.append(p)), \
                mock.patch.object(self.eng.api, "list_dir", lambda p: state.get(p, [{"name": "x"}])):
            r = self.post("/api/dlq/purge", {"paths": ["/z/sub/f1.txt", "/z/sub/f2.txt"]})
        self.assertEqual((r["done"], r["failed"], r["dirs"]), (2, [], 1))
        self.assertEqual(calls, ["/z/sub/f1.txt", "/z/sub/f2.txt", "/z/sub"])   # /z не тронута: в ней ещё есть other
        self.assertEqual([x["path"] for x in self.get("/api/dlq")["items"]], ["/z/other/f3.txt"])

    def test_cloud_error_keeps_queue_record(self):
        self.eng.db.dlq_add([("/z/f.txt", "m", 5, "2026-01-01T00:00:00+00:00")])

        def boom(p):
            raise RuntimeError("нет связи")
        with mock.patch.object(self.eng.api, "trash", boom):
            r = self.post("/api/dlq/purge", {"paths": ["/z/f.txt"]})
        self.assertEqual((r["done"], len(r["failed"])), (0, 1))
        self.assertEqual(len(self.get("/api/dlq")["items"]), 1)

    def test_nonempty_or_unknown_folder_is_not_trashed(self):
        self.eng.db.dlq_add([("/z/f.txt", "m", 5, "2026-01-01T00:00:00+00:00")])
        calls = []
        with mock.patch.object(self.eng.api, "trash", lambda p: calls.append(p)), \
                mock.patch.object(self.eng.api, "list_dir", lambda p: None):     # папки в облаке нет
            r = self.post("/api/dlq/purge", {"paths": ["/z/f.txt"]})
        self.assertEqual((r["done"], r["dirs"]), (1, 0))
        self.assertEqual(calls, ["/z/f.txt"])


class TestNoUpPurge(_Srv):
    def mk(self, name, data=b"x"):
        lp = self.m("/a/" + name)
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        open(lp, "wb").write(data)
        self.eng.db.noup_put("/a/" + name, len(data), 1.0)
        return lp

    def post(self, path, body):
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-YD": "1", "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def test_purge_trashes_in_cloud_and_removes_locally(self):
        a, b = self.mk(".dropbox.attr"), self.mk("keep.txt")
        calls = []
        with mock.patch.object(self.eng.api, "trash", lambda p: calls.append(p)), \
                mock.patch.object(self.eng.api, "list_dir", lambda p: [{"name": "keep.txt"}]):
            r = self.post("/api/noup_purge", {"paths": ["/a/.dropbox.attr"]})
        self.assertEqual((r["done"], r["failed"], r["left"]), (1, [], 1))
        self.assertEqual(calls, ["/a/.dropbox.attr"])
        self.assertFalse(os.path.exists(a))
        self.assertTrue(os.path.exists(b))                          # неотмеченное не тронуто
        self.assertEqual([x["path"] for x in self.get("/api/noup")["items"]], ["/a/keep.txt"])

    def test_cloud_error_keeps_file_and_record(self):
        a = self.mk(".localized")

        def boom(p):
            raise RuntimeError("нет связи")
        with mock.patch.object(self.eng.api, "trash", boom):
            r = self.post("/api/noup_purge", {"paths": ["/a/.localized"]})
        self.assertEqual(r["done"], 0)
        self.assertEqual(len(r["failed"]), 1)
        self.assertTrue(os.path.exists(a))
        self.assertEqual(self.eng.db.noup_count(), 1)

    def test_records_of_missing_files_disappear(self):
        a = self.mk("gone.txt")
        self.mk("here.txt")
        os.remove(a)
        j = self.get("/api/noup")
        self.assertEqual([x["path"] for x in j["items"]], ["/a/here.txt"])
        self.assertEqual(j["total"], 1)


class TestAdoptTwin(Base):
    def setUp(self):
        super().setUp()
        self.data = b"z" * 5000
        self.fake.put('/v/Ролик "Р".mov', self.data)
        self.eng.cycle(full=True)                                  # индекс облака (без выбора файл не скачивается)
        self.rules("+ /v\n")
        self.lp = self.m("/v/Ролик -Р-.mov")                         # своё имя, облако его не знает
        os.makedirs(os.path.dirname(self.lp))
        open(self.lp, "wb").write(self.data)

    def test_download_adopts_same_content_under_other_name(self):
        import hashlib
        md5 = hashlib.md5(self.data).hexdigest()
        with mock.patch("ydsync.engine_dl.ADOPT_MIN", 1), mock.patch.object(self.eng.api, "fetch") as fetch:
            ok = self.eng.download_one(('/v/Ролик "Р".mov', md5, len(self.data), None))
        self.assertTrue(ok)
        fetch.assert_not_called()
        self.assertEqual(self.eng.local_path('/v/Ролик "Р".mov'), self.lp)       # имя запомнено
        self.assertEqual(self.eng.db.fsnames_all()['/v/Ролик "Р".mov'], "Ролик -Р-.mov")
        self.assertIn("/v/Ролик -Р-.mov", self.eng.up.cancel_paths)
        self.assertTrue(os.path.exists(self.lp))

    def test_different_content_is_not_adopted(self):
        import hashlib
        open(self.lp, "wb").write(b"q" * 5000)
        md5 = hashlib.md5(self.data).hexdigest()
        with mock.patch("ydsync.engine_dl.ADOPT_MIN", 1):
            self.assertFalse(self.eng.adopt_twin_on_disk('/v/Ролик "Р".mov', md5, len(self.data)))
        self.assertNotIn('/v/Ролик "Р".mov', self.eng.fsn)

    def test_upload_adopts_instead_of_sending_second_copy(self):
        import hashlib
        md5 = hashlib.md5(self.data).hexdigest()
        self.eng.cycle(full=True)                                  # с выбором облачный файл скачивается и индексируется...
        q = self.eng.local_path('/v/Ролик "Р".mov')
        os.remove(q)                                               # ...а потом пропадает с устройства: остаётся «только в облаке»
        self.eng.db.local_del('/v/Ролик "Р".mov')
        sent = []
        with mock.patch("ydsync.uploader.ADOPT_MIN", 1), mock.patch.object(self.eng.api, "put_file", lambda *a, **k: sent.append(1)), \
                mock.patch.object(self.eng.api, "upload_href", return_value="http://h"):
            res = self.eng.up.upload_one("/v/Ролик -Р-.mov", self.lp, False)
        self.assertIsNone(res)
        self.assertEqual(sent, [])
        self.assertEqual(self.eng.db.fsnames_all()['/v/Ролик "Р".mov'], "Ролик -Р-.mov")
        self.assertEqual(md5, self.eng.db.local_get('/v/Ролик "Р".mov')["md5"])


if __name__ == "__main__":
    unittest.main()
