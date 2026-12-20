import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ydsync.selection import Selection  # noqa: E402


class TestAddIncludes(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = os.path.join(self.d, "selection.txt")

    def test_append_keeps_existing_lines_and_index(self):
        open(self.p, "w", encoding="utf-8").write("# комментарий\n+ /a\n- /a/skip")     # без перевода строки в конце
        s = Selection(self.p)
        s.add_includes(["/b/x.txt", "/b/y.txt", "/a", "/b/x.txt", "/c/d/e.txt"])
        self.assertEqual(open(self.p, encoding="utf-8").read().splitlines(),
                         ["# комментарий", "+ /a", "- /a/skip", "+ /b/x.txt", "+ /b/y.txt", "+ /c/d/e.txt"])
        self.assertTrue(s.selected("/b/x.txt"))
        self.assertTrue(s.has_include_below("/c"))
        self.assertTrue(s.has_include_below("/c/d"))
        self.assertTrue(s.excluded("/a/skip/q"))
        s2 = Selection(self.p)                       # свежее чтение файла даёт то же самое
        self.assertEqual(s2.rules, s.rules)
        self.assertEqual(s2.signature(), s.signature())

    def test_creates_missing_file_and_skips_duplicates(self):
        s = Selection(self.p)
        s.add_includes(["/x", "/x"])
        s.add_includes(["/x"])
        self.assertEqual(open(self.p).read(), "+ /x\n")

    def test_many_rules_fast(self):
        import time
        s = Selection(self.p)
        t = time.time()
        for i in range(300):
            s.add_includes(["/ф/%d/%d.jpg" % (i, k) for k in range(50)])
        self.assertLess(time.time() - t, 5)
        self.assertEqual(len(s.rules), 15000)
        self.assertEqual(len(Selection(self.p).rules), 15000)


if __name__ == "__main__":
    unittest.main()


class TestForgetSubtree(unittest.TestCase):
    def test_forget_subtree_one_rewrite(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "s.txt")
        open(p, "w", encoding="utf-8").write("# c\n+ /a\n+ /a/x.txt\n- /a/skip\n+ /a/skip/y\n+ /ab\n+ /b/z\n")
        s = Selection(p)
        self.assertEqual(s.forget_subtree("/a"), 4)
        self.assertEqual(open(p, encoding="utf-8").read(), "# c\n+ /ab\n+ /b/z\n")
        self.assertFalse(s.selected("/a/x.txt"))
        self.assertTrue(s.selected("/ab/q"))


class TestRoots(unittest.TestCase):
    def test_roots_drop_nested_and_scale(self):
        import time
        from ydsync.engine import Engine

        class F:
            def __init__(self, c):
                self.c = c

            def candidates(self):
                return self.c
        c = sorted(["/a", "/a/b", "/a/b/c.txt", "/ab", "/x/y/z"] + ["/f/%d/%d.jpg" % (i // 50, i) for i in range(40000)])
        t = time.time()
        r = Engine.roots(F(c))
        self.assertLess(time.time() - t, 3)
        self.assertEqual(len(r), 40000 + 3)
        self.assertEqual(sorted(x for x in r if not x.startswith("/f/")), ["/a", "/ab", "/x/y/z"])
        self.assertEqual(Engine.roots(F(["/", "/a", "/b/c"])), ["/"])
