import hashlib
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from fake_api import Fake                      # noqa: E402
from ydsync import config as cfgmod             # noqa: E402
from ydsync.api import Api                      # noqa: E402
from ydsync.db import DB                        # noqa: E402
from ydsync.engine import Engine                # noqa: E402
from ydsync.selection import Selection          # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = Fake()
        base = self.fake.start()
        self.cfg = dict(cfgmod.DEFAULTS)
        self.cfg.update(
            api_base=base, token_file=os.path.join(self.tmp, "token"),
            state_dir=os.path.join(self.tmp, "state"),
            mirror_root=os.path.join(self.tmp, "mirror"),
            archive_root=os.path.join(self.tmp, "archive"),
            oauth_client_id="", rps_start=1000.0, rps_max=1000.0, rps_min=50.0, min_free_gb=0,
            scan_workers=4, download_workers=3)
        os.makedirs(self.cfg["state_dir"])
        with open(self.cfg["token_file"], "w") as f:
            f.write("test\n")
        self.sel_path = os.path.join(self.cfg["state_dir"], "selection.txt")
        self.make()

    def make(self, dry=False):
        self.db = DB(os.path.join(self.cfg["state_dir"], "ydsync.db"))
        self.sel = Selection(self.sel_path)
        self.eng = Engine(self.cfg, self.db, Api(self.cfg), self.sel, dry=dry)

    def tearDown(self):
        self.fake.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def m(self, p):
        return os.path.join(self.cfg["mirror_root"], *p.strip("/").split("/"))

    def rules(self, text):
        with open(self.sel_path, "w", encoding="utf-8") as f:
            f.write(text)
        self.sel.reload()

    def tree(self):
        out = set()
        for d, _, fs in os.walk(self.cfg["mirror_root"]):
            if ".ydsync-tmp" in d:
                continue
            for f in fs:
                out.add("/" + os.path.relpath(os.path.join(d, f), self.cfg["mirror_root"]).replace(os.sep, "/"))
        return out


