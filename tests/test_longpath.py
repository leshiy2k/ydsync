import ntpath
import os
import tempfile
import unittest

from ydsync import longpath


def deep(n=300, drive="C:\\"):
    return drive + "\\".join(["папка%03d" % i for i in range(n // 8)]) + "\\файл.bin"


class TestExt(unittest.TestCase):
    def test_short_paths_unchanged(self):
        for p in ("C:\\YandexDisk\\a\\b.txt", "D:/x/y", "\\\\srv\\share\\f.txt", "relative\\p"):
            self.assertEqual(longpath.ext(p, ntpath), p)

    def test_relative_path_is_measured_after_abspath(self):
        class M:                                   # abspath делает из короткого относительного пути длинный
            abspath = staticmethod(lambda p: "C:\\" + "d\\" * 130 + p)
            normpath = staticmethod(ntpath.normpath)
        r = longpath.ext("f.txt", M)
        self.assertTrue(r.startswith("\\\\?\\C:\\"), r)

    def test_long_drive_path_gets_prefix(self):
        p = deep()
        self.assertGreater(len(p), longpath.LIMIT)
        self.assertEqual(longpath.ext(p, ntpath), "\\\\?\\" + p)

    def test_long_unc_path(self):
        p = "\\\\srv\\share\\" + "\\".join(["папка%03d" % i for i in range(40)])
        self.assertGreater(len(p), longpath.LIMIT)
        self.assertEqual(longpath.ext(p, ntpath), "\\\\?\\UNC\\" + p[2:])

    def test_forward_slashes_and_dots_are_normalized(self):
        p = "C:/" + "/".join(["папка%03d" % i for i in range(40)]) + "/../x.bin"
        e = longpath.ext(p, ntpath)
        self.assertTrue(e.startswith("\\\\?\\C:\\"))
        self.assertNotIn("/", e)
        self.assertNotIn("..", e)

    def test_already_prefixed_and_pathlike(self):
        p = "\\\\?\\" + deep()
        self.assertEqual(longpath.ext(p, ntpath), p)

        class PL:
            def __fspath__(self):
                return deep()
        self.assertEqual(longpath.ext(PL(), ntpath), "\\\\?\\" + deep())

    def test_nonstring_passes_through(self):
        self.assertEqual(longpath.ext(5, ntpath), 5)
        self.assertEqual(longpath.ext(b"abc", ntpath), b"abc")

    def test_plain_is_inverse(self):
        p = deep()
        self.assertEqual(longpath.plain(longpath.ext(p, ntpath)), p)
        u = "\\\\srv\\share\\" + "\\".join(["папка%03d" % i for i in range(40)])
        self.assertEqual(longpath.plain(longpath.ext(u, ntpath)), u)

    def test_install_is_noop_outside_windows(self):
        if os.name == "nt":
            self.skipTest("только вне Windows")
        self.assertFalse(longpath.install())
        self.assertFalse(longpath.active())


class TestScanProxy(unittest.TestCase):
    def test_entries_keep_plain_paths(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "sub"))
            open(os.path.join(d, "f.txt"), "w").close()
            with longpath._Scan(os.scandir(d), d) as it:
                got = {e.name: e for e in it}
            self.assertEqual(got["f.txt"].path, os.path.join(d, "f.txt"))
            self.assertTrue(got["sub"].is_dir())
            self.assertTrue(got["f.txt"].is_file())
            self.assertFalse(got["f.txt"].is_symlink())
            self.assertEqual(os.fspath(got["sub"]), os.path.join(d, "sub"))


class TestInstallPlumbing(unittest.TestCase):
    def test_wrappers_route_paths_through_ext(self):
        """Подмена функций os: «длинный» путь (здесь условно с меткой LONG) превращается в рабочий; walk, makedirs, rename, open проходят."""
        import subprocess
        import sys
        code = r'''
import os, sys, tempfile, shutil
from ydsync import longpath
os.name = "nt"
assert longpath.install()
os.name = "posix"
d = tempfile.mkdtemp()
longpath.ext = lambda p, mod=None: p.replace("LONG", "real") if isinstance(p, str) else p
L = os.path.join(d, "LONG")
os.makedirs(os.path.join(L, "a", "b"))
assert os.path.isdir(L) and os.path.exists(os.path.join(L, "a"))
with open(os.path.join(L, "a", "f.txt"), "w") as f:
    f.write("hi")
assert os.path.getsize(os.path.join(L, "a", "f.txt")) == 2
assert os.stat(os.path.join(L, "a", "f.txt")).st_size == 2
os.rename(os.path.join(L, "a", "f.txt"), os.path.join(L, "a", "g.txt"))
os.utime(os.path.join(L, "a", "g.txt"), (1, 1))
assert sorted(os.listdir(os.path.join(L, "a"))) == ["b", "g.txt"]
names = []
for r, ds, fs in os.walk(L):
    assert "real" not in r, r
    names += [os.path.join(r, x) for x in fs]
assert names == [os.path.join(L, "a", "g.txt")], names
with os.scandir(os.path.join(L, "a")) as it:
    es = {e.name: e.path for e in it}
assert es["g.txt"] == os.path.join(L, "a", "g.txt"), es
shutil.copyfile(os.path.join(L, "a", "g.txt"), os.path.join(L, "a", "h.txt"))
os.remove(os.path.join(L, "a", "h.txt"))
os.rmdir(os.path.join(L, "a", "b"))
shutil.rmtree(L)
assert not os.path.exists(os.path.join(d, "real"))
fd = os.open(__file__ if "__file__" in globals() else sys.executable, os.O_RDONLY)
os.fstat(fd); os.close(fd)
print("OK")
'''
        r = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r)\n%s" % (
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), code)], capture_output=True, text=True)
        self.assertIn("OK", r.stdout, r.stdout + r.stderr)
