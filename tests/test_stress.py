"""Стресс-тесты на одновременную работу: база из многих потоков и обход при одновременных запросах веб-интерфейса,
правке выбора и изменениях в облаке. Ловят взаимные блокировки, потерянные записи и исключения в фоновых потоках."""
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_sync import Base          # noqa: E402
from ydsync import web              # noqa: E402
from ydsync.db import DB            # noqa: E402


class Chaos:
    """Запускает рабочие потоки, собирает их исключения и ждёт завершения с тайм-аутом (зависание = провал теста)."""

    def __init__(self):
        self.errors = []
        self.threads = []

    def go(self, fn, *a):
        def run():
            try:
                fn(*a)
            except Exception as e:                       # noqa: BLE001
                self.errors.append("%s: %r" % (fn.__name__, e))
        th = threading.Thread(target=run, daemon=True)
        th.start()
        self.threads.append(th)

    def join(self, timeout=60):
        end = time.time() + timeout
        for th in self.threads:
            th.join(max(0.1, end - time.time()))
        return [th for th in self.threads if th.is_alive()]


class TestDbConcurrency(unittest.TestCase):
    def test_many_writers_and_readers(self):
        tmp = tempfile.mkdtemp()
        db = DB(os.path.join(tmp, "t.db"))
        W, N = 6, 400
        ch = Chaos()

        def writer(w):
            for i in range(N):
                p = "/w%d/f%04d" % (w, i)
                db.put_nodes([(p, "/w%d" % w, "file", "m%d" % i, i, "t")])
                db.mark_scanned("/w%d" % w, 0.0)
                db.local_put(p, "m%d" % i, i, 1.0)
                if i % 50 == 0:
                    db.meta_set("k%d" % w, str(i))
                    db.event_add("тест", p)

        def reader():
            for _ in range(300):
                for w in range(W):
                    db.children("/w%d" % w)
                db.search("f00")
                db.scanned_set()
                db.meta_get("k0")

        def flusher():
            for _ in range(200):
                db.flush()
                time.sleep(0.002)

        for w in range(W):
            ch.go(writer, w)
        for _ in range(3):
            ch.go(reader)
        ch.go(flusher)
        stuck = ch.join(90)
        self.assertEqual(stuck, [], "потоки зависли")
        self.assertEqual(ch.errors, [])
        db.flush()
        for w in range(W):
            self.assertEqual(len(db.children("/w%d" % w)), N)           # ни одна запись не потерялась
        self.assertEqual(len(db.q("SELECT 1 FROM local")), W * N)


class TestStatsDoNotBlockWriters(unittest.TestCase):
    def test_aggregate_reads_do_not_wait_for_global_lock(self):
        """Тяжёлые подсчёты для веб-интерфейса идут отдельным соединением: пока общий замок занят, они отвечают."""
        tmp = tempfile.mkdtemp()
        db = DB(os.path.join(tmp, "t.db"))
        db.put_nodes([("/a/f%d" % i, "/a", "file", "m", 10, "t") for i in range(50)])
        db.flush()
        got = []
        release = threading.Event()

        def holder():
            with db.lock:
                release.wait(20)
        h = threading.Thread(target=holder, daemon=True)
        h.start()
        time.sleep(0.2)

        def reader():
            got.append((db.subtree_stats("/a"), db.local_stats("/a"), db.dlq_stats()))
        th = threading.Thread(target=reader, daemon=True)
        th.start()
        th.join(5)
        alive = th.is_alive()
        release.set()
        h.join(5)
        self.assertFalse(alive, "подсчёт ждёт общий замок базы")
        self.assertEqual(got[0][0], (50, 500))


class TestEngineUnderLoad(Base):
    def test_cycles_with_web_selection_and_cloud_changes(self):
        for d in ("a", "b", "c"):
            for i in range(30):
                self.fake.put("/%s/s%d/f%02d.txt" % (d, i % 3, i), ("%s%d" % (d, i)).encode())
        self.rules("+ /a\n")
        self.cfg.update(web_host="127.0.0.1", web_port=0, poll_seconds=1)
        srv, app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        url = "http://127.0.0.1:%d" % srv.server_address[1]
        stop = threading.Event()
        ch = Chaos()

        def get(path):
            with urllib.request.urlopen(url + path, timeout=20) as r:
                return json.loads(r.read())

        def post(path, body):
            req = urllib.request.Request(url + path, json.dumps(body).encode(), method="POST", headers={"X-YD": "1"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())

        def web_reader():
            while not stop.is_set():
                for path in ("/api/status", "/api/tree?path=/", "/api/tree?path=/a", "/api/log?n=50&level=warning"):
                    get(path)

        def web_selector():
            rnd = random.Random(1)
            while not stop.is_set():
                d = rnd.choice(["/b", "/c", "/a/s1"])
                post("/api/select", {"path": d, "selected": rnd.random() < 0.5})
                time.sleep(0.01)

        def cloud_changer():
            rnd = random.Random(2)
            n = 0
            while not stop.is_set():
                n += 1
                self.fake.put("/a/s%d/new%03d.txt" % (n % 3, n), b"n%d" % n)
                if n % 4 == 0:
                    try:
                        self.fake.delete("/a/s%d/new%03d.txt" % ((n - 2) % 3, n - 3))
                    except Exception:                    # noqa: BLE001
                        pass
                time.sleep(0.01)

        for fn in (web_reader, web_reader, web_selector, cloud_changer):
            ch.go(fn)
        try:
            for _ in range(6):
                self.eng.interrupt.clear()            # как в цикле демона: веб-запросы прерывают текущий проход, он начинается заново
                self.eng.cycle(full=True)
                self.eng.interrupt.clear()
                self.eng.cycle(full=False, force=True)
        finally:
            stop.set()
        stuck = ch.join(60)
        srv.shutdown()
        self.assertEqual(stuck, [], "потоки зависли")
        self.assertEqual(ch.errors, [])
        # после остановки возмущений обход сходится: зеркало равно выбранному в облаке
        self.rules("+ /a\n")
        want = {p for p in self.fake.files if p.startswith("/a/")}
        tries = 0
        while tries < 12:                     # фоновое освобождение места после снятия галочки могло ещё идти
            self.eng.interrupt.clear()
            self.eng.cycle(full=True)
            tries += 1
            got = self.tree()
            if got == want:
                break
            time.sleep(0.5)
        self.assertEqual(got, want)
        self.assertGreaterEqual(len(got), 30)


if __name__ == "__main__":
    unittest.main()