class TestSync(Base):
    def test_first_sync_and_update(self):
        self.fake.put("/a/f1.txt", b"one")
        self.fake.put("/a/sub/f2.txt", b"two" * 1000)
        self.fake.put("/b/g.txt", b"nope")
        self.rules("+ /a\n")
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(self.tree(), {"/a/f1.txt", "/a/sub/f2.txt"})
        self.assertEqual(open(self.m("/a/f1.txt"), "rb").read(), b"one")
        # изменение в облаке
        self.fake.put("/a/f1.txt", b"one-changed")
        self.fake.put("/a/new.txt", b"new")
        self.assertTrue(self.eng.cycle(full=False))
        self.assertEqual(open(self.m("/a/f1.txt"), "rb").read(), b"one-changed")
        self.assertIn("/a/new.txt", self.tree())

    def test_remote_delete_goes_to_archive(self):
        self.fake.put("/a/f1.txt", b"one")
        self.fake.put("/a/f2.txt", b"two")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        self.fake.delete("/a/f2.txt")
        self.eng.cycle(full=False)
        self.assertEqual(self.tree(), {"/a/f1.txt"})
        arch = [os.path.join(d, f) for d, _, fs in os.walk(self.cfg["archive_root"]) for f in fs]
        self.assertEqual(len(arch), 1)
        self.assertEqual(open(arch[0], "rb").read(), b"two")

    def test_unselect_deletes_local(self):
        self.fake.put("/a/f1.txt", b"one")
        self.fake.put("/a/sub/f2.txt", b"two")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        self.assertEqual(len(self.tree()), 2)
        self.rules("+ /a\n- /a/sub\n")
        self.eng.cycle(full=False)
        self.assertEqual(self.tree(), {"/a/f1.txt"})
        self.assertFalse(os.path.exists(self.m("/a/sub")))   # пустая папка убрана

    def test_adopt_fast_accepts_by_size_and_mtime_without_reading(self):
        self.fake.put("/a/f.txt", b"abcdef")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        row = self.db.q("SELECT modified FROM nodes WHERE path='/a/f.txt'")[0]
        lp = self.m("/a/f.txt")
        # «чужая» копия: тот же размер, другое содержимое, но время как в облаке: быстрый режим поверит времени
        import ydsync.engine as E
        import ydsync.engine_dl as D              # is_synced живёт здесь: имя md5_file подменяем в этом модуле
        self.db.local_del("/a/f.txt")
        with open(lp, "wb") as f:
            f.write(b"XXXXXX")
        ts = E.parse_ts(row["modified"])
        os.utime(lp, (ts, ts))
        self.cfg["adopt_fast"] = True
        called = []
        orig = D.md5_file
        D.md5_file = lambda p: (called.append(p), orig(p))[1]
        try:
            self.assertTrue(self.eng.is_synced(self.db.q("SELECT path,md5,size,modified FROM nodes WHERE path='/a/f.txt'")[0]))
            self.assertEqual(called, [])                 # md5 не читали
            # время не совпало: сверка по md5, содержимое чужое, не принимаем
            self.db.local_del("/a/f.txt")
            os.utime(lp, (ts + 3600, ts + 3600))
            self.assertFalse(self.eng.is_synced(self.db.q("SELECT path,md5,size,modified FROM nodes WHERE path='/a/f.txt'")[0]))
            self.assertEqual(called, [lp])
        finally:
            D.md5_file = orig

    def test_single_file_rules_share_one_listing(self):
        for i in range(6):
            self.fake.put("/ph/f%d.jpg" % i, b"x%d" % i)
        self.fake.put("/ph/other.jpg", b"o")
        self.rules("".join("+ /ph/f%d.jpg\n" % i for i in range(6)))
        self.eng.cycle(full=True)                       # первый проход: файлы ещё неизвестны индексу
        calls = []
        orig = self.eng.api.list_dir
        self.eng.api.list_dir = lambda p, *a, **k: (calls.append(p), orig(p, *a, **k))[1]
        self.eng.cycle(full=True)
        self.assertEqual(calls, ["/ph"])                # один запрос на папку вместо шести
        self.assertEqual(self.tree(), {"/ph/f%d.jpg" % i for i in range(6)})

    def test_include_inside_exclude(self):
        self.fake.put("/a/x.txt", b"x")
        self.fake.put("/a/b/y.txt", b"y")
        self.fake.put("/a/b/c/z.txt", b"z")
        self.rules("+ /a\n- /a/b\n+ /a/b/c\n")
        self.eng.cycle(full=True)
        self.assertEqual(self.tree(), {"/a/x.txt", "/a/b/c/z.txt"})

    def test_pin_survives_cleanup_and_unpin_removes(self):
        self.fake.put("/b/g.txt", b"gg")
        self.fake.put("/a/f.txt", b"ff")
        self.rules("+ /a\n")
        self.db.pin_add("/b")
        self.eng.cycle(full=False)
        self.assertEqual(self.tree(), {"/a/f.txt", "/b/g.txt"})
        self.eng.cycle(full=True)
        self.assertIn("/b/g.txt", self.tree())
        self.db.pin_del("/b")
        self.eng.cycle(full=False)
        self.assertEqual(self.tree(), {"/a/f.txt"})

    def test_resume_partial_download(self):
        data = os.urandom(200000)
        self.fake.put("/a/big.bin", data)
        self.rules("+ /a\n")
        tmpdir = os.path.join(self.cfg["mirror_root"], ".ydsync-tmp")
        os.makedirs(tmpdir)
        part = os.path.join(tmpdir, hashlib.sha1(b"/a/big.bin").hexdigest() + ".part")
        with open(part, "wb") as f:
            f.write(data[:50000])
        self.eng.cycle(full=True)
        self.assertEqual(open(self.m("/a/big.bin"), "rb").read(), data)

    def test_corrupt_partial_is_redone(self):
        data = os.urandom(10000)
        self.fake.put("/a/big.bin", data)
        self.rules("+ /a\n")
        tmpdir = os.path.join(self.cfg["mirror_root"], ".ydsync-tmp")
        os.makedirs(tmpdir)
        part = os.path.join(tmpdir, hashlib.sha1(b"/a/big.bin").hexdigest() + ".part")
        with open(part, "wb") as f:
            f.write(b"garbage" * 100)        # неверное начало
        self.eng.cycle(full=True)
        self.assertEqual(open(self.m("/a/big.bin"), "rb").read(), data)

    def test_max_delete_guard(self):
        for i in range(5):
            self.fake.put("/a/f%d.txt" % i, b"x%d" % i)
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        self.cfg["max_delete"] = 2
        self.rules("")                        # выбор «пропал»
        self.assertFalse(self.eng.cycle(full=False))
        self.assertEqual(len(self.tree()), 5)  # ничего не удалено
        self.eng.cycle(full=False, force=True)
        self.assertEqual(self.tree(), set())

    def test_adopt_existing(self):
        self.fake.put("/a/f1.txt", b"hello")
        self.rules("+ /a\n")
        os.makedirs(os.path.dirname(self.m("/a/f1.txt")))
        with open(self.m("/a/f1.txt"), "wb") as f:
            f.write(b"hello")
        before = self.fake.requests
        self.eng.cycle(full=True)
        self.assertEqual(self.db.local_get("/a/f1.txt")["md5"], hashlib.md5(b"hello").hexdigest())
        # на скачивание запросов не тратили: только листинг
        self.assertEqual(self.fake.requests - before, 1)

    def test_untracked_file_never_deleted(self):
        self.fake.put("/a/f1.txt", b"1")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        mine = self.m("/other/mine.txt")
        os.makedirs(os.path.dirname(mine))
        open(mine, "w").write("не трогать")
        self.rules("")
        self.eng.cycle(full=False, force=True)
        self.assertEqual(self.tree(), {"/other/mine.txt"})

    def test_429_backoff_keeps_going(self):
        self.fake.put("/a/f1.txt", b"1")
        self.rules("+ /a\n")
        self.fake.fail_429 = 3
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(self.tree(), {"/a/f1.txt"})

    def test_5xx_counted_by_method(self):
        self.fake.put("/a/f1.txt", b"1")
        self.rules("+ /a\n")
        self.fake.fail_5xx = 2
        self.assertTrue(self.eng.cycle(full=True))
        self.assertEqual(self.tree(), {"/a/f1.txt"})
        self.assertEqual(self.eng.api.stats["5xx"], 2)
        self.assertEqual(self.eng.api.byerr.get("5xx resources"), 2)

    def test_rules_for_deleted_cloud_folder_are_dropped(self):
        self.fake.put("/a/sub/f.txt", b"1")
        self.fake.put("/a/other/g.txt", b"2")
        self.fake.put("/keep/k.txt", b"3")
        self.rules("+ /a/sub\n+ /a/sub/f.txt\n+ /a/other\n- /a/other/x\n+ /keep\n")
        self.db.pin_add("/a/sub/f.txt")
        self.eng.cycle(full=True)
        self.assertIn("/a/sub/f.txt", self.tree())
        self.assertTrue(self.sel.has_include_below("/a"))
        self.fake.delete("/a/sub")                     # удалили папку в облаке (на сайте)
        self.eng.cycle(full=True)
        txt = open(self.sel_path, encoding="utf-8").read()
        self.assertNotIn("/a/sub", txt)
        self.assertIn("+ /a/other", txt)               # остальные правила остались
        self.assertIn("+ /keep", txt)
        self.assertNotIn("/a/sub/f.txt", self.db.pins())
        # родитель остался частично выбранным только из-за живой подпапки /a/other
        self.fake.delete("/a/other")
        self.eng.rules_checked = 0
        self.eng.cycle(full=False)
        self.assertFalse(self.sel.has_include_below("/a"))
        self.assertTrue(self.sel.has_include_below("/"))   # /keep жив

    def test_rules_dropped_right_after_removal_seen(self):
        self.fake.put("/a/sub/f.txt", b"1")
        self.fake.put("/a/f2.txt", b"2")
        self.rules("+ /a/sub\n+ /a/sub/f.txt\n+ /a/f2.txt\n")
        self.eng.cycle(full=True)
        self.fake.delete("/a/sub/f.txt")
        self.eng.rules_checked = __import__("time").time()     # общая проверка по расписанию не успеет: снимать должно само обнаружение
        self.eng.cycle(full=False, force=True)
        txt = open(self.sel_path, encoding="utf-8").read()
        self.assertNotIn("/a/sub/f.txt", txt)
        self.assertIn("+ /a/sub\n", txt)
        self.fake.delete("/a/sub")
        self.eng.rules_checked = __import__("time").time()
        self.eng.cycle(full=False, force=True)
        txt = open(self.sel_path, encoding="utf-8").read()
        self.assertNotIn("/a/sub", txt)
        self.assertIn("+ /a/f2.txt", txt)

    def test_truncated_listing_is_not_deletion(self):
        from ydsync.api import ApiError
        for i in range(25):
            self.fake.put("/a/f%02d.txt" % i, b"x")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        self.assertEqual(len(self.tree()), 25)
        real = self.eng.api._get_json
        calls = []

        def truncated(url, *a, **k):               # Яндекс обрывает список: 10 элементов из 25, дальше пустая страница
            d = real(url, *a, **k)
            emb = d.get("_embedded")
            if emb and "/resources?" in url and "offset=0" in url and not calls:
                calls.append(1)
                emb["items"] = emb["items"][:10]
            return d
        self.eng.api._get_json = truncated
        self.eng.cycle(full=True)
        self.eng.api._get_json = real
        self.assertEqual(len(self.tree()), 25)      # ничего не ушло в архив
        self.assertFalse(os.path.isdir(self.cfg["archive_root"]) and os.listdir(self.cfg["archive_root"]))

    def test_mass_removal_confirmed_is_applied(self):
        for i in range(25):
            self.fake.put("/a/f%02d.txt" % i, b"x")
        self.fake.put("/a/keep.txt", b"k")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        for i in range(25):
            self.fake.delete("/a/f%02d.txt" % i)
        self.eng.cycle(full=True)
        self.assertEqual(self.tree(), {"/a/keep.txt"})

    def test_rules_not_dropped_on_api_error(self):
        from ydsync.api import ApiError
        self.fake.put("/a/f.txt", b"1")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)

        def boom(path):
            raise ApiError("сбой Яндекса")                # не «папки нет», правила трогать нельзя
        self.eng.api.meta = boom
        self.eng.rules_dirty = True
        self.eng.rules_checked = 0
        self.assertEqual(self.eng.prune_dead_rules(), 0)
        self.assertIn("+ /a", open(self.sel_path, encoding="utf-8").read())

    def test_dry_run_changes_nothing(self):
        self.fake.put("/a/f1.txt", b"one")
        self.rules("+ /a\n")
        self.make(dry=True)
        self.eng.cycle(full=True)
        self.assertEqual(self.tree(), set())
        self.assertEqual(self.eng.pending_files, 1)

    def test_path_traversal_rejected(self):
        with self.assertRaises(ValueError):
            self.eng.local_path("/a/../../etc/passwd")

    def test_hot_dir_rescanned_quickly(self):
        self.fake.put("/a/d1/f.txt", b"1")
        self.fake.put("/a/d2/g.txt", b"2")
        self.rules("+ /a\n")
        self.eng.cycle(full=True)
        self.fake.put("/a/d1/new.txt", b"n")       # изменение в уже обойдённой подпапке
        self.eng.cycle(full=False)                 # быстрый цикл смотрит только корень, d1 ещё не «горячая»
        self.assertNotIn("/a/d1/new.txt", self.tree())
        self.eng.cycle(full=True)                  # полный обход замечает и помечает d1 горячей
        self.assertIn("/a/d1/new.txt", self.tree())
        self.fake.put("/a/d1/new2.txt", b"n2")
        self.eng.cycle(full=False)
        self.assertIn("/a/d1/new2.txt", self.tree())


