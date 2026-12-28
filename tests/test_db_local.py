import os
import tempfile
import unittest

from ydsync.db import DB, sub_range


class TestLocalLevel(unittest.TestCase):
    def test_level_matches_bruteforce(self):
        paths = ["/a/f", "/a/g.txt", "/a-b", "/a.b", "/a0", "/a/b/c", "/a/b/d/e", "/a/b2", "/a/b-x", "/a/b.y",
                 "/a/я/ф", "/a/ё", "/z", "/a/b/c2", "/a b/c"]
        with tempfile.TemporaryDirectory() as tmp:
            db = DB(os.path.join(tmp, "t.db"))
            for x in paths:
                db.local_put(x, "m", 1, 1.0)
            for base in ("/", "/a", "/a/b", "/a/b/d", "/a/я", "/none"):
                lo, hi = sub_range(base)
                n = len(lo)
                inside = [x for x in paths if lo <= x < hi]
                files = sorted(x for x in inside if "/" not in x[n:])
                dirs = sorted({x[:n + x[n:].index("/")] for x in inside if "/" in x[n:]})
                self.assertEqual(sorted(r["path"] for r in db.local_in_dir(base)), files, base)
                self.assertEqual(sorted(db.local_subdirs(base)), dirs, base)



class TestDbCacheSize(unittest.TestCase):
    def test_cache_size_follows_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DB(os.path.join(tmp, "a.db"), 512)
            self.assertEqual(db.c.execute("PRAGMA cache_size").fetchone()[0], -512 * 1024)
            db2 = DB(os.path.join(tmp, "b.db"))
            self.assertEqual(db2.c.execute("PRAGMA cache_size").fetchone()[0], -64 * 1024)


class TestArchAllNoSharedLock(unittest.TestCase):
    def test_arch_all_does_not_hold_shared_lock(self):
        import tempfile, os
        from ydsync.db import DB
        d = tempfile.mkdtemp()
        db = DB(os.path.join(d, "i.db"))
        db.arch_put("a/1", "p1", "m", 5, 1.0)
        db.arch_put("a/2", "p2", "m", 6, None)
        db.flush()
        with db.lock:                      # общая блокировка занята другим потоком
            import threading
            res = []
            t = threading.Thread(target=lambda: res.append(db.arch_all()))
            t.start(); t.join(5)
            self.assertFalse(t.is_alive())
        self.assertEqual(res[0], {"a/1": (5, 1.0), "a/2": (6, 0)})


