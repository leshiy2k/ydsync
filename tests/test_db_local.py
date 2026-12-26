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


if __name__ == "__main__":
    unittest.main()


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