class TestDBBatching(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db = DB(os.path.join(self.d, "t.db"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def rows(self, n, parent="/a"):
        return [("%s/f%d" % (parent, i), parent, "file", "m%d" % i, i, "t") for i in range(n)]

    def test_buffer_not_written_until_flush_but_visible_to_readers(self):
        import sqlite3
        self.db.put_nodes(self.rows(10))
        other = sqlite3.connect(os.path.join(self.d, "t.db"))
        self.assertEqual(other.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 0)   # ещё в буфере
        self.assertEqual(len(list(self.db.iter_files())), 10)                           # чтение сбрасывает буфер
        self.assertEqual(other.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 10)
        other.close()

    def test_auto_flush_by_size(self):
        import sqlite3
        self.db.BATCH_NODES = 50
        self.db.put_nodes(self.rows(60))
        other = sqlite3.connect(os.path.join(self.d, "t.db"))
        self.assertEqual(other.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 60)
        other.close()

    def test_delete_subtree_sees_buffered_rows(self):
        self.db.put_nodes(self.rows(5, "/a/b"))
        self.db.mark_scanned("/a/b")
        self.db.del_subtree("/a")
        self.assertEqual(len(list(self.db.iter_files())), 0)
        self.assertEqual(self.db.scanned_set(), set())

    def test_children_reads_stored_rows_and_upsert_updates(self):
        self.db.put_nodes(self.rows(3))
        self.db.flush()
        self.assertEqual(len(self.db.children("/a")), 3)
        self.db.put_nodes([("/a/f0", "/a", "file", "new", 99, "t2")])
        self.db.flush()
        r = [x for x in self.db.children("/a") if x["path"] == "/a/f0"][0]
        self.assertEqual((r["md5"], r["size"]), ("new", 99))

    def test_hot_until_keeps_maximum(self):
        self.db.mark_scanned("/a", 100.0)
        self.db.mark_scanned("/a", 0.0)
        self.db.flush()
        self.assertEqual(self.db.hot_dirs(50.0), ["/a"])


class TestLimiter(unittest.TestCase):
    def test_burst_of_429_cuts_rate_once(self):
        from ydsync.api import RateLimiter
        lim = RateLimiter(10.0, 3.0, 10.0)
        for _ in range(16):          # 16 потоков получили 429 одновременно
            lim.throttled()
        self.assertAlmostEqual(lim.rate, 8.5)

    def test_rate_recovers_and_respects_bounds(self):
        from ydsync.api import RateLimiter
        lim = RateLimiter(5.0, 3.0, 6.0)
        for _ in range(2000):
            lim.ok()
        self.assertEqual(lim.rate, 6.0)
        lim2 = RateLimiter(3.2, 3.0, 6.0)
        lim2.throttled()
        self.assertEqual(lim2.rate, 3.0)


class TestSelection(unittest.TestCase):
    def test_rules(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "s.txt")
        open(p, "w", encoding="utf-8").write("# комментарий\n+ /Мои документы\n- /Мои документы/старое\n+/x\n")
        s = Selection(p)
        self.assertTrue(s.selected("/Мои документы/a.txt"))
        self.assertFalse(s.selected("/Мои документы/старое/a.txt"))
        self.assertFalse(s.selected("/video/a.mp4"))
        self.assertTrue(s.selected("/x"))
        self.assertFalse(s.selected("/xx"))
        s.set_rule("/video", False)
        s.forget("/x")
        self.assertFalse(s.selected("/x"))
        shutil.rmtree(d)



class TestSingleFile(Base):
    def test_files_selected_one_by_one(self):
        self.fake.put("/root.txt", b"r" * 10)
        self.fake.put("/a/x.txt", b"x")
        self.fake.put("/a/y.txt", b"y")
        open(self.sel_path, "w").write("+ /root.txt\n+ /a/x.txt\n")
        self.sel.reload()
        self.assertTrue(self.eng.cycle(full=True))
        self.assertTrue(self.eng.cycle(full=False))
        m = self.cfg["mirror_root"]
        self.assertEqual(open(os.path.join(m, "root.txt"), "rb").read(), b"r" * 10)
        self.assertTrue(os.path.exists(os.path.join(m, "a/x.txt")))
        self.assertFalse(os.path.exists(os.path.join(m, "a/y.txt")))
        self.fake.delete("/root.txt")                       # удалили в облаке: файл не должен остаться
        self.eng.cycle(full=True)


class TestLongNames(unittest.TestCase):
    def test_fs_name(self):
        from ydsync.engine import fs_name
        n = "Проект Соглашение между Правительством Республики Казахстан и Правительством Китайской Народной Республики о строительстве и эксплуатации завода по сжижению природного газа.docx"
        self.assertGreater(len(n.encode()), 255)
        r = fs_name(n)
        self.assertLessEqual(len((r + ".part").encode()), 255)
        self.assertTrue(r.endswith(".docx"))
        self.assertEqual(r, fs_name(n))                  # стабильно
        self.assertNotEqual(fs_name(n + "x"), r)         # разные имена не склеиваются
        self.assertEqual(fs_name("короткое.txt"), "короткое.txt")


if __name__ == "__main__":
    unittest.main()