class TestSplitFiles(unittest.TestCase):
    OLD = """
    CREATE TABLE nodes(path TEXT PRIMARY KEY, parent TEXT, type TEXT, md5 TEXT, size INTEGER, modified TEXT);
    CREATE TABLE dirs(path TEXT PRIMARY KEY, scanned REAL DEFAULT 0, hot_until REAL DEFAULT 0);
    CREATE TABLE local(path TEXT PRIMARY KEY, md5 TEXT, size INTEGER, synced_at REAL);
    CREATE TABLE upq(path TEXT PRIMARY KEY, t REAL);
    CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, path TEXT, info TEXT);
    """

    def _legacy(self, d):
        import sqlite3
        p = os.path.join(d, "ydsync.db")
        c = sqlite3.connect(p)
        c.executescript(self.OLD)
        c.executemany("INSERT INTO nodes(path,parent,type,md5,size,modified) VALUES(?,?,?,?,?,?)",
                      [("/a/f%d" % i, "/a", "file", "m", i, "t") for i in range(20)])
        c.executemany("INSERT INTO local(path,md5,size,synced_at) VALUES(?,?,?,?)", [("/a/f%d" % i, "m", i, 1.0) for i in range(5)])
        c.executemany("INSERT INTO upq VALUES(?,?)", [("/u%d" % i, 1.0) for i in range(3)])
        c.execute("INSERT INTO meta VALUES('k','v')")
        c.executemany("INSERT INTO events(ts,kind,path,info) VALUES(1,'x',?,'')", [("/e%d" % i,) for i in range(4)])
        c.commit()
        c.close()
        return p

    def test_migration_and_joins(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            old = self._legacy(d)
            before = open(old, "rb").read()
            db = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"), legacy=old)
            self.assertEqual(db.upq_count(), 3)
            self.assertEqual(db.meta_get("k"), "v")
            self.assertEqual(db.events_count("x", 0), 4)
            self.assertEqual(len(list(db.iter_files())), 20)
            self.assertEqual(db.qr("SELECT COUNT(*) c FROM nodes n JOIN local l ON l.path=n.path")[0]["c"], 5)
            self.assertEqual(db.q("SELECT COUNT(*) c FROM nodes n LEFT JOIN local l ON l.path=n.path WHERE l.path IS NULL")[0]["c"], 15)
            for f, tbl in (("cloud.db", "local"), ("state.db", "nodes"), ("events.db", "upq")):
                c = sqlite3.connect(os.path.join(d, f))
                self.assertIsNone(c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (tbl,)).fetchone(), f + " " + tbl)
                c.close()
            self.assertEqual(open(old, "rb").read(), before)               # старый файл не тронут
            db.event_add("y", "/z")
            self.assertEqual(db.events_count("y", 0), 1)

    def test_migration_keeps_wal_tail_while_reader_blocks_checkpoint(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            old = self._legacy(d)
            w = sqlite3.connect(old)
            w.execute("PRAGMA journal_mode=WAL")
            w.execute("PRAGMA wal_autocheckpoint=0")
            rd = sqlite3.connect(old)
            rd.execute("BEGIN")
            rd.execute("SELECT COUNT(*) FROM nodes").fetchall()           # читатель мешает сбросу журнала в основной файл
            w.execute("INSERT INTO meta VALUES('tail','1')")
            w.commit()                                                    # запись лежит только в -wal
            db = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"), legacy=old)
            self.assertEqual(db.meta_get("tail"), "1")
            rd.close()
            w.close()

    def test_second_start_does_not_repeat(self):
        with tempfile.TemporaryDirectory() as d:
            old = self._legacy(d)
            kw = dict(legacy=old)
            db = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"), **kw)
            db.upq_add(["/new"])
            db.c.close()
            db2 = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"), **kw)
            self.assertEqual(db2.upq_count(), 4)

    def test_leftover_part_files_are_discarded(self):
        with tempfile.TemporaryDirectory() as d:
            old = self._legacy(d)
            for n in ("cloud.db.part", "state.db.part", "events.db.part"):
                open(os.path.join(d, n), "wb").write(b"junk")
            db = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"), legacy=old)
            self.assertEqual(db.upq_count(), 3)
            self.assertFalse(os.path.exists(os.path.join(d, "cloud.db.part")))

    def test_state_backup(self):
        with tempfile.TemporaryDirectory() as d:
            db = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"))
            db.upq_add(["/a", "/b"])
            dst = db.backup_state()
            import sqlite3
            c = sqlite3.connect(dst)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM upq").fetchone()[0], 2)
            c.close()
            self.assertEqual(db.backup_state(), dst)                          # в тот же день повторно не пишем


class TestSeparateLocks(unittest.TestCase):
    def _db(self, d):
        return DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"))

    def test_routing(self):
        from ydsync.db import route
        self.assertEqual(route("SELECT * FROM nodes WHERE path=?"), "cloud")
        self.assertEqual(route("SELECT 1 FROM nodes n LEFT JOIN local l ON l.path=n.path"), "cloud")
        self.assertEqual(route("SELECT * FROM aidx_dirs"), "cloud")
        self.assertEqual(route("SELECT * FROM local WHERE path=?"), "st")
        self.assertEqual(route("SELECT d.path FROM dlq d LEFT JOIN fails f ON f.path=d.path"), "st")
        self.assertEqual(route("INSERT INTO events(ts) VALUES(1)"), "ev")
        self.assertEqual(route("SELECT 1"), "cloud")

    def test_state_and_events_do_not_wait_for_cloud_lock(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            db = self._db(d)
            db.upq_add(["/a"])
            started, release, done = threading.Event(), threading.Event(), []

            def hold():
                with db.lock:                      # облачная блокировка занята надолго
                    started.set()
                    release.wait(10)
            th = threading.Thread(target=hold)
            th.start()
            started.wait()

            def work():
                db.upq_add(["/b"])
                db.local_put("/x", "m", 1, 1.0)
                db.event_add("k", "/p")
                done.append(db.upq_count())
            w = threading.Thread(target=work)
            w.start()
            w.join(3)
            alive = w.is_alive()
            release.set()
            th.join()
            w.join()
            self.assertFalse(alive, "запись состояния ждала облачную блокировку")
            self.assertEqual(done, [2])

    def test_cloud_query_with_join_still_works_while_state_busy(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            db = self._db(d)
            db.put_nodes([("/a/f", "/a", "file", "m", 1, "t")])
            db.local_put("/a/f", "m", 1, 1.0)
            with db._op("busy", "st"):
                r = db.q("SELECT COUNT(*) c FROM nodes n JOIN local l ON l.path=n.path")
            self.assertEqual(r[0]["c"], 1)


if __name__ == "__main__":
    unittest.main()
