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
