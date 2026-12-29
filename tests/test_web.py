import json
import os
import sys
import threading
import shutil
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_sync import Base          # noqa: E402
from ydsync import config as cfgmod  # noqa: E402
from ydsync import web              # noqa: E402


class TestWeb(Base):
    def setUp(self):
        super().setUp()
        import logging
        logging.getLogger("ydsync").setLevel(logging.INFO)
        self.fake.put("/a/f1.txt", b"one")
        self.fake.put("/a/sub/f2.txt", b"two" * 1000)
        self.fake.put("/a/sub/deep/f3.txt", b"three")
        self.fake.put("/b/g.txt", b"nope")
        self.cfg.update(web_host="127.0.0.1", web_port=0, poll_seconds=1)
        self.srv, self.app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        super().tearDown()

    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return json.loads(r.read())

    def post(self, path, body=None, hdr=True):
        req = urllib.request.Request(self.url + path, json.dumps(body or {}).encode(), method="POST",
                                     headers={"X-YD": "1"} if hdr else {})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def names(self, path):
        return {e["name"]: e for e in self.get("/api/tree?path=" + urllib.request.quote(path))["items"]}

    def test_page_and_tree_from_cloud(self):
        with urllib.request.urlopen(self.url + "/") as r:
            self.assertIn("ydsync", r.read().decode())
        root = self.names("/")
        self.assertEqual(set(root), {"a", "b"})
        self.assertFalse(root["a"]["selected"])
        self.assertEqual(self.get("/api/tree?path=/")["source"], "cloud")

    def test_select_semantics(self):
        self.post("/api/select", {"path": "/a", "selected": True})
        a = self.names("/")["a"]
        self.assertTrue(a["selected"])
        sub = self.names("/a")["sub"]
        self.assertTrue(sub["selected"])               # наследуется
        self.post("/api/select", {"path": "/a/sub", "selected": False})
        self.assertTrue(self.names("/")["a"]["partial"])   # внутри есть исключение
        self.assertFalse(self.names("/a")["sub"]["selected"])
        # выбор родителя снимает правила внутри
        self.post("/api/select", {"path": "/a", "selected": True})
        self.assertTrue(self.names("/a")["sub"]["selected"])
        self.assertEqual(self.sel.rules, [("/a", True)])
        # снять выбор: правило убирается совсем
        self.post("/api/select", {"path": "/a", "selected": False})
        self.assertEqual(self.sel.rules, [])

    def test_listing_of_just_scanned_dir_sees_buffered_rows(self):
        """Папка уже в scanned, а её дети ещё в буфере БД (обход не успел сбросить): список не должен быть пустым."""
        db = self.eng.db
        db.put_nodes([("/zz/x.txt", "/zz", "file", "m", 1, "t")])      # в буфере, на диск не сброшено
        db.mark_scanned("/zz")
        self.eng.scanned.add("/zz")
        self.assertTrue(db._nodes)
        self.assertEqual(set(self.names("/zz")), {"x.txt"})

    def test_unselect_frees_local_immediately(self):
        """«Оставить только в облаке»: файлы убираются сразу, не дожидаясь конца цикла."""
        import os, time
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.assertTrue(self.eng.cycle(full=True))
        lp = self.eng.local_path("/a/f1.txt")
        self.assertTrue(os.path.exists(lp))
        self.eng.in_cycle = True                       # как будто идёт долгий обход
        self.post("/api/select", {"path": "/a", "selected": False})
        lp2 = self.eng.local_path("/a/sub/f2.txt")
        for _ in range(100):
            if not os.path.exists(lp) and not os.path.exists(lp2):
                break
            time.sleep(0.1)
        self.assertFalse(os.path.exists(lp))
        self.assertFalse(os.path.exists(self.eng.local_path("/a/sub/f2.txt")))
        self.eng.in_cycle = False

    def test_failed_file_shows_in_tree_and_status(self):
        import time
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.assertTrue(self.eng.cycle(full=True))
        self.eng.db.fail_put("/a/f1.txt", 19, time.time(), time.time() + 86400, "не удалось скачать")
        os.remove(self.eng.local_path("/a/f1.txt"))
        self.eng.db.local_del("/a/f1.txt") if hasattr(self.eng.db, "local_del") else None
        self.app.cache.clear()
        t = self.get("/api/tree?path=/a")
        e = [x for x in t["items"] if x["name"] == "f1.txt"][0]
        self.assertTrue(e.get("fail"), e)
        self.assertTrue(e["fail"]["dead"])
        self.assertEqual(self.get("/api/status")["failed"], 1)

    def test_status_reports_disk_version(self):
        from ydsync import __version__
        s = self.get("/api/status")
        self.assertEqual(s["disk_version"], __version__)
        self.app._dv = (time.time(), "9.9.9")
        self.assertEqual(self.get("/api/status")["disk_version"], "9.9.9")

    def test_select_root_rejected_and_csrf(self):
        with self.assertRaises(urllib.error.HTTPError) as c:
            self.post("/api/select", {"path": "/", "selected": True})
        self.assertEqual(c.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as c:
            self.post("/api/select", {"path": "/a", "selected": True}, hdr=False)
        self.assertEqual(c.exception.code, 403)
        self.assertEqual(self.sel.rules, [])

    def test_pin(self):
        self.post("/api/pin", {"path": "/b", "pinned": True})
        b = self.names("/")["b"]
        self.assertTrue(b["pinned"] and b["pin_own"] and not b["selected"])
        self.assertTrue(self.names("/b")["g.txt"]["pinned"])
        self.post("/api/pin", {"path": "/b", "pinned": False})
        self.assertFalse(self.names("/")["b"]["pinned"])

    def test_daemon_reacts_to_web(self):
        th = threading.Thread(target=self.eng.daemon, daemon=True)
        th.start()
        self.post("/api/select", {"path": "/a", "selected": True})
        deadline = time.time() + 20
        while time.time() < deadline and len(self.tree()) < 3:
            time.sleep(0.2)
        self.assertEqual(self.tree(), {"/a/f1.txt", "/a/sub/f2.txt", "/a/sub/deep/f3.txt"})
        # после обхода папка читается из индекса и показывает скачанное
        a = self.names("/")["a"]
        self.assertEqual(self.get("/api/tree?path=/a")["source"], "index")
        deadline = time.time() + 10
        while time.time() < deadline and self.names("/")["a"].get("local_files") != 3:
            time.sleep(0.2)
        a = self.names("/")["a"]
        self.assertEqual((a["files"], a["local_files"]), (3, 3))
        self.assertTrue(self.names("/a")["f1.txt"]["downloaded"])
        # снятие выбора из веба удаляет копии
        self.post("/api/select", {"path": "/a/sub", "selected": False})
        deadline = time.time() + 20
        while time.time() < deadline and len(self.tree()) > 1:
            time.sleep(0.2)
        self.assertEqual(self.tree(), {"/a/f1.txt"})
        st = self.get("/api/status")
        self.assertIn(st["phase"], ("ожидание", "проверка", "обход облака", "загрузка", "очистка", "поиск изменений на устройстве", "выгрузка", "выгрузка новых папок", "перепроверка папок"))
        self.assertEqual(st["version"], web.__version__)
        self.assertFalse(st["no_login"])
        self.assertIsInstance(st["active"], list)
        self.assertTrue(any("снят выбор" in l for l in self.get("/api/log")["lines"]))

    def test_log_filters(self):
        import logging
        lg = logging.getLogger("ydsync")
        lg.warning("тест-фильтр: сбой сети alpha beta")
        lg.error("тест-фильтр: ошибка записи alpha")
        lg.info("тест-фильтр: обычная запись gamma")
        lg.info("загрузка: 0.0 МБ/с, 0.0 файлов/с тест-фильтр")
        lg.info("429 по методам: resources=1 тест-фильтр")
        def g(**kw):
            d = {"q": "тест-фильтр"}
            d.update(kw)
            return self.get("/api/log?" + urllib.parse.urlencode(d))["lines"]
        self.assertEqual(len(g()), 5)
        self.assertEqual(len(g(quiet=1)), 3)
        w = g(level="warning")
        self.assertEqual(len(w), 2)
        self.assertTrue(all(" WARNING " in l or " ERROR " in l for l in w))
        e = g(level="error")
        self.assertEqual(len(e), 1)
        self.assertIn("ошибка записи", e[0])
        self.assertEqual(len(g(q="тест-фильтр ALPHA")), 2)           # несколько слов: все сразу, без учёта регистра
        self.assertEqual(g(q="тест-фильтр gamma", quiet=1)[0].split(" ", 3)[3][:11], "тест-фильтр")
        j = self.get("/api/log?n=1")
        self.assertEqual(len(j["lines"]), 1)
        self.assertGreaterEqual(j["errors"], 2)

    def test_log_errors_not_pushed_out_by_noise(self):
        ring = web.LogRing(n=50, nerr=20)
        mk = lambda lvl, m: __import__("logging").LogRecord("ydsync", lvl, "x", 1, m, None, None)
        ring.emit(mk(30, "важная ошибка"))
        for i in range(200):
            ring.emit(mk(20, "загрузка: %d" % i))
        self.assertEqual(len(ring.buf), 50)
        self.assertEqual(len(ring.query(100, "all")), 50)
        self.assertEqual(len(ring.query(100, "warning")), 1)        # общий буфер забит статистикой, ошибка сохранилась
        self.assertEqual(ring.query(100, "all", quiet=True), [])

    def test_unrelated_settings_do_not_restart_cycle(self):
        cp = os.path.join(self.tmp, "config2.toml")
        open(cp, "w", encoding="utf-8").write('download_workers = 3\n')
        self.app.config_path = cp
        calls = []
        orig = self.eng.request_cycle
        self.eng.request_cycle = lambda *a, **k: (calls.append(1), orig(*a, **k))[1]
        self.post("/api/settings", {"values": {"update_portainer_url": "https://x:1"}})
        self.assertEqual(calls, [])                         # обновление через Portainer на синхронизацию не влияет
        self.post("/api/settings", {"values": {"download_workers": "7"}})
        self.assertEqual(calls, [1])                        # а скачивание влияет

    def test_settings(self):
        cp = os.path.join(self.tmp, "config.toml")
        with open(cp, "w", encoding="utf-8") as f:
            f.write('# комментарий\ndownload_workers = 3  # потоки\nmirror_root = "/x"\n')
        self.app.config_path = cp
        st = self.get("/api/settings")
        self.assertTrue(st["writable"])
        self.assertNotIn("web_password", [f["value"] for f in st["fields"] if f["kind"] == "secret" and f["value"]])
        r = self.post("/api/settings", {"values": {"download_workers": "12", "mirror_root": "/new/place",
                                                    "web_password": "", "on_unselect": "archive"},
                                  "mirror_action": "keep"})
        self.assertEqual(r["restart_required"], ["mirror_root"])
        self.assertEqual(self.cfg["download_workers"], 12)
        self.assertEqual(self.cfg["on_unselect"], "archive")
        self.post("/api/settings", {"values": {"upload_enabled": "true"}})
        self.assertIs(self.cfg["upload_enabled"], True)
        self.assertIn("upload_enabled = true", open(cp, encoding="utf-8").read())
        st = self.get("/api/status")
        self.assertTrue(st["upload"]["enabled"])
        self.post("/api/up_confirm", {"what": "restore"})
        self.post("/api/settings", {"values": {"upload_enabled": "false"}})
        txt = open(cp, encoding="utf-8").read()
        self.assertIn("# комментарий", txt)
        self.assertIn("download_workers = 12  # потоки", txt)
        self.assertIn('mirror_root = "/new/place"', txt)
        self.assertIn('on_unselect = "archive"', txt)
        self.assertEqual(self.cfg["mirror_root"], self.cfg["mirror_root"])
        for bad in ({"download_workers": "0"}, {"on_unselect": "boom"}, {"mirror_root": "rel/../x"},
                    {"nope": "1"}, {"web_port": "abc"}):
            with self.assertRaises(urllib.error.HTTPError) as c:
                self.post("/api/settings", {"values": bad})
            self.assertEqual(c.exception.code, 400)

    def test_big_delete_needs_confirmation(self):
        for i in range(6):
            self.fake.put("/c/f%d.txt" % i, b"x%d" % i)
        self.cfg["max_delete"] = 3
        self.rules("+ /c\n")
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(len(self.tree()), 6)
        self.post("/api/select", {"path": "/c", "selected": False})
        self.eng.cycle(full=False)
        self.assertEqual(len(self.tree()), 6)
        self.assertEqual(self.get("/api/status")["blocked_delete"], 6)
        self.eng.allow_big_delete()
        self.eng.cycle(full=False)
        self.assertEqual(self.tree(), set())
        self.assertEqual(self.get("/api/status")["blocked_delete"], 0)


class TestEmptyProgress(TestWeb):
    def test_empty_scan_reports_progress(self):
        self.app.empty_scan()
        for _ in range(100):
            v = self.app.empty_view()
            if v["state"] != "running":
                break
            time.sleep(0.1)
        v = self.app.empty_view()
        self.assertEqual(v["state"], "done")
        r = self.app.empty_state
        self.assertIn("items", r)


class TestPlacesApi(TestWeb):
    def wait_job(self):
        for _ in range(200):
            st = self.get("/api/places")["state"]
            if st and st["state"] != "running":
                return st
            time.sleep(0.05)
        self.fail("перенос не закончился")

    def test_set_move_and_remove(self):
        import tempfile
        place = tempfile.mkdtemp(prefix="plc")
        self.addCleanup(lambda: shutil.rmtree(place, ignore_errors=True))
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        mirror_f = os.path.join(self.cfg["mirror_root"], "a", "sub", "f2.txt")
        self.assertTrue(os.path.isfile(mirror_f))
        self.post("/api/places/set", {"path": "/a/sub", "dir": place, "move": True})
        self.assertEqual(self.wait_job()["state"], "done")
        self.assertEqual(open(os.path.join(place, "f2.txt"), "rb").read(), b"two" * 1000)
        self.assertEqual(open(os.path.join(place, "deep", "f3.txt"), "rb").read(), b"three")
        self.assertFalse(os.path.exists(mirror_f))
        self.assertEqual(self.get("/api/places")["items"], [{"path": "/a/sub", "dir": os.path.abspath(place), "online": True}])
        self.assertEqual(self.names("/a")["sub"]["place"], os.path.abspath(place))
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.assertIn("/a/sub/f2.txt", self.fake.files)                      # перенос не воспринят как удаление
        self.post("/api/places/remove", {"path": "/a/sub", "move": True})
        self.assertEqual(self.wait_job()["state"], "done")
        self.assertTrue(os.path.isfile(mirror_f))
        self.assertEqual(os.listdir(place), [])
        self.assertEqual(self.get("/api/places")["items"], [])

    def test_validation(self):
        import tempfile
        place = tempfile.mkdtemp(prefix="plc")
        self.addCleanup(lambda: shutil.rmtree(place, ignore_errors=True))
        for body in ({"path": "/", "dir": place}, {"path": "/nope", "dir": place},
                     {"path": "/a", "dir": place + "_missing"}, {"path": "/a", "dir": self.cfg["mirror_root"]},
                     {"path": "/a", "dir": "relative/dir"}):
            with self.assertRaises(urllib.error.HTTPError, msg=str(body)):
                self.post("/api/places/set", body)


class TestEmptyStop(TestWeb):
    def test_stop_returns_immediately_even_if_cloud_request_hangs(self):
        gate = threading.Event()
        real = self.eng.api.list_dir

        def slow(path, *a, **k):
            gate.wait(5)                                   # «зависший» запрос к облаку
            return real(path, *a, **k)
        self.eng.api.list_dir = slow
        try:
            self.app.empty_scan(deep=True)
            for _ in range(100):
                if (self.app.empty_state.get("progress") or {}).get("phase", "").startswith("облако"):
                    break
                time.sleep(0.05)
            t0 = time.time()
            self.app.empty_stop()
            self.assertLess(time.time() - t0, 1.0)
            v = self.app.empty_view()
            self.assertEqual(v["state"], "done")
            self.assertTrue(v.get("partial"))
            gate.set()
            time.sleep(0.5)
            self.assertEqual(self.app.empty_view()["state"], "done")   # поздний итог потока не затирает остановку
        finally:
            gate.set()
            self.eng.api.list_dir = real


class TestEmptyDeleteWhileRunning(TestWeb):
    def test_deleted_during_scan_do_not_reappear(self):
        items = [{"path": "/a", "cloud": True, "local": False}, {"path": "/a/b", "cloud": True, "local": False},
                 {"path": "/c", "cloud": True, "local": False}]
        self.app.empty_deleted = {"/a"}
        self.app.empty_state = {"state": "running", "items": [], "progress": {"phase": "x", "n": 0, "t0": time.time(),
                                                                              "items": items}}
        v = self.app.empty_view()
        self.assertEqual([i["path"] for i in v["items"]], ["/c"])        # /a и вложенная /a/b не вернулись


class TestEmptyDeleteJob(TestWeb):
    """Удаление пустых папок идёт в фоне, ход виден в /api/empty (строка состояния показывает, что делается)."""

    def _wait(self, cond, sec=5.0):
        t = time.time() + sec
        while time.time() < t:
            if cond():
                return True
            time.sleep(0.02)
        return False

    def test_progress_and_summary(self):
        gate = threading.Event()
        seen = []

        def fake(paths):
            seen.append(paths[0])
            gate.wait(5)
            bad = paths[0] == "/b"
            return {"results": [{"path": paths[0], "ok": not bad, "msg": "в облаке есть файлы" if bad else ""}]}
        self.app.empty_delete = fake
        r = self.post("/api/empty/delete_start", {"paths": ["/a", "/b", "/c"]})
        self.assertEqual(r["total"], 3)
        self.assertTrue(self._wait(lambda: seen == ["/a"]))
        d = self.get("/api/empty")["deleting"]
        self.assertEqual((d["state"], d["total"], d["done"], d["cur"]), ("running", 3, 0, "/a"))
        gate.set()
        self.assertTrue(self._wait(lambda: self.get("/api/empty")["deleting"]["state"] == "done"))
        d = self.get("/api/empty")["deleting"]
        self.assertEqual((d["done"], d["ok"], d["badn"], d["cur"]), (3, 2, 1, ""))
        self.assertEqual(d["bad"][0]["path"], "/b")

    def test_second_start_while_running_is_refused(self):
        gate = threading.Event()
        self.app.empty_delete = lambda paths: (gate.wait(5), {"results": [{"path": paths[0], "ok": True, "msg": ""}]})[1]
        self.post("/api/empty/delete_start", {"paths": ["/a", "/b"]})
        with self.assertRaises(ValueError):
            self.app.empty_delete_start(["/c"])
        gate.set()
        self.assertTrue(self._wait(lambda: self.app.empty_view()["deleting"]["state"] == "done"))

    def test_stop_after_current(self):
        gate = threading.Event()
        calls = []

        def fake(paths):
            calls.append(paths[0])
            gate.wait(5)
            return {"results": [{"path": paths[0], "ok": True, "msg": ""}]}
        self.app.empty_delete = fake
        self.app.empty_delete_start(["/a", "/b", "/c"])
        self.assertTrue(self._wait(lambda: calls == ["/a"]))
        self.app.empty_stop()
        gate.set()
        self.assertTrue(self._wait(lambda: self.app.empty_view()["deleting"]["state"] == "done"))
        d = self.app.empty_view()["deleting"]
        self.assertEqual((d["done"], d["stopped"]), (1, True))
        self.assertEqual(calls, ["/a"])


class TestArchiveCleanNow(TestWeb):
    def test_clean_now_dry_and_real(self):
        root = self.cfg["archive_root"]
        old = os.path.join(root, "2020-01-01")
        os.makedirs(os.path.join(old, "a"))
        open(os.path.join(old, "a", "f.txt"), "w").write("x")
        self.cfg["archive_keep_days"] = 30
        r = self.post("/api/archive/clean", {"dry": True})
        self.assertEqual(r["folders"], ["2020-01-01"])
        self.assertTrue(os.path.exists(old))                       # пробный вызов ничего не удаляет
        r = self.post("/api/archive/clean", {})
        self.assertEqual(r["removed"], 1)
        self.assertFalse(os.path.exists(old))
        self.cfg["archive_keep_days"] = 0
        self.assertEqual(self.post("/api/archive/clean", {"dry": True})["folders"], [])


class TestOpen(TestWeb):
    def wait_job(self, jid, states=("done", "error", "cancelled")):
        deadline = time.time() + 15
        while time.time() < deadline:
            j = [x for x in self.get("/api/jobs")["jobs"] if x["id"] == jid][0]
            if j["state"] in states:
                return j
            time.sleep(0.1)
        self.fail("задание не завершилось")

    def test_open_downloads_into_mirror_and_marks_synced(self):
        data = bytes(range(256)) * 12000
        self.fake.put("/a/doc.bin", data)
        jid = self.post("/api/open", {"path": "/a/doc.bin"})["id"]
        j = self.wait_job(jid)
        self.assertEqual((j["state"], j["done"], j["size"]), ("done", len(data), len(data)))
        self.assertEqual(j["local"], self.m("/a/doc.bin"))          # лёг туда, где лежит при синхронизации
        self.assertEqual(self.tree(), {"/a/doc.bin"})
        self.assertIsNotNone(self.db.local_get("/a/doc.bin"))       # помечен как синхронизированный
        self.assertTrue(self.eng.wanted("/a/doc.bin"))              # и стоит на синхронизации
        self.assertEqual(self.fake.uploads, [])
        with urllib.request.urlopen(self.url + "/api/file?path=/a/doc.bin") as r:
            self.assertEqual(r.read(), data)
            self.assertIn("inline", r.headers["Content-Disposition"])
        req = urllib.request.Request(self.url + "/api/file?path=/a/doc.bin&dl=1", headers={"Range": "bytes=10-19"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual((r.status, r.read()), (206, data[10:20]))
            self.assertIn("attachment", r.headers["Content-Disposition"])
        n = self.fake.requests
        jid2 = self.post("/api/open", {"path": "/a/doc.bin"})["id"]
        self.assertEqual(self.wait_job(jid2)["state"], "done")     # повторно из зеркала
        self.assertLessEqual(self.fake.requests - n, 3)

    def test_active_content_is_served_only_as_download(self):
        """html/svg из облака открываются в origin интерфейса: отдаём только как скачивание и с nosniff."""
        for name, body in (("evil.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>"),
                           ("page.html", b"<html><script>1</script></html>")):
            self.fake.put("/a/" + name, body)
            jid = self.post("/api/open", {"path": "/a/" + name})["id"]
            self.assertEqual(self.wait_job(jid)["state"], "done")
            with urllib.request.urlopen(self.url + "/api/file?path=/a/" + name) as r:
                self.assertEqual(r.read(), body)
                self.assertIn("attachment", r.headers["Content-Disposition"])
                self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    def test_opened_file_survives_cycles_with_upload_on(self):
        self.fake.put("/a/keep.bin", b"k" * 5000)
        self.cfg.update(upload_enabled=True, upload_grace_minutes=0, upload_scan_minutes=0)
        self.wait_job(self.post("/api/open", {"path": "/a/keep.bin"})["id"])
        for _ in range(2):
            self.eng.interrupt.clear()
            self.eng.cycle(full=True)
        self.assertEqual(open(self.m("/a/keep.bin"), "rb").read(), b"k" * 5000)
        self.assertEqual(self.fake.uploads, [])
        self.assertEqual(self.fake.trashed, [])
        self.assertEqual(self.eng.errors, 0)

    def test_open_uses_mirror_when_synced(self):
        self.fake.put("/a/f.txt", b"hello")
        self.rules("+ /a\n")
        self.assertTrue(self.eng.cycle(full=True))
        j = self.wait_job(self.post("/api/open", {"path": "/a/f.txt"})["id"])
        self.assertEqual(j["local"], self.m("/a/f.txt"))

    def test_cancel_leaves_no_partial(self):
        self.fake.put("/a/big.bin", b"z" * 3_000_000)
        job = {"cancel": threading.Event(), "size": 0, "done": 0}
        job["cancel"].set()
        from ydsync.api import Cancelled
        with self.assertRaises(Cancelled):
            self.eng.fetch_for_open("/a/big.bin", job)
        left = [f for d, _, fs in os.walk(self.cfg["mirror_root"]) for f in fs]
        self.assertEqual(left, [])
        self.assertIsNone(self.eng.locate("/a/big.bin"))
        self.assertFalse(self.eng.wanted("/a/big.bin"))

    def test_open_missing_file_error_and_dir_rejected(self):
        j = self.wait_job(self.post("/api/open", {"path": "/a"})["id"])
        self.assertEqual(j["state"], "error")
        j = self.wait_job(self.post("/api/open", {"path": "/nope.txt"})["id"])
        self.assertEqual(j["state"], "error")
        with self.assertRaises(urllib.error.HTTPError) as c:
            self.get("/api/file?path=/a/f1.txt")
        self.assertEqual(c.exception.code, 404)


class TestActive(Base):
    def test_active_reports_path_and_progress(self):
        import threading
        from ydsync.api import Api
        self.fake.put("/z/big.bin", b"b" * 2_000_000)
        self.rules("+ /z\n")
        seen = []
        orig = Api.fetch

        def spy(href, tmp, size, progress=None, cancel=None):
            r = orig(href, tmp, size, progress=progress, cancel=cancel)
            seen.append({k: dict(v) for k, v in self.eng.active.items()})
            return r
        Api.fetch = staticmethod(spy)
        try:
            self.assertTrue(self.eng.cycle(full=True))
        finally:
            Api.fetch = staticmethod(orig)
        self.assertEqual(list(seen[0]), ["/z/big.bin"])
        self.assertEqual(seen[0]["/z/big.bin"]["done"], 2_000_000)
        self.assertEqual(self.eng.active, {})


class TestInterrupt(Base):
    def test_interrupt_skips_queue(self):
        for i in range(5):
            self.fake.put("/z/f%d.txt" % i, b"x")
        self.rules("+ /z\n")
        self.eng.interrupt.set()
        self.assertFalse(self.eng.cycle(full=True))
        self.assertEqual(self.tree(), set())
        self.eng.interrupt.clear()
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(len(self.tree()), 5)


class TestAuthAndConfig(unittest.TestCase):
    def test_basic_auth(self):
        class A:
            pass
        h = web.make_handler(A(), "admin", "pw")
        self.assertTrue(h)

    def test_mini_toml(self):
        d = cfgmod._mini_toml('a = 1\nb = 2.5\nc = "x y" # c\nd = true\n# z\n[sec]\ne = \'q\'\n')
        self.assertEqual(d, {"a": 1, "b": 2.5, "c": "x y", "d": True, "e": "q"})
        self.assertEqual(cfgmod._mini_toml('s = "a#b"'), {"s": "a#b"})


class TestIndexAllStop(TestWeb):
    def test_info_and_stop(self):
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        info = self.get("/api/index_info")
        self.assertGreater(info["left"], 0)
        self.assertEqual(info["state"], "idle")
        # остановка до начала чтения: состояние сразу idle, ничего не висит
        self.post("/api/index_all")
        self.assertEqual(self.get("/api/index_info")["state"], "pending")
        self.post("/api/index_all", {"stop": True})
        self.assertEqual(self.get("/api/index_info")["state"], "idle")
        # остановка во время чтения: обход выходит, прочитанное остаётся, непрочитанное можно дочитать
        self.post("/api/index_all")
        self.eng.index_cancel.set()
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(self.eng.index_state, "idle")
        self.assertFalse(self.eng.index_cancel.is_set())
        self.assertGreater(self.get("/api/index_info")["left"], 0)
        self.post("/api/index_all")
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(self.get("/api/index_info")["left"], 0)
        self.assertEqual(self.eng.index_state, "done")


class TestDirStatsNoLock(TestWeb):
    def test_tree_stats_do_not_take_db_lock(self):
        """Счётчики папок в дереве не берут общий замок базы: тяжёлый расчёт не должен класть весь интерфейс."""
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.cycle(full=True)
        import threading
        res = {}

        def call():
            res["t"] = self.app._dir_stats("/", True, True, False, True)
        with self.db.lock:                      # общий замок занят (как при долгом расчёте)
            th = threading.Thread(target=call)
            th.start()
            th.join(10)
            self.assertFalse(th.is_alive(), "расчёт счётчиков папки ждёт общий замок базы")
        self.assertIn("unscanned", res["t"])

    def test_same_dir_is_not_calculated_twice_at_once(self):
        self.app._dbusy.add("/a")                # эту папку уже считает другой запрос
        self.assertEqual(self.app._dir_stats("/a", True, False, False, True), {})
        self.app._dbusy.discard("/a")


class TestBigJsonBody(TestWeb):
    def test_body_over_64k_is_not_truncated(self):
        """Запрос с тысячами путей (>64 КБ) читается целиком, а не обрезается."""
        paths = ["/x/%s/file%d.txt" % ("d" * 80, i) for i in range(2000)]      # около 200 КБ
        self.post("/api/up_delete_act", {"paths": paths, "action": "restore"})      # раньше: HTTP 400 «Unterminated string»

    def test_body_over_limit_gets_413(self):
        old, web.JSON_MAX = web.JSON_MAX, 1000
        try:
            req = urllib.request.Request(self.url + "/api/select", b"x" * 2000, method="POST", headers={"X-YD": "1"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req)
            self.assertEqual(cm.exception.code, 413)
        finally:
            web.JSON_MAX = old


class TestWebHistorySearchTrash(TestWeb):
    def test_history_search_index_trash(self):
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        h = self.get("/api/history?path=/a")["items"]
        self.assertTrue(any(x["kind"] == "скачан" and x["path"] == "/a/f1.txt" for x in h))
        self.fake.put("/Прошивки/Файл_Тест.zip", b"z")
        # поиск до индексации: нашёл только прочитанное; кириллица без учёта регистра
        r = self.get("/api/search?q=f1")
        self.assertEqual([x["path"] for x in r["items"]], ["/a/f1.txt"])
        self.assertGreater(r["unscanned"], 0)
        self.post("/api/index_all")
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        r = self.get("/api/search?q=" + urllib.request.quote("файл_тест"))
        self.assertEqual([x["path"] for x in r["items"]], ["/Прошивки/Файл_Тест.zip"])
        self.assertEqual(r["items"][0]["folder"], "/Прошивки")
        self.assertEqual(r["unscanned"], 0)
        self.assertEqual(self.eng.index_state, "done")
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/api/search?q=a")
        # корзина: удалить в облаке, найти в списке, восстановить
        self.fake.trash_delete("/b/g.txt")
        tr = self.get("/api/trash")["items"]
        self.assertEqual(tr[0]["origin"], "/b/g.txt")
        res = self.post("/api/trash/restore", {"ids": [tr[0]["id"]]})
        self.assertTrue(res["results"][0]["ok"], res)
        self.assertIn("/b/g.txt", self.fake.files)
        self.fake.trash_delete("/b/g.txt")
        tr = self.get("/api/trash")["items"]
        res = self.post("/api/trash/purge", {"ids": [tr[0]["id"]]})
        self.assertTrue(res["results"][0]["ok"], res)
        self.assertEqual(self.get("/api/trash")["items"], [])


class TestTrashBrowse(TestWeb):
    def raw(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return r.read()

    def test_browse_trash_folder_and_open_files(self):
        import hashlib
        self.fake.put("/t/one.bin", b"ONE-DATA")
        self.fake.put("/t/sub/two.bin", b"TWO")
        self.fake.trash_delete("/t")
        top = self.get("/api/trash")["items"]
        d = next(i for i in top if i["name"] == "t")
        self.assertEqual((d["type"], d["top"], d["origin"]), ("dir", True, "/t"))
        q = "/api/trash?path=" + urllib.parse.quote(d["id"]) + "&origin=" + urllib.parse.quote(d["origin"])
        kids = {i["name"]: i for i in self.get(q)["items"]}
        self.assertEqual(set(kids), {"one.bin", "sub"})
        self.assertEqual(kids["one.bin"]["origin"], "/t/one.bin")
        self.assertFalse(kids["one.bin"]["top"])
        self.assertIsNone(kids["one.bin"]["arch"])                       # у нас такого файла нет
        self.assertEqual(self.raw("/api/trash/open?path=" + urllib.parse.quote(kids["one.bin"]["id"])), b"ONE-DATA")
        sub = self.get("/api/trash?path=" + urllib.parse.quote(kids["sub"]["id"]) + "&origin=/t/sub")["items"]
        self.assertEqual([i["name"] for i in sub], ["two.bin"])
        # копия появилась в архиве: статус меняется, файл открывается из архива
        ap = os.path.join(self.eng.archive_root, "2026-12-18", "t", "one.bin")
        os.makedirs(os.path.dirname(ap), exist_ok=True)
        open(ap, "wb").write(b"ONE-DATA")
        self.db.arch_put(ap, "/t/one.bin", hashlib.md5(b"ONE-DATA").hexdigest(), 8, os.stat(ap).st_mtime)
        kids = {i["name"]: i for i in self.get(q)["items"]}
        self.assertEqual(kids["one.bin"]["arch"], "2026-12-18/t/one.bin")
        self.assertEqual(self.raw("/api/archive/file?rel=" + urllib.parse.quote(kids["one.bin"]["arch"])), b"ONE-DATA")

    def test_archive_file_rejects_escape(self):
        for rel in ("../x", "2026-12-18"):
            with self.assertRaises(urllib.error.HTTPError):
                self.raw("/api/archive/file?rel=" + urllib.parse.quote(rel))


class TestTrashPaging(TestWeb):
    def test_trash_is_listed_by_pages_of_100(self):
        for i in range(120):
            self.fake.put("/many/f%03d.txt" % i, b"x")
            self.fake.trash_delete("/many/f%03d.txt" % i)
        r = self.get("/api/trash")
        self.assertEqual((len(r["items"]), r["total"], r["next"]), (100, 120, 100))
        r2 = self.get("/api/trash?offset=100")
        self.assertEqual((len(r2["items"]), r2["total"], r2["next"]), (20, 120, None))
        self.assertEqual(len({i["id"] for i in r["items"]} | {i["id"] for i in r2["items"]}), 120)


class TestLimiterPriority(unittest.TestCase):
    def test_web_thread_does_not_wait_behind_background_queue(self):
        from ydsync.api import RateLimiter
        lim = RateLimiter(10.0, 1.0, 10.0)
        lim._next = time.monotonic() + 30            # фоновая очередь расписана на 30 с вперёд
        t0 = time.monotonic()
        lim.tl.prio = True
        lim.acquire()
        self.assertLess(time.monotonic() - t0, 1.0)
        done = []
        lim.tl.prio = False
        self.assertGreater(lim._next, time.monotonic() + 29)   # а общая очередь не потеряла своё место


class TestFolderState(TestWeb):
    def test_folder_state_counts_unscanned_and_pending_upload(self):
        # чтение папки в вебе запускает фоновое обновление из облака; в тестовом облаке «/a/ghost» нет, и оно
        # иногда стирало вставленную строку раньше проверки: фоновое обновление здесь не нужно
        self.eng.refresh_dir = lambda p, *a, **k: None
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        a = self.names("/")["a"]
        self.assertEqual(a["unscanned"], 0)
        self.assertEqual(a["pend_up"], 0)
        # новый файл на NAS, выгрузка заблокирована лимитом: папка должна показывать «ждёт выгрузки»
        self.cfg.update(upload_enabled=True, max_upload=0, upload_grace_minutes=0)
        with open(os.path.join(self.cfg["mirror_root"], "a", "sub", "new.bin"), "wb") as f:
            f.write(b"n")
        self.eng.up.run()
        self.app.cache.clear()
        self.assertEqual(self.names("/")["a"]["pend_up"], 1)
        self.assertEqual(self.names("/a")["sub"]["pend_up"], 1)
        # непрочитанная выбранная подпапка: ждёт скачивания
        self.db.put_nodes([("/a/ghost", "/a", "dir", None, None, None)])
        self.db.flush()                           # подсчёт читает без сброса буфера записи: в тесте сбрасываем сами
        self.app.cache.clear()
        self.app._dcache.clear()                  # счётчики поддерева кэшируются пропорционально стоимости расчёта: на загруженной машине кэш мог пережить правку
        self.assertEqual(self.names("/")["a"]["unscanned"], 1)

    def test_partial_folder_is_complete(self):
        """Выбран один файл из папки и он скачан: папка «частично», но ждать нечего (wanted_left = 0)."""
        self.post("/api/select", {"path": "/a/f1.txt", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.app.cache.clear()
        a = self.names("/")["a"]
        self.assertTrue(a["partial"])
        self.assertEqual((a["wanted_files"], a["wanted_left"]), (1, 0))

    def test_fs_browse_and_mkdir(self):
        import tempfile
        base = tempfile.mkdtemp()
        os.makedirs(os.path.join(base, "Alpha"))
        os.makedirs(os.path.join(base, ".hidden"))
        j = self.get("/api/fs?path=" + base)
        self.assertEqual(j["path"], base)
        self.assertEqual(j["dirs"], ["Alpha"])
        self.assertTrue(j["writable"])
        # несуществующий путь: ближайший существующий родитель
        self.assertEqual(self.get("/api/fs?path=" + base + "/no/such")["path"], base)
        j = self.post("/api/fs/mkdir", {"parent": base, "name": "YandexDisk"})
        self.assertEqual(j["path"], os.path.join(base, "YandexDisk"))
        self.assertIn("YandexDisk", self.get("/api/fs?path=" + base)["dirs"])
        with self.assertRaises(Exception):
            self.post("/api/fs/mkdir", {"parent": base, "name": "a/b"})

    def test_user_defaults_in_home_config(self):
        from ydsync import config as cfgmod
        import tempfile
        home = tempfile.mkdtemp()
        names = ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA")
        old = {k: os.environ.pop(k, None) for k in names}
        os.environ["HOME"] = os.environ["USERPROFILE"] = home              # Windows берёт домашний каталог из USERPROFILE
        try:
            ud = cfgmod.user_dirs()
            p = os.path.join(ud["config_dir"], "config.toml")
            c = cfgmod.load(p)
            self.assertEqual(c["mirror_root"], os.path.join(home, "YandexDisk"))
            self.assertEqual(c["state_dir"], ud["state_dir"])
            self.assertTrue(ud["state_dir"].startswith(home))
            cfgmod.update_file(p, {"mirror_root": "/x/YandexDisk"})      # каталог конфига создаётся сам
            self.assertEqual(cfgmod.load(p)["mirror_root"], "/x/YandexDisk")
            os.environ.pop("YDSYNC_CONFIG", None)
            if sys.platform.startswith("linux"):
                self.assertEqual(cfgmod.default_config_path().endswith(".config/ydsync/config.toml"),
                                 not os.path.exists("/.dockerenv") and not os.path.exists("/config/config.toml"))
            else:
                self.assertEqual(cfgmod.default_config_path(), p)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_public_links_marked_and_removed(self):
        self.post("/api/select", {"path": "/a", "selected": True})
        self.fake.public["/a/f1.txt"] = "https://yadi.sk/d/ext1"          # ссылка создана снаружи (сайт, другое устройство)
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.app.cache.clear()
        self.assertTrue(self.names("/a")["f1.txt"]["public"])
        self.assertFalse(self.names("/a")["sub"]["public"])
        # ссылка из программы помечает папку сразу
        self.post("/api/link", {"path": "/a/sub"})
        self.app.cache.clear()
        self.assertTrue(self.names("/a")["sub"]["public"])
        r = self.post("/api/unlink", {"paths": ["/a/f1.txt", "/a/sub"]})
        self.assertEqual(sorted(r["done"]), ["/a/f1.txt", "/a/sub"])
        self.assertEqual(self.fake.public, {})
        self.app.cache.clear()
        self.assertFalse(self.names("/a")["f1.txt"]["public"])
        # после повторного обхода метка не возвращается
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.app.cache.clear()
        self.assertFalse(self.names("/a")["f1.txt"]["public"])
        # а если ссылку убрали снаружи, метка исчезает после обхода
        self.fake.public["/a/f1.txt"] = "https://yadi.sk/d/ext2"
        self.eng.interrupt.clear(); self.eng.cycle(full=True); self.app.cache.clear()
        self.assertTrue(self.names("/a")["f1.txt"]["public"])
        self.fake.public.clear()
        self.eng.interrupt.clear(); self.eng.cycle(full=True); self.app.cache.clear()
        self.assertFalse(self.names("/a")["f1.txt"]["public"])

    def test_upload_endpoint(self):
        import urllib.request
        data = b"payload" * 1000
        req = urllib.request.Request(self.url + "/api/upload?path=/a&name=" + urllib.parse.quote("файл.bin"),
                                     data=data, method="POST", headers={"X-YD": "1"})
        with urllib.request.urlopen(req, timeout=30) as r:
            j = json.loads(r.read())
        self.assertEqual(j["name"], "файл.bin")
        from ydsync import fileops
        fileops.wait_uploads(self.eng)
        self.assertEqual(self.fake.files["/a/файл.bin"], data)
        self.assertEqual(open(os.path.join(self.cfg["mirror_root"], "a", "файл.bin"), "rb").read(), data)


if __name__ == "__main__":
    unittest.main()



class TestFailedList(TestWeb):
    def test_failed_list_and_retry_all(self):
        lim = int(self.cfg["fail_attempts"])
        self.db.fail_put("/a/x.txt", lim, 1.0, 2e12, "HTTP Error 503")
        self.db.fail_put("/a/y.txt", 1, 1.0, 2e12, "ещё пробуем")        # попытки не исчерпаны: не в списке
        d = self.get("/api/failed")
        self.assertEqual(d["total"], 1)
        self.assertEqual([i["path"] for i in d["items"]], ["/a/x.txt"])
        self.assertEqual(d["items"][0]["err"], "HTTP Error 503")
        self.post("/api/retry", {"paths": ["/"]})
        self.assertEqual(self.get("/api/failed")["total"], 0)


class TestRereadApi(TestWeb):
    def test_reread_endpoint_queues_task(self):
        r = self.post("/api/reread", {"path": "/a"})
        self.assertEqual(r["queued"], "/a")
        self.assertEqual(self.eng.prio_status()[0]["mode"], "reread")


class TestThreadsDump(TestWeb):
    def test_threads_endpoint_lists_stacks(self):
        d = self.get("/api/threads")
        self.assertTrue(d["threads"])
        self.assertTrue(all(t["stack"] for t in d["threads"]))

    def test_queue_lists_files_with_retry_info(self):
        self.db.dlq_add([("/a/q1.bin", "m1", 100, "2026-12-01T00:00:00+00:00"), ("/a/q2.bin", "m2", 250, "2026-12-01T00:00:00+00:00")])
        self.db.x("INSERT OR REPLACE INTO fails(path,n,last,nxt,err) VALUES(?,?,?,?,?)", ("/a/q2.bin", 3, time.time(), time.time() + 7200, "HTTP 503"))
        j = self.get("/api/dlq")
        self.assertEqual((j["files"], j["bytes"], j["truncated"]), (2, 350, False))
        self.assertEqual([x["path"] for x in j["items"]], ["/a/q1.bin", "/a/q2.bin"])
        self.assertEqual(j["items"][0]["tries"], 0)
        self.assertEqual((j["items"][1]["tries"], j["items"][1]["err"]), (3, "HTTP 503"))
        self.assertGreater(j["items"][1]["wait"], 7000)


class TestBlockedDeleteList(TestWeb):
    def _setup(self, n=6, limit=3):
        for i in range(n):
            self.fake.put("/c/f%d.txt" % i, b"x%d" % i)
        self.cfg["max_delete"] = limit
        self.rules("+ /c\n")
        self.assertTrue(self.eng.cycle(full=True))
        self.post("/api/select", {"path": "/c", "selected": False})
        self.eng.cycle(full=False)
        self.assertEqual(self.get("/api/status")["blocked_delete"], n)

    def test_list_keep_some_delete_some_rest_stays_held(self):
        self._setup()
        j = self.get("/api/blocked_delete")
        self.assertEqual((j["total"], len(j["items"])), (6, 6))
        self.assertEqual(j["items"][0]["path"], "/c/f0.txt")
        r = self.post("/api/blocked_act", {"paths": ["/c/f0.txt", "/c/f1.txt"], "action": "keep"})
        self.assertEqual((r["done"], r["left"]), (2, 4))
        self.assertTrue(os.path.exists(self.m("/c/f0.txt")))
        self.assertIsNone(self.db.local_get("/c/f0.txt"))
        r = self.post("/api/blocked_act", {"paths": ["/c/f2.txt"], "action": "delete"})
        self.assertEqual((r["done"], r["left"]), (1, 3))
        self.assertFalse(os.path.exists(self.m("/c/f2.txt")))
        self.eng.cycle(full=False)                      # осталось 3 (не больше лимита), но решение человека ещё не принято
        self.assertEqual(self.get("/api/status")["blocked_delete"], 3)
        for i in (3, 4, 5):
            self.assertTrue(os.path.exists(self.m("/c/f%d.txt" % i)))
        self.eng.allow_big_delete()
        self.eng.cycle(full=False)
        for i in (3, 4, 5):
            self.assertFalse(os.path.exists(self.m("/c/f%d.txt" % i)))
        self.assertEqual(self.get("/api/status")["blocked_delete"], 0)
        self.assertTrue(os.path.exists(self.m("/c/f1.txt")))

    def test_unknown_paths_and_actions_are_ignored(self):
        self._setup()
        r = self.post("/api/blocked_act", {"paths": ["/c/zzz.txt"], "action": "delete"})
        self.assertEqual((r["done"], r["left"]), (0, 6))
        with self.assertRaises(urllib.error.HTTPError):
            self.post("/api/blocked_act", {"paths": ["/c/f0.txt"], "action": "boom"})


class TestConfirmingStatus(TestWeb):
    def test_status_has_confirming_flag(self):
        self.assertFalse(self.get("/api/status")["upload"]["confirming"])
        self.eng.up.blocked_sets["full"] = {"/x/a.txt"}
        self.eng.up.pending_paths = {"/x/a.txt"}
        self.post("/api/up_confirm", {"what": "upload"})
        self.assertTrue(self.get("/api/status")["upload"]["confirming"])


class TestNameCollisionWeb(TestWeb):
    def test_list_and_act_via_api(self):
        self.fake.put("/n/long.txt", b"abc")
        self.rules("+ /n\n")
        self.assertTrue(self.eng.cycle(full=True))
        os.makedirs(os.path.dirname(self.m("/n/copy.txt")), exist_ok=True)
        open(self.m("/n/copy.txt"), "wb").write(b"abc")
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.assertEqual(self.get("/api/status")["upload"]["namecol"], 1)
        j = self.get("/api/namecol")
        self.assertEqual((j["total"], j["items"][0]["path"], j["items"][0]["cpath"]), (1, "/n/copy.txt", "/n/long.txt"))
        r = self.post("/api/namecol_act", {"items": [{"path": "/n/copy.txt", "keep": "cloud"}]})
        self.assertEqual((r["done"], r["left"]), (1, 0))
        self.assertFalse(os.path.exists(self.m("/n/copy.txt")))
        self.assertTrue(os.path.exists(self.m("/n/long.txt")))


class TestTlsUpload(TestWeb):
    def raw(self, kind, data):
        req = urllib.request.Request(self.url + "/api/tls_upload?kind=" + kind, data, method="POST", headers={"X-YD": "1"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_upload_cert_and_key_are_stored_and_checked(self):
        import subprocess
        d = tempfile.mkdtemp()
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=t",
                        "-keyout", d + "/k.pem", "-out", d + "/c.pem"], check=True, capture_output=True)
        st, j = self.raw("cert", open(d + "/c.pem", "rb").read())
        self.assertEqual(st, 200)
        self.assertTrue(j["path"].endswith(os.path.join("tls", "web.crt")))
        self.assertEqual(j["check"], "")
        st, j = self.raw("key", open(d + "/k.pem", "rb").read())
        self.assertEqual((st, j["check"]), (200, ""))
        self.assertTrue(os.path.exists(j["path"]))
        if os.name != "nt":
            self.assertEqual(os.stat(j["path"]).st_mode & 0o777, 0o600)
        web._tls_context(dict(web_tls_cert=os.path.join(os.path.dirname(j["path"]), "web.crt"), web_tls_key=j["path"]))
        fields = {f["key"]: f for f in self.get("/api/settings")["fields"]}
        self.assertEqual((fields["web_tls_cert"]["tls"], fields["web_tls_key"]["tls"]), ("cert", "key"))

    def test_rejects_non_pem_and_wrong_kind(self):
        self.assertEqual(self.raw("cert", b"hello")[0], 400)
        self.assertEqual(self.raw("key", b"-----BEGIN CERTIFICATE-----\nx")[0], 400)
        self.assertEqual(self.raw("bogus", b"x")[0], 400)


class TestHeldRemoteList(TestWeb):
    def test_list_and_partial_delete_via_api(self):
        for i in range(4):
            self.fake.put("/h/f%d.txt" % i, b"x%d" % i)
        self.cfg.update(on_remote_delete="delete", max_delete=2)
        self.rules("+ /h\n")
        self.assertTrue(self.eng.cycle(full=True))
        self.fake.delete("/h")
        self.eng.cycle(full=True)
        j = self.get("/api/held_remote_list")
        self.assertEqual((j["total"], j["items"][0]["path"], j["items"][0]["size"]), (4, "/h/f0.txt", 2))
        self.assertEqual(self.post("/api/held_remote", {"delete": True, "paths": ["/h/f0.txt"]})["n"], 1)
        self.assertFalse(os.path.exists(self.m("/h/f0.txt")))
        self.assertEqual(self.get("/api/status")["held_remote"], 3)
        self.post("/api/held_remote", {"delete": False, "paths": ["/h/f1.txt"]})
        self.assertEqual(self.get("/api/status")["held_remote"], 2)
        self.assertTrue(os.path.exists(self.m("/h/f1.txt")))


class TestDownloadQueueFront(TestWeb):
    def _fill(self):
        self.db.dlq_add([("/a/f%d.bin" % i, "m%d" % i, 10 + i, "2026-12-01T00:00:00+00:00") for i in range(5)])

    def test_front_moves_files_to_head_in_given_order(self):
        self._fill()
        r = self.post("/api/dlq/front", {"paths": ["/a/f3.bin", "/a/f4.bin", "/a/nothing.bin"]})
        self.assertEqual(r["moved"], 2)
        self.assertEqual([x["path"] for x in self.get("/api/dlq")["items"]],
                         ["/a/f3.bin", "/a/f4.bin", "/a/f0.bin", "/a/f1.bin", "/a/f2.bin"])

    def test_workers_take_moved_files_first_even_after_cursor_passed(self):
        self._fill()
        self.eng.dlq_lock = threading.Lock()
        self.eng.dl_pos = -(1 << 62)
        first = self.eng._dlq_pop()
        self.assertEqual(first["path"], "/a/f0.bin")
        self.eng.inflight.discard("/a/f0.bin")
        self.eng.dl_feed = False
        self.assertEqual(self.eng.dl_front(["/a/f4.bin", "/a/f2.bin"]), 2)
        self.assertEqual([self.eng._dlq_pop()["path"] for _ in range(2)], ["/a/f4.bin", "/a/f2.bin"])

    def test_front_twice_keeps_working(self):
        self._fill()
        self.eng.dl_feed = False
        self.eng.dl_front(["/a/f4.bin"])
        self.eng.dl_front(["/a/f3.bin"])
        self.assertEqual([x["path"] for x in self.get("/api/dlq")["items"]][:2], ["/a/f3.bin", "/a/f4.bin"])


class TestDiskInfo(TestWeb):
    def test_status_has_free_space_for_mirror_and_archive(self):
        d = self.get("/api/status")["disk"]
        self.assertTrue(d["items"])
        roles = [r for it in d["items"] for r in it["roles"]]
        self.assertIn("mirror", roles)
        self.assertIn("archive", roles)
        for it in d["items"]:
            self.assertGreater(it["total"], 0)
            self.assertLessEqual(it["free"], it["total"])


    def test_folder_size_comes_from_index_and_is_marked_incomplete(self):
        self.fake.put("/a/sub/deep.bin", b"x" * 1000)
        self.post("/api/select", {"path": "/a", "selected": True})
        self.eng.interrupt.clear()
        self.assertTrue(self.eng.cycle(full=True))
        a = self.names("/")["a"]
        self.assertTrue(a["scanned"], a)
        self.assertGreater(a["bytes"], 0)
        self.assertIn("incomplete", a)
        self.assertFalse(a["incomplete"])                       # все папки внутри прочитаны
        self.db.x("UPDATE dirs SET scanned=0 WHERE path=?", ("/a/sub",))
        self.app._dcache.clear()
        a = self.names("/")["a"]
        self.assertTrue(a["incomplete"])                        # /a/sub не прочитана: размер неполный

    def test_status_has_cloud_space(self):
        self.get("/api/status")                              # первый запрос запускает фоновое чтение
        end = time.time() + 10
        c = None
        while time.time() < end and not c:
            c = self.get("/api/status").get("cloud")
            time.sleep(0.1)
        self.assertEqual(c, {"total": 1100000000000, "used": 990000000000, "trash": 5000000000})

    def test_page_shows_cloud_space_line(self):
        html = urllib.request.urlopen(self.url + "/").read().decode() if hasattr(self, "url") else ""
        self.assertIn('id="cloudinfo"', html)


class TestUpdateApi(TestWeb):
    def test_status_and_endpoint_have_update_state(self):
        st = self.get("/api/status")["update"]
        self.assertIn("available", st)
        self.assertEqual(st["current"], __import__("ydsync").__version__)
        self.assertEqual(self.get("/api/update")["current"], st["current"])

    def test_install_refused_without_new_version(self):
        r = None
        try:
            r = self.post("/api/update/install", {})
        except Exception as e:                    # 400: новой версии нет
            self.assertIn("400", str(e))
        if r is not None:
            self.assertFalse(r.get("ok"))


class TestClearAll(TestWeb):
    def _wait(self, path):
        import time
        for _ in range(100):
            st = self.get(path)
            if st["state"] != "идёт":
                return st
            time.sleep(0.1)
        self.fail("не завершилось")

    def test_archive_clear_needs_confirm_and_removes_all(self):
        ap = os.path.join(self.eng.archive_root, "2026-12-18", "t", "one.bin")
        os.makedirs(os.path.dirname(ap))
        with open(ap, "wb") as f:
            f.write(b"x")
        with self.assertRaises(Exception):
            self.post("/api/archive/clear", {})
        self.assertTrue(os.path.exists(ap))
        self.assertTrue(self.post("/api/archive/clear", {"confirm": "ОЧИСТИТЬ"})["ok"])
        st = self._wait("/api/archive/clear")
        self.assertEqual(st["state"], "готово", st)
        self.assertFalse(os.path.exists(ap))
        self.assertTrue(os.path.isdir(self.eng.archive_root))

    def test_trash_clear_calls_api(self):
        called = []
        self.eng.api.trash_clear = lambda: called.append(1)
        with self.assertRaises(Exception):
            self.post("/api/trash/clear", {"confirm": "нет"})
        self.assertFalse(called)
        self.post("/api/trash/clear", {"confirm": "ОЧИСТИТЬ"})
        self.assertEqual(self._wait("/api/trash/clear")["state"], "готово")
        self.assertEqual(called, [1])


class TestTreeSelfPath(TestWeb):
    def test_item_with_empty_name_is_dropped(self):
        orig = self.app.listing
        self.app.listing = lambda p: ([{"name": "", "type": "dir"}, {"name": ".", "type": "dir"},
                                       {"name": "ok", "type": "dir"}], "cloud")
        try:
            names = [e["name"] for e in self.get("/api/tree?path=/a")["items"]]
        finally:
            self.app.listing = orig
        self.assertEqual(names, ["ok"])


class TestFsWindows(TestWeb):
    def test_drives_listing_and_rejects_backslash_name(self):
        real = os.path.isdir
        os.path.isdir = lambda p: p in ("C:\\", "D:\\") or real(p)
        try:
            d = self.app.fs_drives()
        finally:
            os.path.isdir = real
        self.assertEqual(d["dirs"], ["C:\\", "D:\\"])
        self.assertTrue(d["abs"] and not d["writable"] and d["parent"] is None)
        with self.assertRaises(ValueError):
            self.app.fs_mkdir("/tmp", "a\\b")

    def test_fs_list_linux_unchanged(self):
        r = self.app.fs_list("/")
        self.assertIsNone(r["parent"])
        self.assertFalse(r["windows"])


class TestWebTls(Base):
    """HTTPS веб-интерфейса: web_tls_cert/web_tls_key."""

    def _cert(self):
        import shutil, subprocess
        if not shutil.which("openssl"):
            self.skipTest("нет openssl")
        crt, key = os.path.join(self.tmp, "t.crt"), os.path.join(self.tmp, "t.key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days", "2",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                       check=True, capture_output=True)
        return crt, key

    def _start(self, **kw):
        self.cfg.update(dict(dict(web_host="127.0.0.1", web_port=0, poll_seconds=1), **kw))
        srv, app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.addCleanup(srv.shutdown)
        return srv

    def test_https_serves_and_verifies_against_ca(self):
        import ssl
        crt, key = self._cert()
        srv = self._start(web_tls_cert=crt, web_tls_key=key)
        ctx = ssl.create_default_context(cafile=crt)
        with urllib.request.urlopen("https://127.0.0.1:%d/api/status" % srv.server_address[1], context=ctx) as r:
            self.assertEqual(r.status, 200)

    def test_plain_http_is_redirected_to_https(self):
        import http.client
        crt, key = self._cert()
        srv = self._start(web_tls_cert=crt, web_tls_key=key)
        port = srv.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", "/api/status?a=1", headers={"Host": "nas.local:%d" % port})
        r = c.getresponse()
        self.assertEqual(r.status, 301)
        self.assertEqual(r.getheader("Location"), "https://nas.local:%d/api/status?a=1" % port)
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("POST", "/api/halt", body=b"{}", headers={"Host": "bad host\"<x>"})      # чужой Host не подставляем
        r = c.getresponse()
        self.assertEqual(r.status, 308)
        self.assertTrue(r.getheader("Location").startswith("https://localhost:") or r.getheader("Location").startswith("https://127.0.0.1:"))

    def test_broken_tls_files_fall_back_to_loopback_http(self):
        srv = self._start(web_host="0.0.0.0", web_tls_cert="/нет/такого.crt", web_tls_key="/нет/такого.key")
        self.assertEqual(srv.server_address[0], "127.0.0.1")     # в сеть открытым текстом не выходим
        with urllib.request.urlopen("http://127.0.0.1:%d/api/status" % srv.server_address[1], timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_one_of_cert_key_is_error(self):
        srv = self._start(web_host="0.0.0.0", web_tls_cert="x.crt", web_tls_key="")
        self.assertEqual(srv.server_address[0], "127.0.0.1")


class TestLocalOnlyFolder(TestWeb):
    def test_open_local_only_folder_lists_local_files(self):
        """Папка создана в зеркале и ещё не выгружена: в облаке её нет, но окно папки открывается и показывает файлы."""
        import os
        d = os.path.join(self.eng.root, "новая")
        os.makedirs(os.path.join(d, "вложенная"))
        with open(os.path.join(d, "a.txt"), "wb") as f:
            f.write(b"x")
        j = self.get("/api/tree?path=" + urllib.parse.quote("/новая"))
        names = {e["name"]: e for e in j["items"]}
        self.assertEqual(set(names), {"a.txt", "вложенная"})
        self.assertTrue(names["a.txt"]["local_only"])
        j2 = self.get("/api/tree?path=" + urllib.parse.quote("/новая/вложенная"))      # вложенная тоже открывается
        self.assertEqual(j2["items"], [])

    def test_missing_everywhere_is_still_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/api/tree?path=" + urllib.parse.quote("/нигде"))
        self.assertEqual(cm.exception.code, 404)


class TestFolderRemovedInCloud(TestWeb):
    def test_opening_vanished_folder_resyncs_parent(self):
        """Папку удалили в облаке в другом месте: открытие её даёт 404, а сверка родителя убирает папку из дерева."""
        self.post("/api/select", {"path": "/b", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        root = [e["name"] for e in self.get("/api/tree?path=/")["items"]]
        self.assertIn("b", root)
        for _ in range(100):                                # фоновая сверка после первого чтения корня
            if not self.eng._rf_busy:
                break
            time.sleep(0.05)
        self.fake.delete("/b")
        self.eng.scanned.discard("/b")                      # как у папки, которую демон ещё не обходил
        self.app.cache.clear()
        shutil.rmtree(os.path.join(self.eng.root, "b"), ignore_errors=True)       # и на устройстве папки уже нет
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/api/tree?path=/b")
        self.assertEqual(cm.exception.code, 404)
        for _ in range(100):                                # сверка идёт в фоне
            if "b" not in [e["name"] for e in self.get("/api/tree?path=/")["items"]]:
                break
            time.sleep(0.1)
        self.assertNotIn("b", [e["name"] for e in self.get("/api/tree?path=/")["items"]])


class TestPendingUp(TestWeb):
    def test_pending_up_lists_files_with_folder_counts(self):
        self.eng.up.pending_paths = {"/a/new/1.txt", "/a/new/2.txt", "/a/x.txt"}
        j = self.get("/api/pending_up")
        self.assertEqual(j["total"], 3)
        self.assertEqual(j["items"], ["/a/new/1.txt", "/a/new/2.txt", "/a/x.txt"])
        self.assertEqual(dict(map(tuple, j["folders"])), {"/a/new": 2, "/a": 1})


class TestParentsMarkedOnLocalOnly(TestWeb):
    def test_listing_local_only_marks_ancestors_pending(self):
        import os
        self.cfg["upload_enabled"] = True
        os.makedirs(os.path.join(self.eng.root, "a", "sub", "новая"))
        self.get("/api/tree?path=" + urllib.parse.quote("/a/sub"))
        top = {e["name"]: e for e in self.get("/api/tree?path=/")["items"]}
        self.assertGreaterEqual(top["a"]["pend_up"], 1)


class TestAllWantedWhenCompact(TestWeb):
    def _entry(self):
        import time
        for _ in range(20):
            e = {x["name"]: x for x in self.get("/api/tree?path=/a")["items"]}["sub"]
            if "wanted_files" in e:
                return e
            time.sleep(0.3)
        return e

    def test_all_files_selected_individually_counts_as_full_when_compact(self):
        self.cfg["selection_compact"] = True
        self.post("/api/select", {"path": "/a/sub/f2.txt", "selected": True})
        self.post("/api/select", {"path": "/a/sub/deep/f3.txt", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        for d in ("/a/sub", "/a/sub/deep"):                    # папки прочитаны целиком, как после полного обхода
            self.eng.scan_dir(d, False, force=True)
        e = self._entry()
        self.assertTrue(e["partial"])
        self.assertTrue(e.get("all_wanted"), e)

    def test_not_marked_without_compact(self):
        self.cfg["selection_compact"] = False
        self.post("/api/select", {"path": "/a/sub/f2.txt", "selected": True})
        self.post("/api/select", {"path": "/a/sub/deep/f3.txt", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        for d in ("/a/sub", "/a/sub/deep"):
            self.eng.scan_dir(d, False, force=True)
        self.assertFalse(self._entry().get("all_wanted"))


class TestPendingAct(TestWeb):
    def _mk(self):
        base = os.path.join(self.eng.root, "новая")
        os.makedirs(base)
        paths = []
        for n in ("a.tmp", "b.txt", "c.txt"):
            with open(os.path.join(base, n), "wb") as f:
                f.write(b"x" + n.encode())
            paths.append("/новая/" + n)
        self.eng.up.pending_paths = set(paths)
        self.eng.up.blocked_upload = 3
        return base, paths

    def test_skip_marks_noup_and_leaves_file(self):
        base, paths = self._mk()
        r = self.post("/api/pending_act", {"paths": [paths[0]], "action": "skip"})
        self.assertEqual(r["done"], 1)
        self.assertTrue(os.path.exists(os.path.join(base, "a.tmp")))
        self.assertIn(paths[0], self.eng.db.noup_all())
        self.assertNotIn(paths[0], self.eng.up.pending_paths)
        self.assertEqual(self.eng.up.blocked_upload, 2)

    def test_delete_moves_to_archive(self):
        base, paths = self._mk()
        r = self.post("/api/pending_act", {"paths": [paths[0], "/не/в/списке.txt"], "action": "delete"})
        self.assertEqual(r["done"], 1)
        self.assertFalse(os.path.exists(os.path.join(base, "a.tmp")))
        found = [f for _d, _s, fs in os.walk(self.eng.archive_root) for f in fs if f == "a.tmp"]
        self.assertEqual(len(found), 1)
        self.assertEqual(self.eng.up.pending_paths, {paths[1], paths[2]})

    def test_unknown_action_rejected(self):
        base, paths = self._mk()
        with self.assertRaises(urllib.error.HTTPError):
            self.post("/api/pending_act", {"paths": paths, "action": "boom"})

    def test_noup_list_and_back(self):
        base, paths = self._mk()
        self.post("/api/pending_act", {"paths": paths[:2], "action": "skip"})
        j = self.get("/api/noup")
        self.assertEqual(j["total"], 2)
        self.assertEqual([i["path"] for i in j["items"]], sorted(paths[:2]))
        self.assertEqual(self.get("/api/status")["noup"], 2)
        self.eng.up.last_scan = time.time()
        r = self.post("/api/noup_back", {"paths": [paths[0]]})
        self.assertEqual(r, {"done": 1, "left": 1})
        self.assertNotIn(paths[0], self.eng.db.noup_all())
        self.assertIn(paths[1], self.eng.db.noup_all())
        self.assertEqual(self.eng.up.last_scan, 0.0)          # ближайший проход заново обойдёт устройство
        r = self.post("/api/noup_back", {"all": True})
        self.assertEqual(r["left"], 0)

    def test_traversal_paths_ignored(self):
        base, paths = self._mk()
        outside = os.path.join(os.path.dirname(self.eng.root), "outside.txt")
        with open(outside, "w") as f:
            f.write("x")
        for act in ("delete", "skip"):
            r = self.post("/api/pending_act", {"paths": ["/../outside.txt", "/новая/../../outside.txt"], "action": act})
            self.assertEqual(r["done"], 0)
        self.assertTrue(os.path.exists(outside))



class TestUpdateFileMode(unittest.TestCase):
    def test_keeps_permissions(self):
        if os.name == "nt":
            self.skipTest("права POSIX")
        d = tempfile.mkdtemp()
        p = os.path.join(d, "config.toml")
        open(p, "w").write('web_password = "x"\n')
        os.chmod(p, 0o600)
        cfgmod.update_file(p, {"web_port": 1})
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        p2 = os.path.join(d, "new.toml")
        cfgmod.update_file(p2, {"web_port": 1})
        self.assertEqual(os.stat(p2).st_mode & 0o777, 0o600)
        shutil.rmtree(d)


class TestUpDeleteList(TestWeb):
    def test_lists_held_paths_with_sizes(self):
        self.app.eng.up.held |= {"/a/y.txt", "/a/x.txt"}
        j = self.get("/api/up_delete_list")
        self.assertEqual(j["total"], 2)
        self.assertEqual([i["path"] for i in j["items"]], ["/a/x.txt", "/a/y.txt"])


class TestUpDeleteAct(TestWeb):
    def test_act_restore_and_unknown(self):
        up = self.app.eng.up
        up.held |= {"/a/x.txt", "/a/y.txt"}
        self.assertEqual(self.post("/api/up_delete_act", {"paths": ["/a/x.txt"], "action": "restore"})["done"], 1)
        self.assertEqual(sorted(up.held), ["/a/y.txt"])
        with self.assertRaises(urllib.error.HTTPError):
            self.post("/api/up_delete_act", {"paths": ["/a/y.txt"], "action": "bogus"})


class TestArchiveKeyboard(unittest.TestCase):
    def test_archive_tab_has_keyboard_navigation(self):
        import os
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        s = open(os.path.join(here, "ydsync", "webui.html"), encoding="utf-8").read()
        for part in ("function arSetCur(", "async function arTreeKey(", 'if (tab !== "arch"', 'row.dataset.rel = it.rel'):
            self.assertIn(part, s, part)


class TestListKeyboard(unittest.TestCase):
    def test_all_checkbox_dialogs_have_keyboard_navigation(self):
        """В окнах со списками флажков (ждут выгрузки, не выгружаются, ждут решения об удалении) можно ходить стрелками и ставить флажок пробелом."""
        import os
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        s = open(os.path.join(here, "ydsync", "webui.html"), encoding="utf-8").read()
        self.assertIn("function kbList(", s)
        for fn in ("showNoUp", "showBlockedDelete", "showUpDelete", "showPendingUp"):
            i = s.index("async function %s(" % fn)
            j = s.index("document.body.append(box);", i)
            self.assertIn("kbList(box, body);", s[j:j + 80], fn)
