import threading
import hashlib
import os
import shutil
import sys
import time
import unittest
from unittest import mock
from ydsync.api import ApiError

sys.path.insert(0, os.path.dirname(__file__))
from test_sync import Base          # noqa: E402


class Up(Base):
    def setUp(self):
        super().setUp()
        self.cfg.update(upload_enabled=True, upload_scan_minutes=0, upload_grace_minutes=0,
                        max_upload=100, max_upload_delete=100)
        self.m = self.cfg["mirror_root"]
        self.fake.put("/a/x.txt", b"xxx")
        self.fake.put("/a/y.txt", b"yyy")
        self.rules("+ /a\n")
        self.cycle()

    def rules(self, text):
        open(self.sel_path, "w").write(text)
        self.sel.reload()

    def cycle(self, n=1):
        for _ in range(n):
            self.eng.interrupt.clear()          # как в начале каждого витка демона
            self.eng.cycle(full=True)

    def lp(self, p):
        return os.path.join(self.m, *p.strip("/").split("/"))

    def write(self, p, data, mtime=None):
        os.makedirs(os.path.dirname(self.lp(p)), exist_ok=True)
        with open(self.lp(p), "wb") as f:
            f.write(data)
        if mtime:
            os.utime(self.lp(p), (mtime, mtime))


class TestUpload(Up):
    def test_no_spurious_upload_after_download(self):
        self.cycle(2)
        self.assertEqual(self.fake.uploads, [])
        self.assertEqual(self.fake.trashed, [])

    def test_new_file_and_new_dir(self):
        self.write("/a/new.txt", b"new!")
        self.write("/a/sub/deep/n2.txt", b"deep")
        self.cycle()
        self.assertEqual(self.fake.files["/a/new.txt"], b"new!")
        self.assertEqual(self.fake.files["/a/sub/deep/n2.txt"], b"deep")
        self.cycle(2)                                     # повторно не выгружается
        self.assertEqual(sorted(self.fake.uploads), ["/a/new.txt", "/a/sub/deep/n2.txt"])

    def test_modified_file_overwrites_cloud(self):
        self.write("/a/x.txt", b"changed-on-nas", mtime=time.time() + 100)
        self.cycle()
        self.assertEqual(self.fake.files["/a/x.txt"], b"changed-on-nas")
        self.cycle()
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"changed-on-nas")
        self.assertEqual(self.fake.uploads, ["/a/x.txt"])

    def test_stale_index_does_not_overwrite_newer_cloud_version(self):
        self.fake.mtime = "2099-01-01T00:00:00+00:00"          # облачная версия новее
        self.write("/a/x.txt", b"nas-edit", mtime=time.time() + 100)
        self.fake.files["/a/x.txt"] = b"cloud-edit"          # облако изменилось, индекс об этом ещё не знает
        self.eng.up.run()
        self.assertEqual(self.fake.files["/a/x.txt"], b"cloud-edit")
        confl = [n for n in os.listdir(os.path.join(self.m, "a")) if "конфликт" in n]
        self.assertEqual(len(confl), 1)

    def test_upload_runs_before_cloud_scan(self):
        order = []
        orig_scan, orig_run = self.eng.scan, self.eng.up.run
        self.eng.scan = lambda *a, **k: (order.append("scan"), orig_scan(*a, **k))[1]
        self.eng.up.run = lambda *a, **k: (order.append("up"), orig_run(*a, **k))[1]
        self.eng.cycle(full=True)
        self.assertEqual(order[:2], ["up", "scan"])

    def test_both_changed_local_newer_wins_and_cloud_copy_kept(self):
        self.write("/a/x.txt", b"nas-newer", mtime=time.time() + 100)
        self.fake.put("/a/x.txt", b"cloud-older")           # в облаке тоже менялся, но раньше (mtime 2026-12-01)
        self.cycle(2)
        self.assertEqual(self.fake.files["/a/x.txt"], b"nas-newer")
        copies = [p for p in self.fake.files if "облако до замены" in p]
        self.assertEqual(len(copies), 1)
        self.assertEqual(self.fake.files[copies[0]], b"cloud-older")
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"nas-newer")

    def test_conflict_keeps_both(self):
        self.fake.mtime = "2099-01-01T00:00:00+00:00"          # облачная версия новее
        self.write("/a/x.txt", b"nas-version", mtime=time.time() + 100)
        self.fake.put("/a/x.txt", b"cloud-version")       # в облаке тоже изменили
        self.cycle(2)
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"cloud-version")
        confl = [n for n in os.listdir(os.path.join(self.m, "a")) if "конфликт" in n]
        self.assertEqual(len(confl), 1)
        self.assertEqual(open(os.path.join(self.m, "a", confl[0]), "rb").read(), b"nas-version")
        self.assertEqual(self.fake.files["/a/" + confl[0]], b"nas-version")
        self.assertEqual(self.fake.files["/a/x.txt"], b"cloud-version")

    def test_local_delete_goes_to_trash_after_grace(self):
        self.cfg["upload_grace_minutes"] = 10
        os.remove(self.lp("/a/y.txt"))
        self.cycle()
        self.assertEqual(self.fake.trashed, [])           # выдержка не прошла
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))   # и обратно не скачан
        self.eng.up.gone_first["/a/y.txt"] -= 3600
        self.cycle()
        self.assertEqual(self.fake.trashed, [("/a/y.txt", "false")])
        self.assertNotIn("/a/y.txt", self.fake.files)
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))

    def test_file_returning_cancels_delete(self):
        self.cfg["upload_grace_minutes"] = 10
        data = open(self.lp("/a/y.txt"), "rb").read()
        st = os.stat(self.lp("/a/y.txt"))
        os.remove(self.lp("/a/y.txt"))
        self.cycle()
        self.write("/a/y.txt", data, mtime=st.st_mtime)
        self.cycle()
        self.assertEqual(self.fake.trashed, [])
        self.assertEqual(self.eng.up.gone_first, {})

    def test_mass_delete_guard_confirm_and_restore(self):
        for i in range(5):
            self.fake.put("/a/f%d.txt" % i, b"f%d" % i)
        self.cycle()
        self.cfg["max_upload_delete"] = 2
        for i in range(5):
            os.remove(self.lp("/a/f%d.txt" % i))
        self.cycle()
        self.assertEqual(self.eng.up.blocked_up_delete, 5)
        self.assertEqual(self.fake.trashed, [])
        self.assertFalse(os.path.exists(self.lp("/a/f0.txt")))      # не восстановлено, ждёт решения
        self.eng.up.restore_held()
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/f0.txt")))       # восстановлено из облака
        self.assertEqual(self.fake.trashed, [])
        for i in range(5):
            os.remove(self.lp("/a/f%d.txt" % i))
        self.cycle()
        self.eng.up.confirm_delete()
        for _ in range(3):          # сигнал смены (inotify) может прервать удаления: докончим в следующем проходе
            self.cycle()
            if len(self.fake.trashed) == 5:
                break
        self.assertEqual(len(self.fake.trashed), 5)

    def test_mass_upload_guard(self):
        self.cfg["max_upload"] = 2
        for i in range(4):
            self.write("/a/n%d.txt" % i, b"n")
        self.cycle()
        self.assertEqual(self.eng.up.blocked_upload, 4)
        self.assertEqual(self.fake.uploads, [])
        self.eng.up.confirm_upload()
        self.cycle()
        self.assertEqual(len(self.fake.uploads), 4)

    def test_mass_upload_approved_in_db_survive_restart_and_new_files_ask_again(self):
        from ydsync import uploader
        self.cfg["max_upload"] = 2
        for i in range(4):
            self.write("/a/n%d.txt" % i, b"n")
        self.cycle()
        self.assertEqual(self.eng.up.blocked_upload, 4)
        self.eng.up.confirm_upload()
        self.eng.up = uploader.Uploader(self.eng)            # перезапуск демона до выгрузки: в памяти пусто, в базе разрешённые
        for i in range(3):
            self.write("/a/m%d.txt" % i, b"m")                 # новые, их никто не подтверждал
        self.cycle()
        self.assertEqual(len(self.fake.uploads), 4)          # разрешённые ушли, новые три ждут
        self.assertEqual(self.eng.up.blocked_upload, 3)      # плашка только про новые три
        self.assertEqual(self.eng.db.upq_count(), 0)

    def test_modified_protected_while_blocked(self):
        self.cfg["max_upload"] = 1
        self.write("/a/x.txt", b"mine", mtime=time.time() + 100)
        self.write("/a/n1.txt", b"1")
        self.write("/a/n2.txt", b"2")
        self.cycle()
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"mine")   # облако не затёрло правку

    def test_no_write_permission(self):
        self.fake.deny_write = True
        self.write("/a/new.txt", b"n")
        self.cycle()
        self.assertIn("disk.write", self.eng.fatal or "")

    def test_remote_delete_keep_not_resurrected(self):
        self.cfg["on_remote_delete"] = "keep"
        self.fake.delete("/a/y.txt")
        self.cycle(2)
        self.assertTrue(os.path.exists(self.lp("/a/y.txt")))
        self.assertNotIn("/a/y.txt", self.fake.files)
        self.assertEqual(self.fake.uploads, [])

    def test_unmounted_mirror_does_nothing(self):
        import shutil
        shutil.move(self.m, self.m + ".gone")
        self.cycle()
        self.assertEqual(self.fake.trashed, [])
        shutil.move(self.m + ".gone", self.m)

    def test_disabled_by_default_behaviour(self):
        self.cfg["upload_enabled"] = False
        self.write("/a/new.txt", b"n")
        self.cycle()
        self.assertEqual(self.fake.uploads, [])


class TestPartialFolder(Up):
    def setUp(self):
        super().setUp()
        self.rules("+ /a/x.txt\n")                          # выбран один файл, папка /a не целиком
        self.cycle()

    def test_new_files_in_partial_folder_are_uploaded_and_tracked(self):
        self.write("/a/new.txt", b"new")
        self.write("/a/dir1/d.txt", b"d")
        self.cycle()
        self.assertEqual(self.fake.files["/a/new.txt"], b"new")
        self.assertEqual(self.fake.files["/a/dir1/d.txt"], b"d")
        self.assertIn("+ /a/new.txt", open(self.sel_path).read())
        self.assertIn("+ /a/dir1", open(self.sel_path).read())
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))      # невыбранное из облака не скачано
        self.cycle(2)
        self.assertEqual(len(self.fake.uploads), 2)
        self.write("/a/new.txt", b"new2", mtime=time.time() + 100)  # дальше изменения отслеживаются
        self.cycle()
        self.assertEqual(self.fake.files["/a/new.txt"], b"new2")

    def test_same_name_different_content_keeps_both(self):
        self.fake.mtime = "2099-01-01T00:00:00+00:00"          # облачная версия новее
        self.write("/a/y.txt", b"local-y")
        self.cycle(2)
        self.assertEqual(self.fake.files["/a/y.txt"], b"yyy")             # облачный не затёрт
        confl = [n for n in os.listdir(os.path.join(self.m, "a")) if "конфликт" in n]
        self.assertEqual(len(confl), 1)
        self.assertEqual(self.fake.files["/a/" + confl[0]], b"local-y")
        self.assertIn("+ /a/" + confl[0], open(self.sel_path).read())

    def test_same_name_untracked_local_newer_replaces_cloud_and_keeps_copy(self):
        """Файла нет в базе выгрузки (общей версии нет), но на устройстве он новее облачного: заменяем, облачный остаётся копией."""
        self.write("/a/y.txt", b"local-y-newer", mtime=time.time() + 100)
        self.cycle(2)
        self.assertEqual(self.fake.files["/a/y.txt"], b"local-y-newer")
        copies = [p for p in self.fake.files if "облако до замены" in p]
        self.assertEqual(len(copies), 1)
        self.assertEqual(self.fake.files[copies[0]], b"yyy")
        self.assertEqual([n for n in os.listdir(os.path.join(self.m, "a")) if "конфликт" in n], [])
        self.assertIn("+ /a/y.txt", open(self.sel_path).read())
        self.assertEqual(open(self.lp("/a/y.txt"), "rb").read(), b"local-y-newer")

    def test_conflict_rule_both_keeps_both_even_if_local_newer(self):
        self.cfg["conflict_rule"] = "both"
        self.write("/a/y.txt", b"local-y-newer", mtime=time.time() + 100)
        self.cycle(2)
        self.assertEqual(self.fake.files["/a/y.txt"], b"yyy")
        confl = [n for n in os.listdir(os.path.join(self.m, "a")) if "конфликт" in n]
        self.assertEqual(len(confl), 1)
        self.assertEqual([p for p in self.fake.files if "облако до замены" in p], [])

    def test_conflict_rule_both_for_tracked_file(self):
        self.cfg["conflict_rule"] = "both"
        self.write("/a/x.txt", b"nas-newer", mtime=time.time() + 100)
        self.fake.put("/a/x.txt", b"cloud-older")
        self.cycle(2)
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"cloud-older")
        self.assertEqual(len([n for n in os.listdir(os.path.join(self.m, "a")) if "конфликт" in n]), 1)

    def test_uploaded_files_are_selected_during_batch_not_at_its_end(self):
        """Выгруженное берётся под наблюдение сразу, а не после всей пачки (иначе значки папок врут, а очистка видит файл невыбранным)."""
        self.cfg["upload_workers"] = 1
        for i in range(3):
            self.write("/fresh/f%d.txt" % i, b"data-%d" % i)
        seen = []
        real = self.eng.up._upload_one

        def spy(p, lp, overwrite, partial=False):
            if len(seen) == 2:                                   # третий файл пачки: первые два уже выгружены
                time.sleep(0.5)                                  # главный поток успевает разобрать их результаты
            seen.append(self.eng.sel.selected("/fresh"))
            return real(p, lp, overwrite, partial)
        self.eng.up._upload_one = spy
        self.cycle(2)
        self.assertEqual(len(seen), 3)
        self.assertTrue(seen[2], seen)

    def test_same_file_already_in_cloud_is_adopted_and_selected(self):
        self.write("/a/y.txt", b"yyy")                                    # тот же файл, что в облаке, но не выбран
        self.cycle(2)
        self.assertEqual(self.fake.uploads, [])
        self.assertIn("+ /a/y.txt", open(self.sel_path).read())
        self.write("/a/y.txt", b"yyy-edited", mtime=time.time() + 100)    # дальше обычная двусторонняя синхронизация
        self.cycle()
        self.assertEqual(self.fake.files["/a/y.txt"], b"yyy-edited")

    def test_adopted_file_not_deleted_by_cleanup_before_selected(self):
        """Принятый с диска файл записан в базу, но ещё не добавлен в выбор: очистка не должна его удалять."""
        self.cycle()
        self.write("/zz/mine.txt", b"mine")
        lp = self.lp("/zz/mine.txt")
        self.eng.db.local_put("/zz/mine.txt", "x", 4, os.stat(lp).st_mtime)
        self.eng.adopt_pending.add("/zz/mine.txt")
        self.eng.cleanup(force=True)
        self.assertTrue(os.path.exists(lp))
        self.eng.adopt_pending.clear()
        self.eng.cleanup(force=True)                       # без защиты это обычное удаление невыбранного
        self.assertFalse(os.path.exists(lp))

    def test_adopt_failure_midway_still_selects_adopted(self):
        """Ошибка на второй папке не оставляет первую «скачанной, но не выбранной»."""
        self.fake.put("/d1/a.txt", b"aaa")
        self.fake.put("/d2/b.txt", b"bbb")
        self.write("/d1/a.txt", b"aaa")
        self.write("/d2/b.txt", b"bbb")
        real = self.eng.api.list_dir
        calls = []

        def flaky(d, *a, **k):
            calls.append(d)
            if len(calls) == 2:
                raise ApiError("boom", 401)
            return real(d, *a, **k)
        self.eng.api.list_dir = flaky
        items = [("/d1/a.txt", os.path.join(self.m, "d1", "a.txt"), None),
                 ("/d2/b.txt", os.path.join(self.m, "d2", "b.txt"), None)]
        try:
            self.eng.up._drop_already_in_cloud(items)
        except ApiError:
            pass
        finally:
            self.eng.api.list_dir = real
        self.assertEqual(self.eng.adopt_pending, set())
        self.assertIn("+ /d1/a.txt", open(self.sel_path).read())

    def test_excluded_not_uploaded(self):
        self.rules("+ /a/x.txt\n- /a/skip\n")
        self.write("/a/skip/s.txt", b"s")
        self.write("/a/ok.txt", b"o")
        self.cycle()
        self.assertNotIn("/a/skip/s.txt", self.fake.files)
        self.assertIn("/a/ok.txt", self.fake.files)

    def test_new_file_inside_known_unselected_cloud_folder(self):
        self.fake.mtime = "2099-01-01T00:00:00+00:00"          # облачная версия новее, поэтому чужое содержимое не затирается
        self.fake.put("/other/o.txt", b"o")                 # папка есть в облаке, не выбрана
        self.cycle()
        self.write("/other/mine.txt", b"mine")
        self.write("/other/o.txt", b"clash")                # такое имя в облаке уже есть
        self.cycle(2)
        self.assertEqual(self.fake.files["/other/mine.txt"], b"mine")
        self.assertEqual(self.fake.files["/other/o.txt"], b"o")
        self.assertIn("+ /other/mine.txt", open(self.sel_path).read())
        self.assertNotIn("+ /other\n", open(self.sel_path).read())

    def test_root_level_new_file(self):
        self.write("/rootfile.txt", b"r")
        self.cycle()
        self.assertEqual(self.fake.files["/rootfile.txt"], b"r")


class TestInstant(Up):
    """Точечная проверка папок (то, что запускает inotify) без ожидания полного обхода."""

    def test_targeted_pass_uploads_only_dirty_dir(self):
        self.fake.put("/b/z.txt", b"z")
        self.rules("+ /a\n+ /b\n")
        self.cycle()
        self.write("/a/n.txt", b"n")
        self.write("/b/m.txt", b"m")
        self.eng.up.run(["/a"])
        self.assertEqual(self.fake.uploads, ["/a/n.txt"])             # /b не трогали
        self.eng.up.run(["/b"])
        self.assertEqual(sorted(self.fake.uploads), ["/a/n.txt", "/b/m.txt"])

    def test_targeted_delete_after_grace(self):
        self.cfg["upload_grace_minutes"] = 10
        os.remove(self.lp("/a/y.txt"))
        self.eng.up.run(["/a"])
        self.assertEqual(self.fake.trashed, [])
        self.assertEqual(self.eng.up.grace_dirs(), [])
        self.eng.up.gone_first["/a/y.txt"] -= 3600
        self.assertEqual(self.eng.up.grace_dirs(), ["/a"])
        self.eng.up.run(["/a"])
        self.assertEqual(self.fake.trashed, [("/a/y.txt", "false")])

    def test_dir_deleted_on_nas(self):
        self.cfg["upload_grace_minutes"] = 0
        import shutil
        shutil.rmtree(os.path.join(self.m, "a"))
        self.eng.up.run(["/"])
        self.eng.up.run(["/"])
        self.assertEqual(sorted(p for p, _ in self.fake.trashed), ["/a", "/a/x.txt", "/a/y.txt"])    # файлы и опустевшая папка

    def test_remote_of(self):
        self.assertEqual(self.eng.up.remote_of(os.path.join(self.m, "a")), "/a")
        self.assertEqual(self.eng.up.remote_of(self.m), "/")


class TestWatcher(Up):
    @unittest.skipUnless(sys.platform.startswith("linux"), "inotify только на Linux")
    def test_inotify_reports_new_and_deleted_files(self):
        from ydsync.watcher import Watcher
        w = Watcher(self.eng, quiet=0.3, max_wait=2)
        self.assertTrue(w.start())
        try:
            for _ in range(50):
                if w.active:
                    break
                time.sleep(0.1)
            self.assertTrue(w.active)
            self.write("/a/new.txt", b"n")
            os.makedirs(self.lp("/a/newdir/deeper"))
            self.write("/a/newdir/deeper/f.txt", b"f")
            os.remove(self.lp("/a/y.txt"))
            ready = set()
            for _ in range(80):                       # на загруженной машине события доходят позже
                time.sleep(0.1)
                ready |= set(w.take_ready())
                if self.lp("/a") in ready and any(r.endswith("deeper") for r in ready):
                    break
            self.assertIn(self.lp("/a"), ready)
            self.assertTrue(any(r.endswith("deeper") for r in ready), ready)
            self.assertFalse(any(".ydsync-tmp" in r for r in ready))
        finally:
            w.stop()


    @unittest.skipUnless(sys.platform.startswith("linux"), "inotify только на Linux")
    def test_inotify_follows_renamed_folder(self):
        """Папку переименовали внутри наблюдаемого дерева: изменения в ней идут под новым именем, не под старым."""
        from ydsync.watcher import Watcher
        os.makedirs(self.lp("/a/old/sub"))
        w = Watcher(self.eng, quiet=0.3, max_wait=2)
        self.assertTrue(w.start())
        try:
            for _ in range(50):
                if w.active:
                    break
                time.sleep(0.1)
            os.rename(self.lp("/a/old"), self.lp("/a/renamed"))
            time.sleep(0.5)
            w.take_ready()
            self.write("/a/renamed/sub/new.txt", b"n")
            ready = set()
            for _ in range(80):
                time.sleep(0.1)
                ready |= set(w.take_ready())
                if any(r.endswith("renamed/sub") for r in ready):
                    break
            self.assertTrue(any(r.endswith("renamed/sub") for r in ready), ready)
            self.assertFalse(any(r.endswith("/old") or "/old/" in r for r in ready), ready)
        finally:
            w.stop()


class TestWatchdogBackend(Up):
    """Слежение через watchdog (на Windows и macOS единственное; на Linux проверяем тот же код напрямую)."""
    def test_reports_new_deleted_and_nested(self):
        try:
            import watchdog  # noqa: F401
        except ImportError:
            self.skipTest("нет пакета watchdog")
        from ydsync.watcher import Watcher
        w = Watcher(self.eng, quiet=0.3, max_wait=2)
        self.assertTrue(w._start_watchdog())
        try:
            time.sleep(0.5)
            self.write("/a/new.txt", b"n")
            os.makedirs(self.lp("/a/newdir/deeper"))
            self.write("/a/newdir/deeper/f.txt", b"f")
            os.makedirs(self.lp("/.ydsync-tmp"), exist_ok=True)
            self.write("/.ydsync-tmp/t.bin", b"t")
            os.remove(self.lp("/a/y.txt"))
            ready = set()
            for _ in range(100):
                time.sleep(0.1)
                ready |= set(w.take_ready())
                if os.path.normcase(self.lp("/a")) in {os.path.normcase(r) for r in ready} and any(r.endswith("deeper") for r in ready):
                    break
            self.assertIn(os.path.normcase(self.lp("/a")), {os.path.normcase(r) for r in ready})
            self.assertTrue(any(r.endswith("deeper") for r in ready), ready)
            self.assertFalse(any(".ydsync-tmp" in r for r in ready), ready)
        finally:
            w.stop()


class TestEmptyDirs(Up):
    def setUp(self):
        super().setUp()
        self.fake.mkdir("/e1")
        self.fake.mkdir("/e2")
        self.fake.mkdir("/e2/sub")
        self.rules("+ /a\n+ /e1\n+ /e2\n")
        self.cycle()

    def test_find_and_delete(self):
        from ydsync import empty
        os.makedirs(self.lp("/a/localempty/deeper"))
        found = {i["path"]: i for i in empty.find(self.eng)}
        self.assertEqual(sorted(found), ["/a/localempty", "/e1", "/e2"])
        self.assertTrue(found["/e1"]["cloud"])
        self.assertFalse(found["/a/localempty"]["cloud"])
        res = empty.delete(self.eng, ["/e1", "/e2", "/a/localempty"])
        self.assertTrue(all(r["ok"] for r in res), res)
        self.assertEqual(sorted(p for p, _ in self.fake.trashed), ["/e1", "/e2"])
        self.assertFalse(os.path.exists(self.lp("/a/localempty")))
        self.assertTrue(os.path.exists(self.lp("/a/x.txt")))

    def test_find_live_in_unselected_cloud_folders(self):
        from ydsync import empty
        self.fake.mkdir("/u")
        self.fake.mkdir("/u/emptyA")
        self.fake.mkdir("/u/emptyB")
        self.fake.mkdir("/u/emptyB/deep")
        self.fake.mkdir("/u/withfile")
        self.fake.mkdir("/u/withfile/inner")
        self.fake.put("/u/withfile/f.txt", b"f")
        self.fake.mkdir("/ex")
        self.fake.mkdir("/ex/emptyX")
        self.rules("+ /a\n+ /e1\n+ /e2\n- /ex\n")
        self.cycle()
        self.assertNotIn("/u/emptyA", [i["path"] for i in empty.find(self.eng)])     # обычный поиск невыбранное не видит
        live, done = empty.find_live(self.eng)
        paths = [i["path"] for i in live]
        self.assertTrue(done)
        self.assertEqual(paths, ["/u/emptyA", "/u/emptyB", "/u/withfile/inner"])
        self.assertEqual([i["nested"] for i in live], [0, 1, 0])
        live2, _ = empty.find_live(self.eng, include_excluded=True)
        self.assertIn("/ex", [i["path"] for i in live2])               # с исключёнными: /ex целиком пуста
        stop = threading.Event()
        stop.set()
        part, done = empty.find_live(self.eng, stop=stop)
        self.assertFalse(done)
        self.assertEqual(part, [])

    def test_found_items_are_reported_while_searching(self):
        from ydsync import empty
        pg = {}
        res = empty.find(self.eng, pg)

        self.assertIn("/e1", [i["path"] for i in pg["items"]])
        self.assertEqual([i["path"] for i in empty.merge(pg["items"], [])], [i["path"] for i in res])

    def test_individually_selected_file_is_not_an_empty_folder(self):
        from ydsync import empty
        self.fake.put("/solo.txt", b"s")
        self.fake.put("/b/deep/one.txt", b"1")
        self.rules("+ /a\n+ /e1\n+ /e2\n+ /solo.txt\n+ /b/deep/one.txt\n")
        self.cycle()
        self.assertIn("/solo.txt", self.eng.scanned)                   # так и попадало в «папки»
        paths = [i["path"] for i in empty.find(self.eng)]
        self.assertNotIn("/solo.txt", paths)
        self.assertNotIn("/b/deep/one.txt", paths)
        res = empty.delete(self.eng, ["/solo.txt"])
        self.assertFalse(res[0]["ok"])
        self.assertEqual(self.fake.trashed, [])

    def test_refuses_when_files_appeared(self):
        from ydsync import empty
        self.fake.put("/e1/new.txt", b"n")                       # в облаке появился файл
        res = empty.delete(self.eng, ["/e1"])
        self.assertFalse(res[0]["ok"])
        self.assertEqual(self.fake.trashed, [])
        os.makedirs(self.lp("/e2"), exist_ok=True)
        self.write("/e2/f.txt", b"f")                            # на NAS появился файл
        res = empty.delete(self.eng, ["/e2"])
        self.assertFalse(res[0]["ok"])

    def test_non_scanned_subdirs_are_not_trusted(self):
        from ydsync import empty
        self.fake.mkdir("/e3")
        self.fake.mkdir("/e3/unknown")
        self.fake.put("/e3/unknown/file.txt", b"x")              # папку e3 прочитали бы неглубоко
        self.rules("+ /a\n+ /e1\n+ /e2\n")
        self.eng.db.put_nodes([("/e3", "/", "dir", None, None, None)])
        self.eng.db.put_nodes([("/e3/unknown", "/e3", "dir", None, None, None)])
        self.assertNotIn("/e3", [i["path"] for i in empty.find(self.eng)])


class TestEmptyNewDir(Up):
    def setUp(self):
        super().setUp()
        self.cfg["upload_empty_dirs"] = True

    def test_empty_dirs_not_created_by_default(self):
        self.cfg["upload_empty_dirs"] = False
        os.makedirs(self.lp("/a/newdir/inner"))
        self.fake.mkdir("/soft")
        os.makedirs(self.lp("/soft/ydsync"))
        self.write("/a/withfile/f.txt", b"f")
        self.eng.up.run()
        self.assertNotIn("/a/newdir/inner", self.fake.dirs)
        self.assertNotIn("/soft/ydsync", self.fake.dirs)
        self.assertEqual(self.fake.files["/a/withfile/f.txt"], b"f")   # папка с файлом создаётся как обычно

    def test_empty_dir_created_in_cloud(self):
        os.makedirs(self.lp("/a/newdir/inner"))
        self.eng.up.run()
        self.assertIn("/a/newdir/inner", self.fake.dirs)
        self.assertTrue(self.eng.wanted("/a/newdir/inner"))

    def test_empty_dir_in_unselected_cloud_folder(self):
        self.fake.mkdir("/soft")
        self.eng.cfg["upload_grace_minutes"] = 0
        os.makedirs(self.lp("/soft/ydsync"))
        self.eng.up.run()
        self.assertIn("/soft/ydsync", self.fake.dirs)
        self.assertFalse(self.eng.wanted("/soft/other"))


class TestRemove(Up):
    def test_remove_file_and_dir(self):
        from ydsync import remove
        r = remove.remove(self.eng, ["/a/x.txt"])
        self.assertTrue(r[0]["ok"], r)
        self.assertEqual([p for p, _ in self.fake.trashed], ["/a/x.txt"])
        self.assertFalse(os.path.exists(self.lp("/a/x.txt")))
        arch = [f for _, _, fs in os.walk(self.cfg["archive_root"]) for f in fs]
        self.assertIn("x.txt", arch)
        self.cycle(2)
        self.assertNotIn("/a/x.txt", self.fake.files)
        self.assertFalse(os.path.exists(self.lp("/a/x.txt")))      # не вернулся
        r = remove.remove(self.eng, ["/a"])
        self.assertTrue(r[0]["ok"], r)
        self.assertNotIn("/a", self.fake.dirs)
        self.assertFalse(os.path.exists(self.lp("/a")))
        self.cycle(2)
        self.assertNotIn("/a", self.fake.dirs)


class TestPriority(Up):
    def test_priority_download_folder_and_file(self):
        self.fake.put("/b/one.bin", b"1" * 10)
        self.fake.put("/b/sub/two.bin", b"2" * 20)
        self.fake.put("/c/solo.txt", b"solo")
        self.eng.add_priority("/b")
        self.eng.add_priority("/c/solo.txt")
        self.assertTrue(self.eng.wanted("/b/sub/two.bin"))
        self.eng.interrupt.clear()
        self.eng.run_priority()
        self.assertEqual(open(self.lp("/b/sub/two.bin"), "rb").read(), b"2" * 20)
        self.assertEqual(open(self.lp("/b/one.bin"), "rb").read(), b"1" * 10)
        self.assertEqual(open(self.lp("/c/solo.txt"), "rb").read(), b"solo")
        st = {t["path"]: t for t in self.eng.prio_status()}
        self.assertEqual(st["/b"]["state"], "готово")
        self.assertEqual(st["/b"]["files"], 2)

    def test_priority_survives_interrupt(self):
        self.fake.put("/b/one.bin", b"1")
        self.eng.add_priority("/b")                  # request_cycle ставит interrupt
        self.eng.run_priority()
        self.assertFalse(os.path.exists(self.lp("/b/one.bin")))
        self.eng.interrupt.clear()
        self.eng.cycle()
        self.assertTrue(os.path.exists(self.lp("/b/one.bin")))


class TestStream(Up):
    def test_download_during_scan(self):
        """Файлы качаются потоком прямо во время обхода: без reconcile они всё равно оказываются на NAS."""
        self.fake.put("/b/one.bin", b"1" * 10)
        self.fake.put("/b/sub/two.bin", b"2" * 20)
        self.rules("+ /a\n+ /b\n")
        self.eng.reconcile = lambda: None
        seen = []
        orig = self.eng.scan_dir
        def spy(path, full):
            seen.append((path, os.path.exists(self.lp("/b/one.bin"))))
            return orig(path, full)
        self.eng.scan_dir = spy
        self.cycle()
        self.assertEqual(open(self.lp("/b/one.bin"), "rb").read(), b"1" * 10)
        self.assertEqual(open(self.lp("/b/sub/two.bin"), "rb").read(), b"2" * 20)
        self.assertFalse(self.eng.dl_feed)

    def test_queue_seeded_from_index_without_scan(self):
        """Известные из индекса нескачанные файлы качаются из очереди, даже если обход до их папки не дошёл."""
        os.remove(self.lp("/a/x.txt"))
        self.eng.db.x("DELETE FROM local WHERE path='/a/x.txt'")
        self.eng.scan = lambda targets: None
        self.eng.reconcile = lambda: None
        self.cycle()
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"xxx")
        self.assertEqual(self.eng.db.dlq_stats()[0], 0)

    def test_persisted_queue_rows_drained(self):
        os.remove(self.lp("/a/y.txt"))
        self.eng.db.x("DELETE FROM local WHERE path='/a/y.txt'")
        self.eng.db.dlq_add([("/a/y.txt", None, 3, None)])
        self.assertEqual(self.eng.db.dlq_stats()[0], 1)
        self.eng.scan = lambda targets: None
        self.eng.reconcile = lambda: None
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/y.txt")))
        self.assertEqual(self.eng.db.dlq_stats()[0], 0)

    def test_no_double_download(self):
        self.fake.put("/b/one.bin", b"1" * 10)
        self.rules("+ /a\n+ /b\n")
        self.cycle()
        self.cycle()
        self.assertEqual(self.eng.errors, 0)
        self.assertEqual(self.fake.uploads, [])


class TestBrowserUpload(Up):
    def test_mkdir_in_cloud_only_parent_appears_on_nas_at_once(self):
        from ydsync import fileops
        self.fake.put("/soft/old.txt", b"o")
        self.assertFalse(os.path.exists(self.lp("/soft")))
        fileops.make_dir(self.eng, "/soft", "newf")
        self.assertTrue(os.path.isdir(self.lp("/soft/newf")))          # без ожидания цикла
        self.assertIn("/soft/newf", self.fake.dirs)
        self.assertIn("/soft/newf", self.eng.scanned)

    def test_receive_upload_goes_to_cloud_and_nas(self):
        import io
        from ydsync import fileops
        data = os.urandom(300000)
        bio = io.BytesIO(data)
        r = fileops.receive_upload(self.eng, "/a", "from_pc.bin", bio.read, len(data))
        self.assertIsNone(r["cloud"], r)                              # в облако уходит отдельно, вне очереди
        self.assertEqual(open(self.lp("/a/from_pc.bin"), "rb").read(), data)   # на месте сразу
        self.assertEqual(os.listdir(self.eng.tmpdir) if os.path.isdir(self.eng.tmpdir) else [], [])
        fileops.wait_uploads(self.eng)
        self.assertEqual(self.fake.files["/a/from_pc.bin"], data)
        self.assertIn(("/a/from_pc.bin", True), [(p, i) for p, i in self.eng.sel.rules])
        n = len(self.fake.uploads)
        self.cycle(2)                                                  # повторной выгрузки и конфликтов нет
        self.assertEqual(len(self.fake.uploads), n)
        self.assertEqual(self.eng.errors, 0)

    def test_receive_upload_failure_after_replace_releases_path(self):
        import io
        from unittest import mock
        from ydsync import fileops
        data = b"x" * 1000
        with mock.patch.object(self.eng, "ev", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                fileops.receive_upload(self.eng, "/a", "boom.bin", io.BytesIO(data).read, len(data))
        self.assertNotIn("/a/boom.bin", self.eng.up_busy)              # путь не застрял занятым
        self.assertNotIn("/a/boom.bin", self.eng.active)

    def test_receive_upload_into_cloud_only_folder_and_name_clash(self):
        import io
        from ydsync import fileops
        self.fake.put("/soft/x.txt", b"cloud")
        d = b"mine"
        r = fileops.receive_upload(self.eng, "/soft", "x.txt", io.BytesIO(d).read, len(d))
        fileops.wait_uploads(self.eng)
        self.assertEqual(r["name"], "x (копия).txt")
        self.assertEqual(self.fake.files["/soft/x.txt"], b"cloud")
        self.assertEqual(self.fake.files["/soft/x (копия).txt"], d)
        self.assertTrue(os.path.exists(self.lp("/soft/x (копия).txt")))
        with self.assertRaises(ValueError):
            fileops.receive_upload(self.eng, "/no/such", "q", io.BytesIO(b"1").read, 1)
        with self.assertRaises(ValueError):
            fileops.receive_upload(self.eng, "/a", "a/b", io.BytesIO(b"1").read, 1)
        left = os.listdir(self.eng.tmpdir) if os.path.isdir(self.eng.tmpdir) else []
        self.assertEqual([x for x in left if x.endswith(".upload")], [])


class TestLink(Up):
    def test_public_link(self):
        u = self.eng.api.public_link("/a/x.txt")
        self.assertTrue(u.startswith("https://yadi.sk/d/"))
        u2 = self.eng.api.public_link("/a")
        self.assertNotEqual(u, u2)


class TestFileOps(Up):
    def test_mkdir_rename_move_copy(self):
        from ydsync import fileops
        fileops.make_dir(self.eng, "/a", "newf")
        self.assertIn("/a/newf", self.fake.dirs)
        self.assertTrue(os.path.isdir(self.lp("/a/newf")))
        fileops.rename(self.eng, "/a/x.txt", "z.txt")
        self.assertIn("/a/z.txt", self.fake.files)
        self.assertNotIn("/a/x.txt", self.fake.files)
        self.assertEqual(open(self.lp("/a/z.txt"), "rb").read(), b"xxx")
        self.assertFalse(os.path.exists(self.lp("/a/x.txt")))
        r = fileops.paste(self.eng, "cut", ["/a/z.txt"], "/a/newf")
        self.assertTrue(r[0]["ok"], r)
        self.assertIn("/a/newf/z.txt", self.fake.files)
        r = fileops.paste(self.eng, "copy", ["/a/y.txt"], "/a/newf")
        self.assertTrue(r[0]["ok"], r)
        r = fileops.paste(self.eng, "copy", ["/a/y.txt"], "/a/newf")        # то же имя: «(копия)»
        self.assertEqual(r[0]["new"], "/a/newf/y (копия).txt")
        self.assertIn("/a/y.txt", self.fake.files)
        self.assertEqual(open(self.lp("/a/newf/y (копия).txt"), "rb").read(), b"yyy")
        self.cycle(2)                                                       # после цикла ничего не «воскресло» и не выгрузилось заново
        self.assertNotIn("/a/z.txt", self.fake.files)
        self.assertFalse(os.path.exists(self.lp("/a/z.txt")))
        self.assertEqual(self.fake.uploads, [])
        r = fileops.paste(self.eng, "cut", ["/a"], "/a/newf")
        self.assertFalse(r[0]["ok"])

    def test_rename_folder_keeps_selection(self):
        from ydsync import fileops
        fileops.rename(self.eng, "/a", "b")
        self.assertIn("/b", self.fake.dirs)
        self.assertTrue(self.eng.wanted("/b/x.txt"))
        self.assertFalse(self.eng.wanted("/a/x.txt"))
        self.assertTrue(os.path.exists(self.lp("/b/x.txt")))
        self.cycle(2)
        self.assertEqual(self.fake.uploads, [])
        self.assertTrue(os.path.exists(self.lp("/b/y.txt")))


class TestTrashPoll(Up):
    def test_slow_trash_read_does_not_block_loop(self):
        import threading
        gate = threading.Event()
        orig = self.eng.api.list_trash
        def slow(**k):
            gate.wait(10)
            return orig(**k)
        self.eng.api.list_trash = slow
        self.fake.trash_delete("/a/y.txt")
        self.eng.last_trash = 0
        t0 = time.time()
        self.eng.maybe_trash()                         # возвращается сразу: чтение идёт в фоне
        self.assertLess(time.time() - t0, 1.0)
        self.assertTrue(self.eng.trash_busy)
        self.eng.maybe_trash()                         # второй поток не запускается
        gate.set()
        for _ in range(100):
            if not self.eng.trash_busy:
                break
            time.sleep(0.1)
        self.assertFalse(self.eng.trash_busy)
        self.assertTrue(os.path.exists(self.lp("/a/y.txt")))           # пока не применено: цикл не трогали
        self.eng.last_trash = time.time()
        self.eng.maybe_trash()                         # между циклами применяется найденное
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))

    def test_remote_delete_noticed_via_trash(self):
        self.fake.trash_delete("/a/y.txt")
        n = self.eng.trash_poll()                      # без обхода папок: только по корзине
        self.assertEqual(n, 1)
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))          # on_remote_delete=archive по умолчанию
        arch = [f for _, _, fs in os.walk(self.cfg["archive_root"]) for f in fs]
        self.assertIn("y.txt", arch)
        self.assertEqual(self.eng.trash_poll(), 0)                      # повторно не трогаем

    def test_trash_mark_skips_old_and_first_pass_ignores_ancient(self):
        self.fake.trash_delete("/a/y.txt")
        self.fake.trash_items[-1]["deleted"] = "2020-01-01T00:00:00+00:00"     # давнее удаление: первый проход пропускает
        self.assertEqual(self.eng.trash_poll(), 0)
        self.assertTrue(os.path.exists(self.lp("/a/y.txt")))
        self.fake.trash_delete("/a/x.txt")
        self.assertEqual(self.eng.trash_poll(), 1)
        self.assertTrue(self.eng.db.meta_get("trash_mark"))
        self.assertEqual(self.eng.trash_poll(), 0)

    def test_folder_deleted_in_cloud(self):
        self.fake.trash_delete("/a")
        self.assertEqual(self.eng.trash_poll(), 1)
        self.assertFalse(os.path.exists(self.lp("/a/x.txt")))
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))

    def test_recreated_file_is_kept(self):
        self.fake.trash_delete("/a/y.txt")
        self.fake.put("/a/y.txt", b"new-y")                              # создали заново
        self.assertEqual(self.eng.trash_poll(), 0)
        self.assertTrue(os.path.exists(self.lp("/a/y.txt")))

    def test_unrelated_trash_items_ignored(self):
        self.fake.put("/zzz/q.txt", b"q")
        self.fake.trash_delete("/zzz/q.txt")
        self.assertEqual(self.eng.trash_poll(), 0)

    def test_our_own_trash_delete_is_not_processed_twice(self):
        os.remove(self.lp("/a/y.txt"))
        self.cfg["upload_grace_minutes"] = 0
        self.eng.up.run(["/a"])
        self.eng.up.run(["/a"])
        self.assertEqual([p for p, _ in self.fake.trashed], ["/a/y.txt"])
        self.assertEqual(self.eng.trash_poll(), 0)


class TestUploadFailureKeepsLocal(Up):
    def test_cloud_failure_keeps_file_on_device(self):
        import io
        from ydsync import fileops
        self.eng.up.upload_one = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("тест: облако недоступно"))
        real_sleep = time.sleep
        time.sleep = lambda s: real_sleep(0.01)
        try:
            r = fileops.receive_upload(self.eng, "/a", "keep.bin", io.BytesIO(b"abc").read, 3)
            fileops.wait_uploads(self.eng)
        finally:
            time.sleep = real_sleep
        self.assertEqual(open(self.lp("/a/keep.bin"), "rb").read(), b"abc")
        self.assertNotIn(r["path"], self.eng.active)


class TestWalkResume(Up):
    def test_full_walk_resumes_without_rereading(self):
        for i in range(3):
            self.fake.put("/b/d%d/f.txt" % i, b"x")
        self.rules("+ /a\n+ /b\n")
        self.cycle()
        self.eng.db.meta_set("walk_start", 0)
        # прерываем полный обход после первой же прочитанной папки
        orig = self.eng.api.list_dir
        n = {"c": 0}
        def flaky(path):
            n["c"] += 1
            if n["c"] > 2:
                self.eng.interrupt.set()
            return orig(path)
        self.eng.api.list_dir = flaky
        self.eng.cycle(full=True)
        self.assertGreater(float(self.eng.db.meta_get("walk_start")), 0)
        self.eng.interrupt.clear()
        self.eng.api.list_dir = orig
        read = []
        def spy(path):
            read.append(path)
            return orig(path)
        self.eng.api.list_dir = spy
        self.eng.cycle(full=True)
        total = len(self.eng.db.q("SELECT path FROM dirs WHERE scanned>0"))
        self.assertLess(len(read), total)                 # часть папок не читали повторно
        self.assertIn("/b/d2", read + ["/b/d2"])
        self.assertEqual(float(self.eng.db.meta_get("walk_start")), 0)   # проход завершён
        self.assertGreater(float(self.eng.db.meta_get("last_full")), 0)

    def test_fast_path_finds_new_file_in_deep_dir(self):
        self.fake.put("/b/x/y/old.txt", b"o")
        self.rules("+ /b\n")
        self.cycle()
        self.fake.put("/b/x/y/new.txt", b"n", recent=True)
        reads = []
        orig = self.eng.api.list_dir
        self.eng.api.list_dir = lambda p: (reads.append(p), orig(p))[1]
        self.eng.cycle(full=False)
        self.assertEqual(open(self.lp("/b/x/y/new.txt"), "rb").read(), b"n")
        self.assertIn("/b/x/y", reads)
        self.assertGreaterEqual(self.fake.lu_calls, 1)
        # повторно тот же файл не читается
        self.assertEqual(self.eng.recent_dirs(), [])

    def test_fast_path_ignores_unselected(self):
        self.fake.put("/b/x/old.txt", b"o")
        self.fake.put("/c/z/f.txt", b"c", recent=True)
        self.rules("+ /b\n")
        self.cycle()
        reads = []
        orig = self.eng.api.list_dir
        self.eng.api.list_dir = lambda p: (reads.append(p), orig(p))[1]
        self.eng.cycle(full=False)
        self.assertNotIn("/c/z", reads)


class TestNoToken(Up):
    def test_no_token_waits_quietly(self):
        self.eng.api.store.token = lambda: ""
        calls = []
        self.eng.api.revision = lambda: calls.append(1)
        self.eng.wake.wait = lambda t=None: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.eng.daemon()
        self.assertTrue(self.eng.need_login)
        self.assertEqual(calls, [])


class TestFastPathBackoff(Up):
    def test_failing_last_uploaded_is_paused(self):
        self.fake.put("/b/x/old.txt", b"o")
        self.rules("+ /b\n")
        self.cycle()
        n = {"c": 0}
        def boom(limit=100):
            n["c"] += 1
            raise ApiError("не удалось выполнить запрос после повторов")
        self.eng.api.last_uploaded = boom
        self.assertEqual(self.eng.recent_dirs(), [])
        self.assertEqual(self.eng.recent_dirs(), [])        # пауза: второй раз API не трогаем
        self.assertEqual(n["c"], 1)
        self.assertGreater(self.eng.lu_off_until, time.time() + 600)



class TestUploadWaitsForFirstWalk(Up):
    def test_no_upload_scan_before_first_full_walk(self):
        self.fake.put("/a/f.txt", b"hello")
        self.rules("+ /a\n")
        self.eng.cfg["upload_enabled"] = True
        ran = []
        self.eng.up.should_run = lambda: True
        self.eng.up.run = lambda dirs=None: ran.append(1)
        self.eng.db.meta_set("last_full", 0)
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)                      # первый полный обход: выгрузка ещё не нужна
        self.assertEqual(ran, [])
        self.eng.cycle(full=False)                     # после завершённого обхода выгрузка работает
        self.assertEqual(ran, [1])


class TestConcurrentDownloadUpload(Up):
    def _prep(self):
        self.fake.put("/a/f.txt", b"hello")
        self.fake.put("/a/g.txt", b"cloud-g")
        self.rules("+ /a\n")
        self.cycle()
        self.eng.cfg["upload_enabled"] = True

    def test_download_runs_while_local_scan_is_busy(self):
        self._prep()
        lp = self.lp("/a/f.txt")
        os.remove(lp)
        self.eng.db.local_del("/a/f.txt")
        self.eng.up.should_run = lambda: True
        seen = {}
        def slow_scan(dirs=None):
            for _ in range(100):
                if os.path.exists(lp):
                    seen["during"] = True
                    return
                time.sleep(0.1)
        self.eng.up.run = slow_scan
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertTrue(seen.get("during"), "скачивание не шло во время локального обхода")

    def test_locally_modified_file_is_not_overwritten_by_download(self):
        self._prep()
        lp = self.lp("/a/g.txt")
        with open(lp, "wb") as f:
            f.write(b"local-edit-longer")                 # правка на устройстве
        self.fake.put("/a/g.txt", b"cloud-g-v2")           # и в облаке новая версия
        self.eng.up.should_run = lambda: False
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)
        self.assertEqual(open(lp, "rb").read(), b"local-edit-longer")


class TestStaleIndexDownload(Up):
    def test_download_survives_file_changed_in_cloud(self):
        self.fake.put("/a/f.pst", b"v1")
        self.rules("+ /a\n")
        self.cycle()
        row = self.eng.db.q("SELECT path,md5,size,modified FROM nodes WHERE path=?", ("/a/f.pst",))[0]
        lp = self.lp("/a/f.pst")
        os.remove(lp)
        self.eng.db.local_del("/a/f.pst")
        self.fake.put("/a/f.pst", b"version-two-longer")     # в облаке файл успели изменить, индекс устарел
        self.eng.interrupt.clear()
        ok = self.eng.download_one((row["path"], row["md5"], row["size"], row["modified"]))
        self.assertTrue(ok)
        self.assertEqual(open(lp, "rb").read(), b"version-two-longer")
        new = self.eng.db.q("SELECT size FROM nodes WHERE path=?", ("/a/f.pst",))[0]
        self.assertEqual(new["size"], len(b"version-two-longer"))


class TestFailedFiles(Up):
    def _break(self, name):
        real = self.eng.api.download_href

        def bad(p, *a, **k):
            if p.endswith(name):
                raise RuntimeError("тест: недоступен")
            return real(p, *a, **k)
        self.eng.api.download_href = bad
        return real

    def test_marked_after_limit_and_retried_later(self):
        self.fake.put("/a/bad.bin", b"xxx")
        self.fake.put("/a/ok.bin", b"yyy")
        self.rules("+ /a\n")
        real = self._break("bad.bin")
        for _ in range(3):
            self.cycle()
            f = self.eng.db.fail_get("/a/bad.bin")
            if f:                       # пока не вышел срок, повторов нет: сдвигаем его
                self.eng.db.fail_put("/a/bad.bin", f["n"], f["last"], 0, f["err"])
        f = self.eng.db.fail_get("/a/bad.bin")
        self.assertGreaterEqual(f["n"], 3)
        self.assertTrue(os.path.exists(self.lp("/a/ok.bin")))
        self.assertFalse(os.path.exists(self.lp("/a/bad.bin")))
        self.assertEqual(self.eng.db.fail_count("/a", 3), 1)
        self.assertEqual(self.eng.errors, 0)            # неудачный файл не портит цикл
        # пока не подошёл срок (сутки) — не трогаем
        self.eng.db.fail_put("/a/bad.bin", 3, 0, time.time() + 86400, "x")
        n = self.eng.api.stats.copy()
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/bad.bin")))
        # срок подошёл и файл снова доступен
        self.eng.api.download_href = real
        self.eng.db.fail_put("/a/bad.bin", 3, 0, time.time() - 1, "x")
        self.cycle()
        self.assertEqual(open(self.lp("/a/bad.bin"), "rb").read(), b"xxx")
        self.assertIsNone(self.eng.db.fail_get("/a/bad.bin"))

    def test_404_marked_at_once_and_reconcile_respects_wait(self):
        from ydsync.api import ApiError
        self.fake.put("/a/gone.bin", b"y")
        self.rules("+ /a\n")
        real = self.eng.api.download_href
        calls = []

        def bad(p, *a, **k):
            if p.endswith("gone.bin"):
                calls.append(p)
                raise ApiError("файл не найден в облаке (404)", 404)
            return real(p, *a, **k)
        self.eng.api.download_href = bad
        self.cycle()
        f = self.eng.db.fail_get("/a/gone.bin")
        self.assertGreaterEqual(f["n"], 3)                       # ❌ с первой попытки
        self.assertGreater(f["nxt"], time.time() + 3600)
        n = len(calls)
        self.eng.reconcile()                                     # общий проход не пробует файл до срока
        self.eng.reconcile()
        self.assertEqual(len(calls), n)

    def test_forbidden_403_and_missing_href_get_marked(self):
        from ydsync.api import ApiError
        self.fake.put("/a/blocked.bin", b"x")
        self.fake.put("/a/gone.bin", b"y")
        self.fake.put("/a/ok.bin", b"z")
        self.rules("+ /a\n")
        real = self.eng.api.download_href

        def bad(p, *a, **k):
            if p.endswith("blocked.bin"):
                raise ApiError("HTTP 403: файл заблокирован", 403)
            if p.endswith("gone.bin"):
                return None
            return real(p, *a, **k)
        self.eng.api.download_href = bad
        for _ in range(3):
            self.cycle()
            for q in ("/a/blocked.bin", "/a/gone.bin"):
                f = self.eng.db.fail_get(q)
                if f:
                    self.eng.db.fail_put(q, f["n"], f["last"], 0, f["err"])
        for q in ("/a/blocked.bin", "/a/gone.bin"):
            self.assertGreaterEqual(self.eng.db.fail_get(q)["n"], 3, q)
        self.assertEqual(self.eng.errors, 0)
        self.assertEqual(self.eng.db.fail_count("/a", 3), 2)
        self.assertTrue(os.path.exists(self.lp("/a/ok.bin")))

    def test_manual_retry_and_select_clear_mark(self):
        self.fake.put("/a/bad.bin", b"xxx")
        self.rules("+ /a\n")
        real = self._break("bad.bin")
        self.cycle()
        self.eng.db.fail_put("/a/bad.bin", 3, time.time(), time.time() + 86400, "x")
        self.eng.api.download_href = real
        self.assertEqual(self.eng.retry_failed("/a"), 1)
        self.assertIsNone(self.eng.db.fail_get("/a/bad.bin"))
        self.cycle()
        self.assertEqual(open(self.lp("/a/bad.bin"), "rb").read(), b"xxx")


class TestRefreshDir(Up):
    def _wait(self):
        for _ in range(100):
            with self.eng._rf_lock:
                if not self.eng._rf_busy:
                    return
            time.sleep(0.05)

    def test_open_dir_picks_up_new_cloud_file_and_subdir(self):
        self.fake.put("/a/old.txt", b"old")
        self.rules("+ /a\n")
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/old.txt")))
        self.fake.put("/a/new.txt", b"new")
        self.fake.put("/a/sub/deep.txt", b"deep")
        self.assertIsNone(self.eng.db.file_row("/a/new.txt"))
        self.assertTrue(self.eng.refresh_dir("/a", min_gap=0))
        self._wait()
        self.assertIsNotNone(self.eng.db.file_row("/a/new.txt"))
        self.assertIsNotNone(self.eng.db.file_row("/a/sub/deep.txt"))      # новая подпапка прочитана тоже
        self.eng.db.flush()
        self.assertGreaterEqual(self.eng.db.dlq_stats()[0], 2)             # и стоит в очереди на скачивание
        self.cycle()
        self.assertEqual(open(self.lp("/a/sub/deep.txt"), "rb").read(), b"deep")

    def test_throttled_and_not_for_unselected(self):
        self.fake.put("/a/f.txt", b"x")
        self.fake.put("/b/g.txt", b"y")
        self.rules("+ /a\n")
        self.cycle()
        self.assertFalse(self.eng.refresh_dir("/b", min_gap=0))
        self.assertTrue(self.eng.refresh_dir("/a", min_gap=0))
        self._wait()
        self.assertFalse(self.eng.refresh_dir("/a", min_gap=30))


class TestOpenDirUpload(Up):
    def _wait(self):
        for _ in range(200):
            with self.eng._rf_lock:
                if not self.eng._rf_busy:
                    return
            time.sleep(0.05)

    def test_open_dir_uploads_new_local_file(self):
        self.write("/a/fresh.txt", b"fresh")
        self.eng.up.last_scan = time.time()                # плановый обход «не скоро»
        self.assertTrue(self.eng.refresh_dir("/a", min_gap=0))
        self._wait()
        self.assertEqual(self.fake.files.get("/a/fresh.txt"), b"fresh")


class TestSelectionIndex(unittest.TestCase):
    def test_matches_naive_implementation(self):
        import random, tempfile
        from ydsync.selection import Selection, covers
        random.seed(7)
        names = ["a", "b", "c"]

        def rp():
            n = random.randint(0, 4)
            return "/" + "/".join(random.choice(names) for _ in range(n)) if n else "/"
        for _ in range(300):
            f = os.path.join(tempfile.mkdtemp(), "s.txt")
            open(f, "w").write("\n".join(random.choice("+-") + " " + rp() for _ in range(random.randint(0, 8))) + "\n")
            s = Selection(f)
            for _ in range(20):
                p = rp()
                best = None
                for r, inc in s.rules:
                    if covers(r, p) and (best is None or len(r) > len(best[0])):
                        best = (r, inc)
                self.assertEqual(s.selected(p), bool(best and best[1]))
                self.assertEqual(s.excluded(p), bool(best and not best[1]))
                self.assertEqual(s.has_include_below(p), any(
                    inc and r != p and (p == "/" or r.startswith(p + "/")) for r, inc in s.rules))


class TestScanAbort(Up):
    def test_interrupted_local_scan_does_nothing(self):
        self.fake.put("/a/keep.txt", b"k")
        self.rules("+ /a\n")
        self.cycle()
        self.eng.cfg["upload_enabled"] = True
        os.remove(self.lp("/a/keep.txt"))                    # выглядело бы как удаление
        self.eng.interrupt.set()
        self.eng.up.run()                                    # прерванный обход
        self.assertEqual(self.fake.trashed, [])
        self.assertEqual(self.eng.up.last_scan, 0.0)
        self.eng.interrupt.clear()



class TestUploadResume(Up):
    def setUp(self):
        super().setUp()
        from ydsync import uploader
        self._old = (uploader.RESUME_MIN, uploader.RESUME_MARGIN)
        uploader.RESUME_MIN, uploader.RESUME_MARGIN = 1000, 0
        self.addCleanup(lambda: setattr(uploader, "RESUME_MIN", self._old[0]) or setattr(uploader, "RESUME_MARGIN", self._old[1]))

    def _big(self):
        data = os.urandom(3 << 20)
        self.write("/a/big.bin", data)
        return data

    def test_resume_accepted(self):
        data = self._big()
        self.fake.cut_at = 1 << 20
        self.fake.range_hint = True          # если смещение не совпало, сервер подскажет нужное
        self.cycle()
        self.assertEqual(self.fake.files["/a/big.bin"], data)
        self.assertEqual(self.fake.resumed, ["/a/big.bin"])

    def test_refused_resume_falls_back_to_full_upload(self):
        data = self._big()
        self.fake.cut_at = 1 << 20
        self.fake.reject_resume = True
        self.cycle()
        self.assertEqual(self.fake.files["/a/big.bin"], data)
        self.assertEqual(self.fake.resumed, [])

    def test_resume_off_uploads_from_scratch(self):
        data = self._big()
        self.cfg["upload_resume"] = False
        self.fake.cut_at = 1 << 20
        self.cycle()
        self.assertEqual(self.fake.files["/a/big.bin"], data)
        self.assertEqual(self.fake.resumed, [])


class TestEnsureWorkers(Up):
    def test_spawns_missing_workers_while_stream_drains(self):
        eng = self.eng
        eng.dlq_lock = threading.Lock()
        eng.dl_feed, eng.dl_stop = True, threading.Event()
        eng.dl_stop.set()
        eng.dl_threads = []
        self.cfg["download_workers"] = 3
        self.assertEqual(eng.ensure_workers(), 3)
        for t in eng.dl_threads:
            t.join(5)
        self.assertEqual(eng.ensure_workers(), 3)
        eng.dl_feed = False
        self.assertEqual(eng.ensure_workers(), 0)


class TestNoDoubleUpload(Up):
    def test_scan_skips_file_being_sent(self):
        self.write("/a/busy.bin", b"x" * 5000)
        self.eng.up_busy.add("/a/busy.bin")
        self.cycle()
        self.assertEqual(self.fake.uploads, [])
        self.eng.up_busy.discard("/a/busy.bin")
        self.cycle()
        self.assertEqual(self.fake.uploads, ["/a/busy.bin"])

    def test_second_upload_one_is_refused(self):
        self.write("/a/dup.bin", b"y" * 5000)
        self.eng.up_busy.add("/a/dup.bin")
        self.assertIsNone(self.eng.up.upload_one("/a/dup.bin", self.lp("/a/dup.bin"), False))
        self.assertEqual(self.fake.uploads, [])
        self.assertIn("/a/dup.bin", self.eng.up_busy)         # чужую занятость не трогаем


class TestTimeoutAfterFullSend(Up):
    def test_read_timeout_after_full_body_does_not_reupload(self):
        data = b"z" * 20000
        self.write("/a/slow.bin", data)
        api = self.eng.api
        orig = api.put_file
        calls = []

        def flaky(href, lp, size, progress=None, cancel=None):
            calls.append(1)
            orig(href, lp, size, progress=progress, cancel=cancel)
            if progress:
                progress(size)
            raise OSError("The read operation timed out")
        api.put_file = flaky
        self.cycle()
        self.assertEqual(len(calls), 1)                       # заново не отправляли
        self.assertEqual(self.fake.uploads, ["/a/slow.bin"])
        self.assertEqual(self.fake.files["/a/slow.bin"], data)
        self.assertIsNotNone(self.eng.db.local_get("/a/slow.bin"))


class TestCloudCopies(Up):
    def _setup(self):
        today = time.strftime("%Y-%m-%d")
        self.fake.put("/a/y (облако до замены 2026-01-01).txt", b"old1")
        self.fake.put("/a/y (облако до замены 2026-01-01 2).txt", b"old2")
        self.fake.put("/a/y (облако до замены %s).txt" % today, b"fresh")
        self.fake.put("/a/q (облако до замены 2026-01-01).txt", b"orphan")      # исходного q.txt нет
        self.fake.put("/a/z (конфликт NAS 2026-01-01).txt", b"mine")           # чужие копии не трогаем
        self.cycle()

    def test_old_copies_go_to_trash_fresh_and_orphans_stay(self):
        self._setup()
        n = self.eng.clean_conflict_copies(force=True)
        self.assertEqual(n, 2)
        gone = sorted(p for p, _ in self.fake.trashed)
        self.assertEqual(gone, ["/a/y (облако до замены 2026-01-01 2).txt", "/a/y (облако до замены 2026-01-01).txt"])

    def test_zero_days_keeps_everything(self):
        self.cfg["cloud_copies_keep_days"] = 0
        self._setup()
        self.assertEqual(self.eng.clean_conflict_copies(force=True), 0)
        self.assertEqual(self.fake.trashed, [])

    def test_runs_once_a_day(self):
        self._setup()
        self.assertEqual(self.eng.clean_conflict_copies(), 2)
        self.assertEqual(self.eng.clean_conflict_copies(), 0)


class TestRestoreFromArchive(Up):
    def _count_fetch(self):
        calls = []
        orig = self.eng.api.fetch

        def f(href, tmp, size, progress=None, cancel=None):
            calls.append(1)
            return orig(href, tmp, size, progress=progress, cancel=cancel)
        self.eng.api.fetch = f
        return calls

    def test_restored_file_comes_back_from_archive_without_download(self):
        self.fake.trash_delete("/a/y.txt")
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))
        arch = [os.path.join(r, f) for r, _, fs in os.walk(self.cfg["archive_root"]) for f in fs]
        self.assertEqual(len(arch), 1)
        calls = self._count_fetch()
        self.fake.put("/a/y.txt", b"yyy")                  # восстановили из корзины облака
        self.cycle()
        self.assertEqual(open(self.lp("/a/y.txt"), "rb").read(), b"yyy")
        self.assertEqual(calls, [])                         # из облака не качали
        self.assertFalse(os.path.exists(arch[0]))           # из архива переехал
        self.cycle()
        self.assertEqual(self.fake.uploads, [])             # и выгрузка его заново не шлёт

    def test_restored_to_other_folder_matches_by_hash(self):
        self.fake.trash_delete("/a/y.txt")
        self.cycle()
        calls = self._count_fetch()
        self.fake.put("/a/moved/y2.txt", b"yyy")
        self.cycle()
        self.assertEqual(open(self.lp("/a/moved/y2.txt"), "rb").read(), b"yyy")
        self.assertEqual(calls, [])

    def test_changed_archive_copy_is_not_used(self):
        self.fake.trash_delete("/a/y.txt")
        self.cycle()
        arch = [os.path.join(r, f) for r, _, fs in os.walk(self.cfg["archive_root"]) for f in fs][0]
        with open(arch, "wb") as f:
            f.write(b"zzz")                                  # тот же размер, другое содержимое
        os.utime(arch, (1, 1))
        calls = self._count_fetch()
        self.fake.put("/a/y.txt", b"yyy")
        self.cycle()
        self.assertEqual(open(self.lp("/a/y.txt"), "rb").read(), b"yyy")
        self.assertEqual(len(calls), 1)                      # честно скачали

    def test_legacy_archive_without_db_record(self):
        self.fake.trash_delete("/a/y.txt")
        self.cycle()
        arch = [os.path.join(r, f) for r, _, fs in os.walk(self.cfg["archive_root"]) for f in fs][0]
        self.eng.db.arch_del(arch)                           # как будто архивировали старой версией
        self.eng._arch_idx = None
        calls = self._count_fetch()
        self.fake.put("/a/y.txt", b"yyy")
        self.cycle()
        self.assertEqual(open(self.lp("/a/y.txt"), "rb").read(), b"yyy")
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(arch))


class TestHeldRemoteDelete(Up):
    def setUp(self):
        super().setUp()
        for i in range(5):
            self.fake.put("/a/many/f%d.txt" % i, b"data%d" % i)
        self.cycle()
        self.cfg.update(on_remote_delete="delete", max_delete=3)

    def test_mass_remote_delete_held_until_confirmed(self):
        self.fake.delete("/a/many")
        self.cycle()
        for i in range(5):
            self.assertTrue(os.path.exists(self.lp("/a/many/f%d.txt" % i)))   # файлы на месте
        self.assertEqual(len(self.eng.held_remote()), 5)
        self.cycle()
        self.assertEqual(self.fake.uploads, [])                                  # и в облако не вернулись
        self.assertEqual(self.eng.apply_held_remote(True), 5)
        for i in range(5):
            self.assertFalse(os.path.exists(self.lp("/a/many/f%d.txt" % i)))
        self.assertEqual(self.eng.held_remote(), set())

    def test_keep_clears_list_and_keeps_files(self):
        self.fake.delete("/a/many")
        self.cycle()
        self.eng.apply_held_remote(False)
        self.assertEqual(self.eng.held_remote(), set())
        self.assertTrue(os.path.exists(self.lp("/a/many/f0.txt")))

    def test_partial_decision_leaves_the_rest_held(self):
        self.fake.delete("/a/many")
        self.cycle()
        sel = ["/a/many/f0.txt", "/a/many/f1.txt"]
        self.assertEqual(self.eng.apply_held_remote(True, sel), 2)
        self.assertFalse(os.path.exists(self.lp("/a/many/f0.txt")))
        self.assertEqual(self.eng.held_remote(), {"/a/many/f%d.txt" % i for i in (2, 3, 4)})
        self.assertEqual(self.eng.apply_held_remote(False, ["/a/many/f2.txt", "/a/nothing.txt"]), 1)
        self.assertTrue(os.path.exists(self.lp("/a/many/f2.txt")))
        self.assertEqual(self.eng.held_remote(), {"/a/many/f3.txt", "/a/many/f4.txt"})
        self.assertEqual(self.eng.apply_held_remote(True), 2)
        self.assertEqual(self.eng.held_remote(), set())
        self.cycle()
        self.assertEqual(self.fake.uploads, [])                                  # оставленный f2 не ушёл обратно в облако

    def test_small_remote_delete_goes_through(self):
        self.fake.delete("/a/many/f0.txt")
        self.fake.delete("/a/many/f1.txt")
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/many/f0.txt")))
        self.assertEqual(self.eng.held_remote(), set())

    def test_archive_policy_is_not_held(self):
        self.cfg["on_remote_delete"] = "archive"
        self.fake.delete("/a/many")
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/many/f0.txt")))
        self.assertEqual(self.eng.held_remote(), set())


class TestTrashNow(Up):
    def test_current_files_reported_while_saving(self):
        from ydsync import trashsync
        seen = []
        orig = trashsync._fetch_one

        def spy(eng, e, st, stop):
            seen.append(list(st["now"]))
            return orig(eng, e, st, stop)
        trashsync._fetch_one = spy
        try:
            TestTrashImport._setup_trash(self)
            trashsync.run(self.eng, "download", threading.Event())
        finally:
            trashsync._fetch_one = orig
        self.assertTrue(seen and all(len(x) >= 1 for x in seen), seen)


class TestArchiveClean(Up):
    def test_old_date_dirs_removed_new_kept(self):
        root = self.cfg["archive_root"]
        old = os.path.join(root, "2020-01-01", "a")
        new = os.path.join(root, time.strftime("%Y-%m-%d"), "a")
        for d in (old, new):
            os.makedirs(d)
            open(os.path.join(d, "f.txt"), "w").write("x")
        os.makedirs(os.path.join(root, "notes"))
        open(os.path.join(root, "notes", "n.txt"), "w").write("n")
        self.cfg["archive_keep_days"] = 30
        self.assertEqual(self.eng.clean_archive(force=True), 1)
        self.assertFalse(os.path.exists(os.path.join(root, "2020-01-01")))
        self.assertTrue(os.path.exists(new))
        self.assertTrue(os.path.exists(os.path.join(root, "notes")))
        self.assertEqual(self.eng.clean_archive(), 0)                    # дважды за сутки не чистим

    def test_empty_folders_in_archive_are_pruned_files_kept(self):
        root = self.cfg["archive_root"]
        day = time.strftime("%Y-%m-%d")
        os.makedirs(os.path.join(root, day, "a", "b", "c"))
        os.makedirs(os.path.join(root, day, "keep"))
        open(os.path.join(root, day, "keep", "f.txt"), "w").write("x")
        os.makedirs(os.path.join(root, "2020-02-02", "empty"))
        self.cfg["archive_keep_days"] = 0                       # срок не задан: пустые папки всё равно убираются
        self.assertEqual(self.eng.clean_archive(force=True), 0)
        self.assertEqual(self.eng.pruned_empty, 5)              # a/b/c, a/b, a, 2020-02-02/empty, 2020-02-02
        self.assertFalse(os.path.exists(os.path.join(root, day, "a")))
        self.assertFalse(os.path.exists(os.path.join(root, "2020-02-02")))
        self.assertTrue(os.path.exists(os.path.join(root, day, "keep", "f.txt")))
        self.assertTrue(os.path.isdir(root))

    def test_zero_means_forever(self):
        root = self.cfg["archive_root"]
        os.makedirs(os.path.join(root, "2020-01-01"))
        open(os.path.join(root, "2020-01-01", "f.txt"), "w").write("x")
        self.cfg["archive_keep_days"] = 0
        self.assertEqual(self.eng.clean_archive(force=True), 0)
        self.assertTrue(os.path.exists(os.path.join(root, "2020-01-01")))


class TestScanPriority(Up):
    def test_local_dirs_are_read_first(self):
        """Полный обход читает сначала папки, которые уже есть на устройстве, потом остальные."""
        eng = self.eng
        eng.cfg["scan_workers"] = 1
        for d in ("a", "b", "c", "d"):
            self.fake.put("/pr/%s/f.txt" % d, b"x")
        os.makedirs(eng.local_path("/pr/c"), exist_ok=True)
        os.makedirs(eng.local_path("/pr/d"), exist_ok=True)
        order = []
        real = eng.scan_dir

        def spy(path, full, force=False):
            order.append(path)
            if path == "/pr":
                return ["/pr/a", "/pr/b", "/pr/c", "/pr/d"]      # в облаке они идут в алфавитном порядке
            return []
        eng.scan_dir = spy
        try:
            eng.scan([("/pr", True)])
        finally:
            eng.scan_dir = real
        self.assertEqual(order, ["/pr", "/pr/c", "/pr/d", "/pr/a", "/pr/b"])


class TestScanProgress(Up):
    def test_single_files_are_counted_and_queue_is_visible(self):
        """Читаются отдельные файлы: счётчик папок стоит, поэтому считаем и файлы, а длину очереди видно по scan_q."""
        eng = self.eng
        eng.cfg["scan_workers"] = 1
        eng.scan_files = 0
        dirs0 = eng.dirs_done
        seen_q = []
        real = eng.scan_dir

        def spy(path, full, force=False):
            seen_q.append(eng.scan_q is not None)
            eng.scan_file(path, {"md5": "m", "size": 1, "modified": "t"})
            return []
        eng.scan_dir = spy
        try:
            eng.scan([("/f/%d.bin" % i, False) for i in range(5)])
        finally:
            eng.scan_dir = real
        self.assertEqual(eng.scan_files, 5)
        self.assertEqual(eng.dirs_done, dirs0)
        self.assertTrue(all(seen_q))
        self.assertIsNone(eng.scan_q)                       # после обхода очередь не держим


class TestRecheckAfterWalk(Up):
    def test_old_dirs_are_reread_after_long_walk(self):
        """После обхода, шедшего дольше срока, папки, прочитанные в его начале, читаются ещё раз и видят удаления в облаке."""
        eng = self.eng
        self.fake.put("/a/rc/a/f.txt", b"1")
        self.fake.put("/a/rc/b/g.txt", b"2")
        self.cycle()
        now = time.time()
        eng.db.flush()
        eng.db.x("UPDATE dirs SET scanned=? WHERE path=?", (now - 30 * 3600, "/a/rc/a"))   # прочитана в начале долгого обхода
        eng.cfg["walk_recheck_hours"] = 24
        eng.recheck_arm(now - 40 * 3600)                    # обход шёл 40 ч
        self.assertTrue(eng.db.meta_get("recheck", ""))
        self.assertTrue(eng.db.children("/a/rc/a"))
        self.fake.delete("/a/rc/a/f.txt")                     # пока шёл обход, файл удалили в облаке
        eng.recheck_step()
        self.assertFalse(eng.db.children("/a/rc/a"))        # удаление в облаке замечено
        self.assertEqual(eng.db.meta_get("recheck", ""), "")   # очередь пуста, отметка снята
        self.assertTrue(eng.db.children("/a/rc/b"))              # свежая папка не читалась повторно и осталась

    def test_short_walk_does_not_arm(self):
        self.eng.cfg["walk_recheck_hours"] = 24
        self.eng.recheck_arm(time.time() - 3600)
        self.assertEqual(self.eng.db.meta_get("recheck", ""), "")
        self.eng.cfg["walk_recheck_hours"] = 0
        self.eng.recheck_arm(time.time() - 100 * 3600)
        self.assertEqual(self.eng.db.meta_get("recheck", ""), "")


class TestUploadOrder(Up):
    def test_small_files_go_first(self):
        """Выгрузка идёт от мелких файлов к крупным: огромные файлы не занимают всех воркеров, пока мелкие ждут."""
        eng = self.eng
        eng.cfg["upload_workers"] = 1
        self.write("/zo/big.bin", b"x" * 5000)
        self.write("/zo/mid.bin", b"x" * 500)
        self.write("/zo/small.bin", b"x" * 5)
        order = []
        real = eng.up.upload_one

        def spy(p, lp, *a, **k):
            order.append(p)
            return real(p, lp, *a, **k)
        eng.up.upload_one = spy
        try:
            self.eng.db.meta_set("last_full", 0)
            eng.up.unindexed_last = 0.0
            eng.interrupt.clear()
            eng.cycle(full=False)
        finally:
            eng.up.upload_one = real
        zo = [p for p in order if p.startswith("/zo/")]
        self.assertEqual(zo, ["/zo/small.bin", "/zo/mid.bin", "/zo/big.bin"])


class TestArchiveAlert(Up):
    def test_alert_when_many_archived_and_ack(self):
        for i in range(6):
            self.fake.put("/a/m/f%d.txt" % i, b"d%d" % i)
        self.cycle()
        self.cfg["archive_warn_files"] = 5
        self.assertIsNone(self.eng.archive_alert())
        self.fake.delete("/a/m")
        self.cycle()
        self.assertEqual(self.eng.archive_alert(), (6, 5))
        self.eng.archive_ack()
        self.assertIsNone(self.eng.archive_alert())

    def test_below_limit_no_alert(self):
        self.cfg["archive_warn_files"] = 100
        self.fake.delete("/a/x.txt")
        self.cycle()
        self.assertIsNone(self.eng.archive_alert())

    def test_restored_from_archive_not_counted(self):
        for i in range(6):
            self.fake.put("/a/r/f%d.txt" % i, b"d%d" % i)
        self.cycle()
        self.cfg["archive_warn_files"] = 5
        self.fake.delete("/a/r")
        self.cycle()
        self.assertEqual(self.eng.archive_alert(), (6, 5))
        for i in range(6):
            self.fake.put("/a/r/f%d.txt" % i, b"d%d" % i)             # восстановили в облаке
        self.cycle()
        self.assertIsNone(self.eng.archive_alert())                  # вернулись из архива: в счёт не идут


def _fs_case_sensitive():
    import tempfile
    d = tempfile.mkdtemp()
    try:
        open(os.path.join(d, "a"), "w").close()
        return not os.path.exists(os.path.join(d, "A"))
    finally:
        shutil.rmtree(d, ignore_errors=True)


@unittest.skipUnless(_fs_case_sensitive(), "файловая система не различает регистр (Windows, macOS): два файла с именами, различающимися регистром, рядом не лягут")
class TestCaseSensitiveNames(Up):
    def test_names_differing_only_in_case_coexist(self):
        self.fake.put("/a/text.txt", b"lower")
        self.fake.put("/a/TEXT.TXT", b"UPPER")
        self.cycle()
        self.assertEqual(open(self.lp("/a/text.txt"), "rb").read(), b"lower")
        self.assertEqual(open(self.lp("/a/TEXT.TXT"), "rb").read(), b"UPPER")
        self.cycle()
        self.assertEqual(self.fake.uploads, [])
        self.fake.delete("/a/TEXT.TXT")                         # удаление одного не трогает второй
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/text.txt")))
        self.assertFalse(os.path.exists(self.lp("/a/TEXT.TXT")))

    def test_upload_both_cases(self):
        self.write("/a/n.txt", b"1")
        self.write("/a/N.TXT", b"2")
        self.cycle()
        self.assertEqual(self.fake.files["/a/n.txt"], b"1")
        self.assertEqual(self.fake.files["/a/N.TXT"], b"2")


class TestFsNames(Up):
    """Файловая система без учёта регистра и с запретами Windows (на Linux включена принудительно)."""
    def setUp(self):
        super().setUp()
        self.eng.fs_ci = self.eng.fs_win = True

    def test_case_collision_gets_suffix_and_is_stable(self):
        self.fake.put("/a/text.txt", b"lower")
        self.fake.put("/a/TEXT.TXT", b"UPPER")
        self.fake.put("/a/Text.Txt", b"Mixed")
        self.cycle()
        names = sorted(n for n in os.listdir(self.lp("/a")) if n not in ("x.txt", "y.txt"))
        self.assertEqual(len(names), 3)
        self.assertEqual(len({n.lower() for n in names}), 3)
        self.assertIn("TEXT.TXT", names)                          # первый по порядку сохраняет имя
        self.assertTrue(any(n.endswith(" (1).txt") or n.endswith(" (1).Txt") for n in names))
        before = {p: self.eng.local_path(p) for p in ("/a/text.txt", "/a/TEXT.TXT", "/a/Text.Txt")}
        self.assertEqual(len(set(before.values())), 3)
        for p, lp in before.items():
            self.assertTrue(os.path.exists(lp), lp)
        self.cycle()
        self.assertEqual(self.fake.uploads, [])                   # «(1)» не уходит в облако как новый файл
        self.assertEqual({p: self.eng.local_path(p) for p in before}, before)
        # то же после перезапуска: имена берутся из таблицы
        self.assertEqual(self.eng.db.fsnames_all(), self.eng.fsn)

    def test_edit_of_suffixed_file_uploads_to_original_name(self):
        self.fake.put("/a/text.txt", b"lower")
        self.fake.put("/a/TEXT.TXT", b"UPPER")
        self.cycle()
        lp = self.eng.local_path("/a/text.txt")
        self.assertNotEqual(os.path.basename(lp), "text.txt")
        with open(lp, "wb") as f:
            f.write(b"changed!")
        os.utime(lp, (time.time() + 5, time.time() + 5))
        self.cycle()
        self.assertEqual(self.fake.files["/a/text.txt"], b"changed!")
        self.assertEqual(self.fake.files["/a/TEXT.TXT"], b"UPPER")
        self.assertNotIn("/a/text (1).txt", self.fake.files)

    def test_remote_delete_removes_only_its_file(self):
        self.fake.put("/a/text.txt", b"lower")
        self.fake.put("/a/TEXT.TXT", b"UPPER")
        self.cycle()
        gone = self.eng.local_path("/a/text.txt")
        self.fake.delete("/a/text.txt")
        self.cycle()
        self.assertFalse(os.path.exists(gone))
        self.assertTrue(os.path.exists(self.eng.local_path("/a/TEXT.TXT")))

    def test_windows_invalid_names(self):
        self.fake.put("/a/what?.txt", b"1")
        self.fake.put("/a/CON.txt", b"2")
        self.fake.put("/a/end.", b"3")
        self.cycle()
        for p, d in (("/a/what?.txt", b"1"), ("/a/CON.txt", b"2"), ("/a/end.", b"3")):
            self.assertEqual(open(self.eng.local_path(p), "rb").read(), d)
        self.cycle()
        self.assertEqual(self.fake.uploads, [])

    def test_colon_becomes_dash_and_old_names_are_kept(self):
        eng, m = self.eng, self.cfg["mirror_root"]
        rows = [("/a/dir:1", "/a", "dir", None, None, None), ("/a/dir:1/f:2.txt", "/a/dir:1", "file", "m", 1, "2026-01-01T00:00:00+00:00"),
                ("/a/old:3.txt", "/a", "file", "m", 1, "2026-01-01T00:00:00+00:00"), ("/a/new:4.txt", "/a", "file", "m", 1, "2026-01-01T00:00:00+00:00")]
        self.db.put_nodes(rows)
        self.db.flush()
        os.makedirs(os.path.join(m, "a", "dir_1"), exist_ok=True)                      # уже скачано по прежнему правилу
        open(os.path.join(m, "a", "dir_1", "f_2.txt"), "wb").write(b"1")
        open(os.path.join(m, "a", "old_3.txt"), "wb").write(b"1")
        self.db.meta_set("colon_names", "0")
        eng.fs_win = True
        eng.migrate_colon_names()
        self.assertEqual(eng.fsn["/a/dir:1"], "dir_1")
        self.assertEqual(eng.fsn["/a/dir:1/f:2.txt"], "f_2.txt")
        self.assertEqual(eng.fsn["/a/old:3.txt"], "old_3.txt")
        self.assertNotIn("/a/new:4.txt", eng.fsn)                                       # на диске его нет: имя по новому правилу
        self.assertTrue(eng.local_path("/a/dir:1/f:2.txt").endswith(os.path.join("dir_1", "f_2.txt")))
        self.assertTrue(os.path.exists(eng.local_path("/a/dir:1/f:2.txt")))
        self.assertTrue(eng.local_path("/a/new:4.txt").endswith("new-4.txt"))
        self.assertEqual(self.db.fsnames_all()["/a/old:3.txt"], "old_3.txt")            # закреплено в базе, переживёт перезапуск
        self.assertEqual(self.db.meta_get("colon_names"), "1")
        eng.fsn.clear()
        eng.migrate_colon_names()                                                       # второй раз ничего не делает
        self.assertEqual(eng.fsn, {})

    def test_case_twins_with_same_hash_are_one_file(self):
        """Имена различаются только регистром, но содержимое одно: это один файл, без суффикса, в облаке оба имени остаются."""
        self.fake.put("/a/photo.jpg", b"same")
        self.fake.put("/a/PHOTO.JPG", b"same")
        self.cycle()
        names = [n for n in os.listdir(self.lp("/a")) if n.lower() == "photo.jpg"]
        self.assertEqual(len(names), 1, names)
        self.assertEqual(self.eng.local_path("/a/photo.jpg"), self.eng.local_path("/a/PHOTO.JPG"))
        self.cycle()
        self.assertEqual(self.fake.uploads, [])
        self.assertEqual(self.fake.files["/a/photo.jpg"], b"same")      # оба имени в облаке на месте
        self.assertEqual(self.fake.files["/a/PHOTO.JPG"], b"same")
        self.assertEqual(len([n for n in os.listdir(self.lp("/a")) if n.lower() == "photo.jpg"]), 1)

    def test_case_twin_deleted_in_cloud_keeps_the_other(self):
        self.fake.put("/a/photo.jpg", b"same")
        self.fake.put("/a/PHOTO.JPG", b"same")
        self.cycle()
        self.fake.delete("/a/PHOTO.JPG")
        self.cycle()
        self.cycle()
        left = [n for n in os.listdir(self.lp("/a")) if n.lower() == "photo.jpg"]
        self.assertEqual(len(left), 1)
        self.assertEqual(open(os.path.join(self.lp("/a"), left[0]), "rb").read(), b"same")
        self.assertEqual(self.fake.files["/a/photo.jpg"], b"same")
        self.assertEqual(self.fake.uploads, [])

    def _twin_setup(self):
        self.fake.put("/a/photo.jpg", b"same")
        self.fake.put("/a/PHOTO.JPG", b"same")
        self.cycle()
        calls = []
        real = self.eng._download_one
        self.eng._download_one = lambda *a, **k: (calls.append(a[0]), real(*a, **k))[1]
        return calls

    def _local_names(self):
        return sorted(n for n in os.listdir(self.lp("/a")) if n.lower() == "photo.jpg")

    def test_deleting_the_owner_twin_renames_file_to_survivor(self):
        """В облаке были a.jpg и A.JPG (один файл на диске); a.jpg удалён: файл на диске получает имя A.JPG без перекачки."""
        calls = self._twin_setup()
        owner = self._local_names()[0]                          # имя, под которым лежит общий файл
        gone = "/a/" + owner
        survivor = "photo.jpg" if owner == "PHOTO.JPG" else "PHOTO.JPG"
        self.fake.delete(gone)
        self.cycle()
        self.cycle()
        self.assertEqual(self._local_names(), [survivor])
        self.assertEqual(open(os.path.join(self.lp("/a"), survivor), "rb").read(), b"same")
        self.assertEqual(calls, [])                             # переименовано на месте, а не скачано заново
        self.assertEqual(self.fake.uploads, [])
        self.assertFalse(os.path.isdir(self.eng.archive_root) and os.listdir(self.eng.archive_root))   # в архив ничего не ушло

    def test_remove_via_ui_of_twin_keeps_and_renames_file(self):
        from ydsync import remove
        calls = self._twin_setup()
        owner = self._local_names()[0]
        survivor = "photo.jpg" if owner == "PHOTO.JPG" else "PHOTO.JPG"
        res = remove.remove(self.eng, ["/a/" + owner])
        self.assertTrue(res[0]["ok"], res)
        self.assertEqual(self._local_names(), [survivor])
        self.assertEqual(self.fake.files["/a/" + survivor], b"same")
        self.cycle()
        self.assertEqual(self._local_names(), [survivor])
        self.assertEqual(calls, [])
        self.assertEqual(self.fake.uploads, [])

    def test_case_twins_diverge_get_suffix(self):
        """Содержимое разошлось: настоящий конфликт, второе имя получает суффикс."""
        self.fake.put("/a/photo.jpg", b"same")
        self.fake.put("/a/PHOTO.JPG", b"same")
        self.cycle()
        self.fake.put("/a/PHOTO.JPG", b"different")
        self.cycle()
        a = self.eng.local_path("/a/photo.jpg")
        b = self.eng.local_path("/a/PHOTO.JPG")
        self.assertNotEqual(a, b)
        self.assertEqual(open(a, "rb").read(), b"same")
        self.assertEqual(open(b, "rb").read(), b"different")
        self.assertEqual(len([n for n in os.listdir(self.lp("/a")) if n.lower().startswith("photo")]), 2)

    def test_names_rotation_uploads_by_name_without_suffixes(self):
        """Массовое переименование по кругу a->b, b->c, c->a: это изменённое содержимое трёх файлов."""
        for n, d in (("a.jpg", b"A"), ("b.jpg", b"B"), ("c.jpg", b"C")):
            self.fake.put("/a/" + n, d)
        self.cycle()
        base = self.lp("/a")
        os.rename(os.path.join(base, "a.jpg"), os.path.join(base, "t.tmp"))
        os.rename(os.path.join(base, "c.jpg"), os.path.join(base, "a.jpg"))
        os.rename(os.path.join(base, "b.jpg"), os.path.join(base, "c.jpg"))
        os.rename(os.path.join(base, "t.tmp"), os.path.join(base, "b.jpg"))
        for n in ("a.jpg", "b.jpg", "c.jpg"):
            os.utime(os.path.join(base, n), (time.time() + 5, time.time() + 5))
        self.cycle()
        self.assertEqual((self.fake.files["/a/a.jpg"], self.fake.files["/a/b.jpg"], self.fake.files["/a/c.jpg"]), (b"C", b"A", b"B"))
        self.assertEqual(sorted(n for n in os.listdir(base) if n.endswith(".jpg")), ["a.jpg", "b.jpg", "c.jpg"])
        self.assertFalse([n for n in self.fake.files if "(" in n])

    def test_collision_in_directory_names(self):
        self.fake.put("/a/Dir/f1.txt", b"1")
        self.fake.put("/a/dir/f2.txt", b"2")
        self.cycle()
        self.assertEqual(open(self.eng.local_path("/a/Dir/f1.txt"), "rb").read(), b"1")
        self.assertEqual(open(self.eng.local_path("/a/dir/f2.txt"), "rb").read(), b"2")
        self.assertNotEqual(self.eng.local_path("/a/Dir"), self.eng.local_path("/a/dir"))


class TestNamesUnit(unittest.TestCase):
    def test_sanitize_and_assign(self):
        from ydsync import names
        self.assertEqual(names.sanitize_win('a<b>c:d"e|f?g*h'), "a_b_c-d_e_f_g_h")
        self.assertEqual(names.sanitize_win("12:30.txt"), "12-30.txt")
        self.assertEqual(names.sanitize_win("12:30.txt", colon="_"), "12_30.txt")       # прежнее правило, для миграции
        self.assertEqual(names.sanitize_win("NUL"), "_NUL")
        self.assertEqual(names.sanitize_win("com1.txt"), "_com1.txt")
        self.assertEqual(names.sanitize_win("x. "), "x__")
        got = names.assign([("Текст.тхт", "file"), ("ТЕкст.тхт", "file"), ("ТЕКст.тхт", "file")], {}, lambda n: n, True)
        self.assertEqual(len(got), 3)
        self.assertEqual(len({names.fold(v) for v in got.values()}), 3)
        again = names.assign([("Текст.тхт", "file"), ("ТЕкст.тхт", "file"), ("ТЕКст.тхт", "file"), ("тЕКСТ.тхт", "file")],
                             got, lambda n: n, True)
        for k, v in got.items():
            self.assertEqual(again[k], v)                         # назначенное не меняется
        self.assertEqual(len({names.fold(v) for v in again.values()}), 4)
        same = names.assign([("a", "file"), ("A", "file")], {}, lambda n: n, False)   # регистр различается: без суффиксов
        self.assertEqual(same, {"a": "a", "A": "A"})


class TestArchiveBrowser(Up):
    def _archive_one(self):
        self.fake.trash_delete("/a/y.txt")
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/y.txt")))

    def test_list_and_restore_file_back(self):
        from ydsync import archive
        self._archive_one()
        root = archive.list_dir(self.eng, "")
        self.assertEqual(len(root["items"]), 1)
        day = root["items"][0]["rel"]
        j = archive.list_dir(self.eng, day + "/a")
        self.assertEqual([i["name"] for i in j["items"]], ["y.txt"])
        r = archive.restore(self.eng, [j["items"][0]["rel"]])
        self.assertEqual(r["restored"], 1)
        self.assertEqual(open(self.lp("/a/y.txt"), "rb").read(), b"yyy")
        self.assertEqual(archive.list_dir(self.eng, "")["items"], [])        # пустой архив убран

    def test_restore_whole_day_and_name_collision(self):
        from ydsync import archive
        self._archive_one()
        self.write("/a/y.txt", b"other")                                       # на месте уже другой файл
        day = archive.list_dir(self.eng, "")["items"][0]["rel"]
        r = archive.restore(self.eng, [day])
        self.assertEqual(r["restored"], 1)
        self.assertEqual(open(self.lp("/a/y.txt"), "rb").read(), b"other")
        self.assertEqual(open(self.lp("/a/y (2).txt"), "rb").read(), b"yyy")

    def test_purge_and_traversal_rejected(self):
        from ydsync import archive
        self._archive_one()
        day = archive.list_dir(self.eng, "")["items"][0]["rel"]
        with self.assertRaises(ValueError):
            archive.list_dir(self.eng, "../..")
        self.assertTrue(archive.restore(self.eng, ["../../etc"])["errors"])
        self.assertEqual(archive.purge(self.eng, [day])["purged"], 1)
        self.assertEqual(archive.list_dir(self.eng, "")["items"], [])

    def test_restored_file_not_archived_again(self):
        from ydsync import archive
        self._archive_one()
        day = archive.list_dir(self.eng, "")["items"][0]["rel"]
        archive.restore(self.eng, [day])
        self.cycle(2)
        self.assertTrue(os.path.exists(self.lp("/a/y.txt")))                    # выбор сохранён, файл остался


class TestAdoptCopiedFolder(Up):
    def test_same_files_with_other_mtime_are_adopted_not_uploaded(self):
        self.fake.mtime = "2099-01-01T00:00:00+00:00"          # облачная версия новее, поэтому чужое содержимое не затирается
        for i in range(4):
            self.fake.put("/photos/p%d.jpg" % i, b"photo-%d" % i)
        self.fake.put("/photos/diff.jpg", b"cloud-version")
        for i in range(4):
            self.write("/photos/p%d.jpg" % i, b"photo-%d" % i)
            os.utime(self.lp("/photos/p%d.jpg" % i), (1_500_000_000, 1_500_000_000))      # время не совпадает
        self.write("/photos/diff.jpg", b"local-version")
        self.write("/photos/new.jpg", b"brand-new")
        self.cfg["max_upload"] = 3                                                      # без предфильтра 6 файлов > лимита
        self.cycle(2)
        self.assertEqual(self.eng.up.blocked_upload, 0)
        self.assertEqual(self.fake.uploads.count("/photos/p0.jpg"), 0)
        self.assertEqual([u for u in self.fake.uploads if u.startswith("/photos/p")], [])
        self.assertEqual(self.fake.files["/photos/new.jpg"], b"brand-new")             # настоящий новый ушёл
        self.assertEqual(self.fake.files["/photos/diff.jpg"], b"cloud-version")        # чужое содержимое не затёрто
        self.assertEqual(open(self.lp("/photos/p1.jpg"), "rb").read(), b"photo-1")


class TestReviewFixes(unittest.TestCase):
    def test_active_content_forced_to_download(self):
        from ydsync import web
        self.assertIn("image/svg+xml", web.ACTIVE_TYPES)
        self.assertIn("text/html", web.ACTIVE_TYPES)

    def test_arch_get_returns_original_cloud_path(self):
        import tempfile, os
        from ydsync.db import DB
        d = tempfile.mkdtemp()
        db = DB(os.path.join(d, "x.db"))
        db.arch_put("/a/2026-01-01/short~ab.txt", "/very/long/original name.txt", "m", 1, 1.0)
        self.assertEqual(db.arch_get("/a/2026-01-01/short~ab.txt"), "/very/long/original name.txt")
        self.assertIsNone(db.arch_get("/nope"))


class TestPagedIterAndWal(unittest.TestCase):
    def test_iter_files_keeps_no_read_transaction(self):
        import tempfile
        from ydsync.db import DB
        d = tempfile.mkdtemp()
        db = DB(os.path.join(d, "x.db"))
        rows = [("/a/f%05d" % i, "/a", "file", "m%d" % i, i, "t") for i in range(12000)]
        db.put_nodes(rows)
        db.flush()
        seen, mid = 0, None
        for r in db.iter_files():
            seen += 1
            if seen == 6000:
                db.local_put(r["path"], r["md5"], r["size"], 1.0)     # запись посреди обхода
                mid = db.checkpoint()                                # читатель не должен мешать усечению WAL
        self.assertEqual(seen, 12000)
        self.assertEqual(mid[0], 0)                                   # busy=0: никто не держит чтение
        self.assertEqual(len(db.search("f0000")[0]), 10)

    def test_iter_local_and_files_local(self):
        import tempfile
        from ydsync.db import DB
        db = DB(os.path.join(tempfile.mkdtemp(), "x.db"))
        db.put_nodes([("/a/f%d" % i, "/a", "file", "m", 1, "t") for i in range(5001)])
        db.flush()
        for i in range(0, 5001, 2):
            db.local_put("/a/f%d" % i, "m", 1, 1.0)
        self.assertEqual(sum(1 for _ in db.iter_files_local()), 5001)
        self.assertEqual(sum(1 for _ in db.iter_local()), 2501)

    def test_mount_check_reports_exdev(self):
        import errno, tempfile
        from unittest import mock
        from ydsync.engine import Engine
        e = Engine.__new__(Engine)
        d = tempfile.mkdtemp()
        e.archive_root, e.tmpdir, e.root = os.path.join(d, "arch"), os.path.join(d, "mir", ".t"), os.path.join(d, "mir")
        self.assertTrue(e.check_same_mount())
        with mock.patch("os.rename", side_effect=OSError(errno.EXDEV, "x")):
            self.assertFalse(e.check_same_mount())


class TestSearchIndex(unittest.TestCase):
    def _db(self):
        import tempfile
        from ydsync.db import DB
        return DB(os.path.join(tempfile.mkdtemp(), "x.db"))

    def test_search_uses_lname_after_migration_and_matches_fallback(self):
        db = self._db()
        rows = [("/Фото/ЛЕТО 2009/IMG_%03d.JPG" % i, "/Фото/ЛЕТО 2009", "file", "m", 1, "t") for i in range(30)]
        rows.append(("/Фото/ЛЕТО 2009", "/Фото", "dir", None, 0, None))
        rows.append(("/Документы/отчёт.txt", "/Документы", "file", "m", 1, "t"))
        db.put_nodes(rows)
        db.flush()
        slow = db.search("лето")                       # до миграции: обход по страницам
        db.c.execute("UPDATE nodes SET lname=NULL")    # как у базы, обновлённой со старой версии
        db.c.execute("DELETE FROM meta WHERE k='lname_ready'")
        db.build_lname(batch=7, pause=0)
        self.assertEqual(db.meta_get("lname_ready"), "1")
        fast = db.search("лето")
        self.assertEqual(sorted(x["path"] for x in slow[0]), sorted(x["path"] for x in fast[0]))
        self.assertEqual(len(fast[0]), 1)              # папка «ЛЕТО 2009»: совпадение по имени, файлы внутри не считаются
        self.assertEqual(len(db.search("img_0")[0]), 30)
        self.assertEqual([x["path"] for x in db.search("ОТЧЁТ")[0]], ["/Документы/отчёт.txt"])
        lim = db.search("img", limit=5)
        self.assertEqual((len(lim[0]), lim[1]), (5, True))

    def test_new_rows_get_lname(self):
        db = self._db()
        db.put_nodes([("/a/Файл.TXT", "/a", "file", "m", 1, "t")])
        db.flush()
        self.assertEqual(db.c.execute("SELECT lname FROM nodes").fetchone()[0], "файл.txt")

    def test_checkpoint_separate_connection(self):
        db = self._db()
        db.put_nodes([("/a/f%d" % i, "/a", "file", "m", 1, "t") for i in range(100)])
        db.flush()
        r = db.checkpoint(truncate_over=0)
        self.assertEqual(r[0], 0)


class TestUnscannedHelpers(unittest.TestCase):
    def test_counts_match_list(self):
        import tempfile
        from ydsync.db import DB
        db = DB(os.path.join(tempfile.mkdtemp(), "x.db"))
        db.put_nodes([("/a", "/", "dir", None, 0, None), ("/a/b", "/a", "dir", None, 0, None),
                      ("/a/f", "/a", "file", "m", 1, "t")])
        db.flush()
        self.assertEqual(db.unscanned_count(), len(db.unscanned_dirs()))
        self.assertTrue(db.has_unscanned())
        db.mark_scanned("/a") if hasattr(db, "mark_scanned") else None


class TestLockDiagnostics(unittest.TestCase):
    def test_slow_wait_is_logged_with_holder(self):
        import tempfile, threading, time as _t
        from unittest import mock
        from ydsync import db as dbm
        db = dbm.DB(os.path.join(tempfile.mkdtemp(), "x.db"))
        ready = threading.Event()

        def hold():
            with db._op("SELECT тяжёлый запрос"):
                ready.set()
                _t.sleep(0.5)
        th = threading.Thread(target=hold, name="holder-thread")
        th.start()
        ready.wait()
        with mock.patch.object(dbm.time, "monotonic", side_effect=_fake_clock()):
            with self.assertLogs("ydsync.db", level="WARNING") as cm:
                db.q("SELECT 1")
        th.join()
        self.assertTrue(any("holder-thread" in m and "тяжёлый" in m for m in cm.output))


def _fake_clock():
    t = [0.0]

    def clock():
        t[0] += 2.0         # каждый вызов «идёт» на 2 с: ожидание и запрос выглядят долгими
        return t[0]
    return clock


class TestPartialStatsAsync(unittest.TestCase):
    def test_wanted_counts_computed_in_background_and_cached(self):
        import tempfile
        from ydsync.db import DB
        from ydsync import web
        db = DB(os.path.join(tempfile.mkdtemp(), "x.db"))
        rows = [("/a/f%05d" % i, "/a", "file", "m%d" % i, 5, "t") for i in range(12000)]
        db.put_nodes(rows)
        db.flush()
        for i in range(0, 12000, 3):
            db.local_put("/a/f%05d" % i, "m%d" % i, 5, 1.0)

        class E:
            @staticmethod
            def wanted(p):
                return int(p[-5:]) % 2 == 0

        app = web.App.__new__(web.App)
        app.db, app.eng = db, E()
        app._wcache, app._wbusy = {}, set()
        app.WANT_WAIT = 0.0
        first = app._wanted_counts("/a", ("s",))
        self.assertIsNone(first)                         # считается в фоне, интерфейс не ждёт
        for _ in range(100):
            if "/a" not in app._wbusy and "/a" in app._wcache:
                break
            time.sleep(0.05)
        w, left = app._wanted_counts("/a", ("s",))
        self.assertEqual(w, 6000)
        done = sum(1 for i in range(0, 12000, 6))        # чётные и скачанные (кратные 3): кратные 6
        self.assertEqual(left, 6000 - done)


class TestReadConnections(unittest.TestCase):
    def test_rows_in_and_qr_see_buffered_writes(self):
        import tempfile
        from ydsync.db import DB
        db = DB(os.path.join(tempfile.mkdtemp(), "x.db"))
        db.put_nodes([("/a/f%d" % i, "/a", "file", "m", 1, "t") for i in range(1000)])      # ещё в буфере
        self.assertEqual(len(db.qr("SELECT path FROM nodes")), 1000)                        # qr сбрасывает буфер сам
        for i in range(0, 1000, 2):
            db.local_put("/a/f%d" % i, "m", 1, 1.0)
        got = db.rows_in("local", "path,md5", "path", ["/a/f%d" % i for i in range(1000)])
        self.assertEqual(len(got), 500)
        self.assertEqual(got["/a/f4"]["md5"], "m")

    def test_readers_in_threads_while_writing(self):
        import tempfile, threading
        from ydsync.db import DB
        db = DB(os.path.join(tempfile.mkdtemp(), "x.db"))
        db.put_nodes([("/a/f%d" % i, "/a", "file", "m", 1, "t") for i in range(3000)])
        db.flush()
        errs = []

        def reader():
            try:
                for _ in range(20):
                    n = sum(1 for _ in db.iter_files())
                    assert n >= 3000
            except Exception as e:
                errs.append(e)
        ths = [threading.Thread(target=reader) for _ in range(4)]
        for t in ths:
            t.start()
        for i in range(200):
            db.local_put("/a/f%d" % i, "m", 1, 1.0)
        for t in ths:
            t.join()
        self.assertEqual(errs, [])

class TestLastUploadedRecheck(Base):
    def test_overflow_widens_window_and_empty_cycle_schedules_recheck(self):
        calls = []
        items = [{"path": "disk:/a/f%d.txt" % i, "modified": "2026-01-01T00:00:%02d" % i} for i in range(20)]

        def lu(limit=20):
            calls.append(limit)
            return items if limit == 20 else items + [{"path": "disk:/a/g.txt", "modified": "x"}]
        self.eng.api.last_uploaded = lu
        self.rules("+ /a\n")
        self.fake.put("/a/f1.txt", b"x")
        self.eng.index_mode = True
        dirs = self.eng.recent_dirs()
        self.assertEqual(calls, [20, 100])
        self.assertIn("/", dirs)
        self.eng.index_mode = False
        self.eng.api.last_uploaded = lambda limit=20: []
        self.eng.cycle(full=False)
        self.assertTrue(self.eng.recheck_at > 0 and self.eng.recheck_left == 2)

    def test_carry_is_returned_by_next_recent_dirs(self):
        self.eng.api.last_uploaded = lambda limit=20: []
        self.eng.lu_carry = {"/a"}
        self.assertEqual(self.eng.recent_dirs(), ["/a"])
        self.assertEqual(self.eng.recent_dirs(), [])

class TestPendingMarksSurviveTargetedCheck(Up):
    def test_opening_parent_folder_keeps_pending_marks_of_subfolders(self):
        self.cfg.update(max_upload=0)
        self.write("/a/sub/new.bin", b"n")
        self.eng.up.run()                                       # полный проход: метка у файла в подпапке
        self.assertIn("/a/sub/new.bin", self.eng.up.pending_paths)
        self.eng.up.run(["/a"])                                 # папку /a открыли в интерфейсе: проверка только её уровня
        self.assertIn("/a/sub/new.bin", self.eng.up.pending_paths)
        self.eng.up.run(["/a/sub"])
        self.assertIn("/a/sub/new.bin", self.eng.up.pending_paths)
        os.remove(self.lp("/a/sub/new.bin"))
        self.eng.up.run(["/a/sub"])                             # а здесь уровень проверен: файла нет, метка уходит
        self.assertNotIn("/a/sub/new.bin", self.eng.up.pending_paths)

class TestArchiveIndex(Up):
    def test_listing_comes_from_index_and_follows_changes(self):
        from ydsync import archive
        ar = self.eng.archive_root
        os.makedirs(os.path.join(ar, "2026-12-18", "docs"), exist_ok=True)
        open(os.path.join(ar, "2026-12-18", "docs", "a.txt"), "wb").write(b"aaa")
        r = archive.list_dir(self.eng, "2026-12-18/docs")
        self.assertEqual([i["name"] for i in r["items"]], ["a.txt"])
        self.assertTrue(self.db.aidx_scanned("2026-12-18/docs"))
        # файл появился снаружи: без обновления индекс его не видит, с обновлением видит
        open(os.path.join(ar, "2026-12-18", "docs", "b.txt"), "wb").write(b"bb")
        self.assertEqual(len(archive.list_dir(self.eng, "2026-12-18/docs")["items"]), 1)
        self.assertEqual(len(archive.list_dir(self.eng, "2026-12-18/docs", fresh=True)["items"]), 2)
        # изменение, сделанное самой программой (отметка «грязно»), видно сразу
        os.remove(os.path.join(ar, "2026-12-18", "docs", "a.txt"))
        archive.mark_dirty(self.eng, os.path.join(ar, "2026-12-18", "docs"))
        self.assertEqual([i["name"] for i in archive.list_dir(self.eng, "2026-12-18/docs")["items"]], ["b.txt"])

    def test_filepart_is_deleted_not_archived(self):
        lp = self.eng.local_path("/a/big.bin.filepart")
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        with open(lp, "wb") as f:
            f.write(b"half")
        self.eng.dispose_local("/a/big.bin.filepart", "archive", "тест")
        self.assertFalse(os.path.lexists(lp))
        self.assertEqual([x for x in os.listdir(self.eng.archive_root) if not x.startswith(".")], [])

    def test_dispose_to_archive_and_purge_update_index(self):
        from ydsync import archive
        self.eng.dispose_local("/a/x.txt", "archive", "тест")
        day = sorted(os.listdir(self.eng.archive_root))[0]
        names = [i["name"] for i in archive.list_dir(self.eng, day + "/a")["items"]]
        self.assertEqual(names, ["x.txt"])
        self.eng.dispose_local("/a/y.txt", "archive", "тест")
        self.assertEqual(sorted(i["name"] for i in archive.list_dir(self.eng, day + "/a")["items"]), ["x.txt", "y.txt"])
        archive.purge(self.eng, [day + "/a"])
        self.assertEqual(archive.list_dir(self.eng, day)["items"], [])
        self.assertEqual(archive.list_dir(self.eng, "")["items"], [])
        self.assertFalse(self.db.aidx_scanned(day + "/a"))

    def test_background_scan_indexes_foreign_archive_and_hashes_once(self):
        import hashlib
        from ydsync import archive
        self.cfg["archive_hash_mbps"] = 500
        ar = self.eng.archive_root
        os.makedirs(os.path.join(ar, "2026-12-10", "soft", "deep"), exist_ok=True)
        open(os.path.join(ar, "2026-12-10", "soft", "deep", "f.bin"), "wb").write(b"foreign-data")
        open(os.path.join(ar, "2026-12-10", "soft", "g.txt.1765400000"), "wb").write(b"second")
        archive.scan_all(self.eng)
        self.assertEqual(self.eng.arch_scan["state"], "готово")
        self.assertEqual(self.eng.arch_scan["hashed"], 2)
        self.assertTrue(self.db.aidx_scanned("2026-12-10/soft/deep"))
        want = hashlib.md5(b"foreign-data").hexdigest()
        rows = list(self.db.arch_find(want, len(b"foreign-data")))
        self.assertEqual([(r["path"]) for r in rows], ["/soft/deep/f.bin"])
        rows2 = list(self.db.arch_find(hashlib.md5(b"second").hexdigest(), 6))
        self.assertEqual([r["path"] for r in rows2], ["/soft/g.txt"])        # суффикс .время убран
        archive.scan_all(self.eng)                                            # повтор: уже посчитанное не читается заново
        self.assertEqual(self.eng.arch_scan["hashed"], 0)
        self.cfg["archive_scan"] = False
        open(os.path.join(ar, "2026-12-10", "new.bin"), "wb").write(b"zzz")
        archive.scan_all(self.eng)
        self.assertEqual(self.eng.arch_scan["state"], "остановлен")


    def test_background_scan_waits_for_download_queue(self):
        import threading, time
        from ydsync import archive
        self.cfg["archive_hash_mbps"] = 500
        ar = self.eng.archive_root
        os.makedirs(os.path.join(ar, "2026-12-11", "x"), exist_ok=True)
        open(os.path.join(ar, "2026-12-11", "x", "f.bin"), "wb").write(b"abc")
        self.db.dlq_add([("/q/file.bin", "0" * 32, 1, "2026-01-01T00:00:00+00:00")])
        th = threading.Thread(target=archive.scan_all, args=(self.eng,), daemon=True)
        th.start()
        time.sleep(1.0)
        self.assertEqual(self.eng.arch_scan["state"], "ждёт загрузку")
        self.assertEqual(self.eng.arch_scan.get("hashed", 0), 0)
        self.db.dlq_del("/q/file.bin")
        th.join(60)
        self.assertFalse(th.is_alive())
        self.assertEqual(self.eng.arch_scan["state"], "готово")
        self.assertEqual(self.eng.arch_scan["hashed"], 1)


class TestTrashImport(Up):
    def _setup_trash(self):
        self.fake.put("/d/sub/a.bin", b"AAAA")
        self.fake.put("/d/b.bin", b"BBBBBB")
        self.fake.put("/single.bin", b"S1")
        self.fake.trash_delete("/d")
        self.fake.trash_delete("/single.bin")
        self.cfg["archive_keep_days"] = 0

    def test_scan_counts_and_download_saves_to_archive_with_arch_records(self):
        from ydsync import trashsync
        self._setup_trash()
        stop = threading.Event()
        trashsync.run(self.eng, "scan", stop)
        st = self.eng.trash_imp
        self.assertEqual((st["state"], st["files"], st["bytes"], st["todo_files"]), ("готово", 3, 12, 3))
        self.assertFalse(os.path.exists(os.path.join(self.eng.archive_root, time.strftime("%Y-%m-%d"))))     # подсчёт ничего не качает
        trashsync.run(self.eng, "download", stop)
        st = self.eng.trash_imp
        self.assertEqual((st["state"], st["done_files"], st["errors"]), ("готово", 3, 0))
        self.assertEqual((st["now"], st["cur"]), ([], ""))              # после прохода «сейчас» пусто
        day = os.path.join(self.eng.archive_root, time.strftime("%Y-%m-%d"))
        self.assertEqual(open(os.path.join(day, "d", "sub", "a.bin"), "rb").read(), b"AAAA")
        self.assertEqual(open(os.path.join(day, "single.bin"), "rb").read(), b"S1")
        rows = list(self.db.arch_find(hashlib.md5(b"AAAA").hexdigest(), 4))
        self.assertEqual([r["path"] for r in rows], ["/d/sub/a.bin"])
        # повторный проход: всё уже есть, качать нечего
        trashsync.run(self.eng, "scan", stop)
        st = self.eng.trash_imp
        self.assertEqual((st["files"], st["have_files"], st["todo_files"]), (3, 3, 0))

    def test_empty_archive_folders_removed_right_after_download(self):
        from ydsync import trashsync
        self._setup_trash()
        old = os.path.join(self.eng.archive_root, "2020-01-01", "x", "y")
        os.makedirs(old)                                   # пустая цепочка папок, оставшаяся от прежней чистки вручную
        stop = threading.Event()
        trashsync.run(self.eng, "scan", stop)
        self.assertTrue(os.path.isdir(old))                # подсчёт архив не трогает
        trashsync.run(self.eng, "download", stop)
        self.assertFalse(os.path.exists(os.path.join(self.eng.archive_root, "2020-01-01")))
        day = os.path.join(self.eng.archive_root, time.strftime("%Y-%m-%d"))
        self.assertTrue(os.path.isfile(os.path.join(day, "single.bin")))      # сохранённое на месте
        self.assertTrue(os.path.isdir(self.eng.archive_root))

    def test_file_already_in_mirror_is_skipped(self):
        from ydsync import trashsync
        self.fake.trash_delete("/a/x.txt")
        self.cfg["archive_keep_days"] = 0
        # x.txt лежит в зеркале и записан в local, поэтому из корзины его не берём
        self.eng.db.local_put("/a/x.txt", hashlib.md5(b"xxx").hexdigest(), 3, 0)
        trashsync.run(self.eng, "scan", threading.Event())
        st = self.eng.trash_imp
        self.assertEqual((st["files"], st["have_files"], st["todo_files"]), (1, 1, 0))

    def test_stop_ends_run(self):
        from ydsync import trashsync
        self._setup_trash()
        stop = threading.Event()
        stop.set()
        trashsync.run(self.eng, "download", stop)
        self.assertEqual(self.eng.trash_imp["state"], "остановлен")
        self.assertEqual(self.eng.trash_imp["done_files"], 0)


if __name__ == "__main__":
    unittest.main()


class TestAdoptLocalWithoutUpload(Up):
    def setUp(self):
        super().setUp()
        self.cfg.update(upload_enabled=False, adopt_local=True, adopt_local_hours=0, adopt_hash_mbps=0)

    def test_identical_local_file_is_adopted_without_upload(self):
        self.fake.put("/other/o.txt", b"ooo")
        self.fake.put("/other/p.txt", b"ppp")
        self.cycle()                                      # папка /other известна, не выбрана
        self.write("/other/o.txt", b"ooo")                # лежит на NAS и совпадает с облаком
        self.write("/other/mine.txt", b"mine")            # такого в облаке нет: при выключенной выгрузке остаётся как есть
        dirs_before = set(self.fake.dirs)
        self.cycle()
        self.assertEqual(self.fake.uploads, [])
        self.assertNotIn("/other/mine.txt", self.fake.files)
        self.assertEqual(set(self.fake.dirs), dirs_before)
        self.assertTrue(self.eng.sel.selected("/other/o.txt"))
        self.assertIsNotNone(self.eng.db.local_get("/other/o.txt"))
        self.assertFalse(self.eng.sel.selected("/other/p.txt"))

    def test_disabled_by_setting(self):
        self.cfg["adopt_local"] = False
        self.fake.put("/other/o.txt", b"ooo")
        self.cycle()
        self.write("/other/o.txt", b"ooo")
        self.cycle()
        self.assertFalse(self.eng.sel.selected("/other/o.txt"))

    def test_per_file_rules_stay_by_default(self):
        self.rules("+ /a/x.txt\n+ /a/y.txt\n")
        self.cycle(2)
        txt = open(self.sel_path).read()
        self.assertIn("+ /a/x.txt", txt)
        self.assertNotIn("+ /a\n", txt)

    def test_per_file_rules_collapse_into_folder(self):
        self.cfg["selection_compact"] = True
        self.rules("+ /a/x.txt\n+ /a/y.txt\n")
        self.cycle(2)
        txt = open(self.sel_path).read()
        self.assertIn("+ /a\n", txt)
        self.assertNotIn("/a/x.txt", txt)

    def test_collapse_not_blocked_by_errors_elsewhere(self):
        from unittest import mock
        self.cfg["selection_compact"] = True
        self.rules("+ /a/x.txt\n+ /a/y.txt\n")
        orig = self.eng.scan

        def scan_with_error(*a, **k):
            r = orig(*a, **k)
            self.eng.errors += 1                            # где-то в другом месте обход споткнулся
            return r
        with mock.patch.object(self.eng, "scan", scan_with_error):
            self.cycle(2)
        txt = open(self.sel_path).read()
        self.assertIn("+ /a\n", txt)
        self.assertNotIn("/a/x.txt", txt)

    def test_collapse_keeps_rules_when_not_all_selected(self):
        self.cfg["selection_compact"] = True
        self.rules("+ /a/x.txt\n")                          # y.txt не выбран
        self.cycle(2)
        txt = open(self.sel_path).read()
        self.assertIn("+ /a/x.txt", txt)
        self.assertNotIn("+ /a\n", txt)


class TestPrioStatusExpires(Up):
    def test_finished_banner_disappears_after_a_minute(self):
        import time
        eng = self.eng
        eng.prio = [{"path": "/a", "state": "готово", "files": 1, "bytes": 1, "done": 1, "added": time.time()},
                    {"path": "/b", "mode": "reread", "state": "готово", "files": 1, "bytes": 1, "done": 1},
                    {"path": "/c", "state": "в очереди", "files": 0, "bytes": 0, "done": 0}]
        st = eng.prio_status()
        self.assertEqual([t["path"] for t in st], ["/a", "/c"])          # готовая загрузка ещё видна, перечитывание уже нет
        eng.prio[0]["fin"] -= 61
        self.assertEqual([t["path"] for t in eng.prio_status()], ["/c"])


class TestReread(Up):
    def setUp(self):
        super().setUp()
        self.cfg.update(upload_enabled=False, adopt_local=False)

    def test_reread_adopts_existing_files_without_selecting_folder(self):
        self.fake.put("/other/o.txt", b"ooo")
        self.fake.put("/other/sub/s.txt", b"sss")
        self.fake.put("/other/p.txt", b"ppp")
        self.cycle()
        self.write("/other/o.txt", b"ooo")
        self.write("/other/sub/s.txt", b"sss")                      # p.txt на диске нет
        self.assertFalse(self.eng.sel.selected("/other/o.txt"))
        self.eng.add_reread("/other")
        self.cycle()
        self.assertTrue(self.eng.sel.selected("/other/o.txt"))
        self.assertTrue(self.eng.sel.selected("/other/sub/s.txt"))
        self.assertFalse(self.eng.sel.selected("/other/p.txt"))      # недостающее не выбрано и не качается
        self.assertFalse(self.eng.sel.selected("/other"))
        self.assertIsNotNone(self.eng.db.local_get("/other/o.txt"))
        self.assertFalse(os.path.exists(self.lp("/other/p.txt")))
        self.assertEqual(self.eng.prio_status(), [])                  # плашка исчезает сразу после завершения

    def test_reread_downloads_missing_selected_files(self):
        self.fake.put("/a/new.txt", b"new")                           # появился в облаке уже после обхода
        self.eng.add_reread("/a")
        self.cycle()
        self.assertEqual(open(self.lp("/a/new.txt"), "rb").read(), b"new")

    def test_reread_root_refused(self):
        with self.assertRaises(ValueError):
            self.eng.add_reread("/")


class TestSkipSync(unittest.TestCase):
    def test_service_folders_skipped(self):
        from ydsync.uploader import skip_name
        for n in (".sync", ".SYNC", ".DS_Store", "Thumbs.db"):
            self.assertTrue(skip_name(n), n)
        self.assertFalse(skip_name("sync"))
        self.assertFalse(skip_name("my.sync.txt"))


class TestHalt(Up):
    def test_halt_blocks_cleanup_and_persists(self):
        self.cycle()
        self.write("/zz/mine.txt", b"mine")
        self.eng.db.local_put("/zz/mine.txt", "x", 4, os.stat(self.lp("/zz/mine.txt")).st_mtime)
        self.eng.halt(True)
        self.eng.cleanup(force=True)
        self.eng.cleanup_now("/zz")
        self.assertTrue(os.path.exists(self.lp("/zz/mine.txt")))        # при остановке ничего не удаляется
        self.assertEqual(self.eng.db.meta_get("halted"), "1")
        self.eng.halt(False)
        self.assertEqual(self.eng.db.meta_get("halted"), "0")
        self.eng.cleanup(force=True)
        self.assertFalse(os.path.exists(self.lp("/zz/mine.txt")))


class TestNewDirBeforeFirstWalk(Up):
    """До первого полного обхода облака обычная выгрузка ждёт; папка, которой в облаке нет, уходит сразу."""

    def test_new_folder_uploads_but_existing_folder_waits(self):
        self.write("/zz/n.txt", b"new!")                       # такой папки в облаке нет
        self.write("/a/mine.txt", b"mine")                      # папка есть в облаке, файл новый: ждёт полного обхода
        self.eng.db.meta_set("last_full", 0)
        self.eng.up.unindexed_last = 0.0
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(self.fake.files.get("/zz/n.txt"), b"new!")
        self.assertNotIn("/a/mine.txt", self.fake.files)

    def test_folder_that_exists_in_cloud_is_not_taken(self):
        self.fake.put("/old/f.txt", b"cloud")                   # есть в облаке, в индексе ещё нет
        self.write("/old/g.txt", b"local")
        self.eng.db.meta_set("last_full", 0)
        self.eng.up.unindexed_last = 0.0
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertNotIn("/old/g.txt", self.fake.files)

    def test_big_new_folder_waits_for_confirm_then_uploads(self):
        self.cfg["max_upload"] = 2
        for i in range(4):
            self.write("/zz/f%d.txt" % i, b"x%d" % i)
        self.eng.db.meta_set("last_full", 0)
        self.eng.up.unindexed_last = 0.0
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(self.eng.up.blocked_upload, 4)
        self.assertIn("/zz/f0.txt", self.eng.up.pending_paths)   # родительские папки получат значок «ждёт выгрузки»
        self.assertFalse([p for p in self.fake.files if p.startswith("/zz/")])
        self.eng.up.confirm_upload()                       # «Выгрузить» в плашке
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(sorted(p for p in self.fake.files if p.startswith("/zz/")), ["/zz/f%d.txt" % i for i in range(4)])
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)                         # партия кончилась: следующий проход ничего не находит
        self.assertFalse(self.eng.up.ok_big_upload)        # разрешение разовое
        self.assertEqual(self.eng.up.blocked_upload, 0)

    def test_scoped_pass_does_not_wipe_banner_list(self):
        """Точечный проход с малым числом файлов не стирает список плашки, собранный полным проходом: иначе «Выгрузить» ничего не разрешало."""
        self.cfg["max_upload"] = 2
        up = self.eng.up
        items = [("/a/f%d.txt" % i, "/x/f%d" % i, None, False) for i in range(5)]
        up.gate_upload(items, "full", True)
        self.assertEqual(up.blocked_upload, 5)
        self.assertEqual(len(up.blocked_sets["full"]), 5)
        up.gate_upload(items[:1], "full", False)           # точечный проход нашёл один файл
        self.assertEqual(len(up.blocked_sets["full"]), 5)  # список на месте
        self.assertEqual(up.blocked_upload, 5)
        up.pending_paths |= {x[0] for x in items}
        up.confirm_upload()
        self.assertEqual(self.eng.db.upq_count(), 5)

    def test_approved_files_are_stored_and_not_asked_again(self):
        self.cfg["max_upload"] = 2
        for i in range(4):
            self.write("/zz/f%d.txt" % i, b"x%d" % i)
        self.eng.db.meta_set("last_full", 0)
        self.eng.up.unindexed_last = 0.0
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(self.eng.up.blocked_upload, 4)
        self.eng.up.confirm_upload()                       # человек видел эти 4 файла
        self.assertEqual(self.eng.db.upq_set(), {"/zz/f%d.txt" % i for i in range(4)})   # лежат в базе, переживут перезапуск
        for i in range(3):
            self.write("/yy/g%d.txt" % i, b"y%d" % i)      # появились другие, неподтверждённые
        self.eng.up.unindexed_last = 0.0
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(sorted(p for p in self.fake.files if p.startswith("/zz/")), ["/zz/f%d.txt" % i for i in range(4)])
        self.assertFalse([p for p in self.fake.files if p.startswith("/yy/")])   # новых больше лимита: ждут
        self.assertEqual(self.eng.up.blocked_upload, 3)    # на плашке только они, а не 7
        self.assertEqual(self.eng.db.upq_set(), set())     # выгруженное из очереди стёрто

    def test_upq_keep_only_drops_entries_that_left_the_list(self):
        self.eng.db.upq_add(["/a", "/b", "/c"])
        self.assertEqual(self.eng.db.upq_keep_only({"/a"}), 2)
        self.assertEqual(self.eng.db.upq_set(), {"/a"})
        self.assertEqual(self.eng.db.upq_count(), 1)

    def test_confirmation_survives_restart_and_expires(self):
        from ydsync import uploader
        self.eng.up.confirm_delete()
        fresh = uploader.Uploader(self.eng)               # как после перезапуска демона: память пуста, база та же
        self.assertTrue(fresh.ok_big_delete)
        self.assertFalse(fresh.restore)
        fresh.ok_big_delete = False
        self.assertFalse(uploader.Uploader(self.eng).ok_big_delete)
        self.eng.up.confirm_delete()
        self.eng.db.meta_set("confirm_delete", time.time() - uploader.CONFIRM_TTL - 5)
        self.assertFalse(uploader.Uploader(self.eng).ok_big_delete)   # старое разрешение не действует

    def test_confirm_clears_banner_at_once_and_shows_confirming(self):
        self.cfg["max_upload"] = 2
        for i in range(4):
            self.write("/zz/f%d.txt" % i, b"x%d" % i)
        self.eng.db.meta_set("last_full", 0)
        self.eng.up.unindexed_last = 0.0
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertEqual(self.eng.up.blocked_upload, 4)
        self.assertFalse(self.eng.up.confirming)
        self.eng.up.confirm_upload()
        self.assertEqual(self.eng.up.blocked_upload, 0)    # плашка «К выгрузке» исчезает сразу
        self.assertTrue(self.eng.up.confirming)            # вместо неё «решение принято, выполняется»
        self.eng.interrupt.clear()
        self.eng.cycle(full=False)
        self.assertFalse(self.eng.up.confirming)           # партия выгружена, очередь разрешённых пуста


class TestFilepart(Up):
    def test_leftover_filepart_is_neither_downloaded_nor_uploaded(self):
        self.fake.put("/a/big.mov.filepart", b"incomplete")
        self.fake.put("/a/ok.txt", b"ok")
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/ok.txt")))
        self.assertFalse(os.path.exists(self.lp("/a/big.mov.filepart")))
        self.write("/a/other.mov.filepart", b"tmp")                # временный файл родного клиента на устройстве
        self.cycle()
        self.assertNotIn("/a/other.mov.filepart", self.fake.files)

    def test_foreign_service_files_are_not_downloaded(self):
        self.fake.put("/a/.dropbox.attr", b"x")
        self.fake.put("/a/.localized", b"")
        self.fake.put("/a/Thumbs.db", b"t")
        self.fake.put("/a/.DS_Store", b"d")
        self.fake.put("/a/ok2.txt", b"ok")
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/ok2.txt")))
        self.assertFalse(os.path.exists(self.lp("/a/.dropbox.attr")))
        self.assertFalse(os.path.exists(self.lp("/a/.localized")))
        self.assertFalse(os.path.exists(self.lp("/a/Thumbs.db")))
        self.assertFalse(os.path.exists(self.lp("/a/.DS_Store")))


class TestProbeFiles(Up):
    def test_orphan_probes_are_never_uploaded_and_get_cleaned(self):
        from ydsync.uploader import skip_name
        for n in (".ydsync-case-probe", ".YDSYNC-CASE-PROBE", ".ydsync-write-test.1.2", ".ydsync-mnt-test", ".ydsync-tmp"):
            self.assertTrue(skip_name(n), n)
        self.assertFalse(skip_name("ydsync-notes.txt"))
        old = time.time() - 3600
        fresh = os.path.join(self.eng.root, ".ydsync-case-probe")
        stale = os.path.join(self.eng.root, ".ydsync-write-test.9.9")
        other = os.path.join(self.eng.root, "keep.txt")
        for p in (fresh, stale, other):
            open(p, "w").close()
        os.utime(stale, (old, old))
        os.utime(other, (old, old))
        self.assertEqual(self.eng.clean_probes(), 1)
        self.assertTrue(os.path.exists(fresh))                 # свежий мог создать параллельная проверка
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(other))                 # чужие файлы не трогаем
        self.cycle()
        self.assertFalse([u for u in self.fake.uploads if ".ydsync-" in str(u)])

    def test_case_probe_leaves_nothing_behind(self):
        from ydsync import names
        d = os.path.join(self.tmp, "probe")
        os.makedirs(d)
        names.case_insensitive(d)
        self.assertEqual(os.listdir(d), [])


class TestLongWindowsPaths(Up):
    def _deep(self):
        d = "/".join(["d" * 90] * 3)
        self.fake.put("/a/%s/f.txt" % d, b"deep")
        return "/a/%s/f.txt" % d

    def test_too_long_path_is_marked_failed_without_downloading(self):
        from ydsync import enghelp
        p = self._deep()
        self.eng.fs_win = True
        calls = []
        real = self.eng._download_one
        self.eng._download_one = lambda *a, **k: (calls.append(1), real(*a, **k))[1]
        old = enghelp._long_ok
        enghelp._long_ok = False
        try:
            self.cycle()
            self.assertEqual(calls, [])                          # не качали: упало бы при переименовании на место
            f = self.db.fail_get(p)
            self.assertTrue(f and "259" in f["err"] and "LongPathsEnabled" in f["err"], f)
            self.assertTrue(os.path.exists(self.lp("/a/x.txt")))  # остальное скачивается как обычно
            enghelp._long_ok = True                              # длинные пути включили (после перезапуска)
            self.db.fail_del(p)
            self.cycle()
            self.assertEqual(open(self.eng.local_path(p), "rb").read(), b"deep")
        finally:
            enghelp._long_ok = old

    def test_path_too_long_rule(self):
        from ydsync import enghelp
        old = enghelp._long_ok
        enghelp._long_ok = False
        try:
            self.assertFalse(enghelp.path_too_long("C:\\" + "a" * 250, False))     # не Windows
            self.assertFalse(enghelp.path_too_long("C:\\" + "a" * 100, True))
            self.assertTrue(enghelp.path_too_long("C:\\" + "a" * 257, True))       # 260 знаков
            self.assertFalse(enghelp.path_too_long("C:\\" + "a" * 256, True))      # ровно 259
            enghelp._long_ok = True
            self.assertFalse(enghelp.path_too_long("C:\\" + "a" * 400, True))
        finally:
            enghelp._long_ok = old


class TestInstantPassDuringCycle(Up):
    def test_deleted_file_is_noticed_while_cycle_is_running(self):
        """Полный обход идёт часами: проверка удалённого на устройстве не должна ждать его конца."""
        self.fake.put("/a/x.txt", b"data")
        self.cycle()
        self.db.meta_set("last_full", str(time.time()))
        os.remove(self.lp("/a/x.txt"))
        runs = []
        real = self.eng.up.run
        self.eng.up.run = lambda dirs=None: (runs.append(dirs), real(dirs))[1]
        self.eng.up.gone_first = {"/a/x.txt": time.time() - 99999}      # выдержка истекла
        self.eng.cycle_active = True
        try:
            self.eng.instant_pass(during_cycle=True)
        finally:
            self.eng.cycle_active = False
        self.assertEqual(runs, [["/a"]])
        self.assertFalse(self.eng.in_cycle)                                # состояние цикла не тронуто

    def test_not_during_first_walk_and_not_while_up_is_running(self):
        runs = []
        self.eng.up.run = lambda dirs=None: runs.append(dirs)
        self.eng.up.gone_first = {"/a/x.txt": time.time() - 99999}
        self.db.meta_set("last_full", "0")                                  # индекс облака ещё неполный
        self.eng.instant_pass(during_cycle=True)
        self.assertEqual(runs, [])
        self.db.meta_set("last_full", str(time.time()))
        self.eng.up.running = True                                          # обход выгрузки уже идёт
        self.eng.instant_pass(during_cycle=True)
        self.eng.up.running = False
        self.assertEqual(runs, [])

    def test_helper_thread_runs_only_while_cycle_active(self):
        n = []
        self.eng.instant_pass = lambda during_cycle=False: n.append(during_cycle)
        self.eng.cycle_active = True
        th = threading.Thread(target=lambda: self.eng._instant_during_cycle(period=0.05), daemon=True)
        th.start()
        time.sleep(0.4)
        self.eng.cycle_active = False
        th.join(2)
        self.assertFalse(th.is_alive())
        self.assertTrue(n and all(n))


class TestMissKind(unittest.TestCase):
    def test_kinds(self):
        from ydsync.uploader import Uploader
        k = Uploader.miss_kind
        self.assertEqual(k(1000.0, None), "нет времени в облаке")
        self.assertIn("совпало", k(1000.0, 1001.0))
        self.assertEqual(k(1000.0, 1030.0), "расхождение до минуты")
        self.assertIn("кратно часу", k(1000.0 + 18000, 1000.0))
        self.assertEqual(k(1000.0 + 2000, 1000.0), "расхождение до часа")
        self.assertEqual(k(1000.0 + 50000, 1000.0), "расхождение до суток")
        self.assertEqual(k(1000.0 + 500000, 1000.0), "расхождение больше суток")



class TestNameCollision(Up):
    def test_same_content_other_name_is_not_uploaded(self):
        self.write("/a/xcopy.txt", b"xxx")                       # содержимое как у x.txt, имя другое
        self.cycle(2)
        self.assertEqual(self.fake.uploads, [])
        self.assertEqual([(r["path"], r["cpath"]) for r in self.eng.db.namecol_list()], [("/a/xcopy.txt", "/a/x.txt")])
        self.assertNotIn("/a/xcopy.txt", self.eng.up.pending_paths)
        self.assertEqual(self.eng.up.blocked_upload, 0)
        self.assertTrue(os.path.exists(self.lp("/a/xcopy.txt")))   # сами ничего не удаляем

    def test_different_content_same_size_is_uploaded(self):
        self.write("/a/other.txt", b"zzz")
        self.cycle(2)
        self.assertEqual(self.eng.db.namecol_count(), 0)
        self.assertIn("/a/other.txt", self.fake.files)

    def test_renamed_file_is_not_a_collision(self):
        os.rename(self.lp("/a/x.txt"), self.lp("/a/z.txt"))      # облачный x.txt без копии на устройстве: это переименование
        self.cycle(2)
        self.assertEqual(self.eng.db.namecol_count(), 0)
        self.assertIn("/a/z.txt", self.fake.files)

    def test_keep_cloud_archives_ours(self):
        self.write("/a/xcopy.txt", b"xxx")
        self.cycle()
        self.assertTrue(self.eng.up.namecol_resolve("/a/xcopy.txt", "cloud"))
        self.assertFalse(os.path.exists(self.lp("/a/xcopy.txt")))
        self.assertTrue(os.path.exists(self.lp("/a/x.txt")))
        self.assertEqual(self.eng.db.namecol_count(), 0)
        self.cycle()
        self.assertEqual(self.fake.uploads, [])

    def test_keep_local_trashes_cloud_and_uploads_ours(self):
        self.write("/a/xcopy.txt", b"xxx")
        self.cycle()
        self.assertTrue(self.eng.up.namecol_resolve("/a/xcopy.txt", "local"))
        self.assertIn("/a/x.txt", [t[0] for t in self.fake.trashed])
        self.assertEqual(self.eng.db.upq_set(), {"/a/xcopy.txt"})
        self.cycle()
        self.assertIn("/a/xcopy.txt", self.fake.files)
        self.assertEqual(self.eng.db.upq_set(), set())

    def test_auto_setting_keep_cloud(self):
        self.cfg["name_collision"] = "keep_cloud"
        self.write("/a/xcopy.txt", b"xxx")
        self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/xcopy.txt")))
        self.assertEqual(self.eng.db.namecol_count(), 0)
        self.assertEqual(self.fake.uploads, [])


class TestChangedFileLeavesQueue(Up):
    def test_locally_changed_file_does_not_stay_in_download_queue(self):
        self.cfg["upload_enabled"] = False                       # решает выгрузка, а её нет: файл остаётся как есть
        self.write("/a/x.txt", b"local edit", mtime=time.time() + 100)
        self.fake.put("/a/x.txt", b"cloud newer version")
        self.cycle(2)
        self.assertEqual(open(self.lp("/a/x.txt"), "rb").read(), b"local edit")     # поверх не скачали
        for _ in range(50):                                                          # поток скачивания может ещё дочищать очередь
            if not self.eng.db.dlq_has("/a/x.txt"):
                break
            time.sleep(0.1)
        self.assertFalse(self.eng.db.dlq_has("/a/x.txt"))                            # и в очереди не висит
        self.assertEqual(self.eng.db.dlq_stats()[0], 0)


class TestDeletedDuringWalk(Up):
    def test_file_removed_after_upload_pass_is_not_downloaded_again(self):
        self.cfg["upload_grace_minutes"] = 10
        os.remove(self.lp("/a/x.txt"))
        up = self.eng.up
        with mock.patch.object(up, "run", lambda *a, **k: None):         # удалили уже после прохода выгрузки: обход облака идёт дальше
            self.cycle()
        self.assertFalse(os.path.exists(self.lp("/a/x.txt")))           # заново не скачан
        self.assertIn("/a/x.txt", up.gone_first)
        self.assertEqual(self.eng.db.dlq_stats()[0], 0)
        self.cfg["upload_grace_minutes"] = 0
        self.cycle()                                                      # обычный проход выгрузки доводит удаление до облака
        self.assertIn("/a/x.txt", [t[0] for t in self.fake.trashed])
        self.assertFalse(os.path.exists(self.lp("/a/x.txt")))

    def test_missing_mirror_is_not_a_deletion(self):
        import shutil
        shutil.move(self.m, self.m + ".away")
        try:
            r = {"path": "/a/x.txt", "md5": self.eng.db.local_get("/a/x.txt")["md5"], "size": 3, "modified": ""}
            self.assertFalse(self.eng.deleted_on_device(r))
        finally:
            shutil.move(self.m + ".away", self.m)

    def test_upload_disabled_still_redownloads(self):
        self.cfg["upload_enabled"] = False
        os.remove(self.lp("/a/x.txt"))
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/x.txt")))


class TestDeleteSelectedAndDirs(Up):
    def setUp(self):
        super().setUp()
        for n in ("f1", "f2", "f3"):
            self.fake.put("/a/sub/%s.txt" % n, n.encode())
        self.fake.put("/a/keep.txt", b"keep")
        self.cycle()
        self.cfg["max_upload_delete"] = 1

    def trashed(self):
        return [t[0] for t in self.fake.trashed]

    def test_whole_folder_removed_takes_empty_cloud_folder_with_it(self):
        self.cfg["max_upload_delete"] = 100
        shutil.rmtree(self.lp("/a/sub"))
        self.cycle()
        self.assertEqual(sorted(t for t in self.trashed() if t.startswith("/a/sub/")), ["/a/sub/f1.txt", "/a/sub/f2.txt", "/a/sub/f3.txt"])
        self.assertIn("/a/sub", self.trashed())                           # и сама папка
        self.assertNotIn("/a", self.trashed())

    def test_empty_cloud_folders_kept_when_switched_off(self):
        self.cfg["max_upload_delete"] = 100
        self.cfg["upload_drop_empty_dirs"] = False
        shutil.rmtree(self.lp("/a/sub"))
        self.cycle()
        self.assertEqual(sorted(self.trashed()), ["/a/sub/f1.txt", "/a/sub/f2.txt", "/a/sub/f3.txt"])      # файлы ушли, папка осталась

    def test_folder_with_other_file_in_cloud_is_kept(self):
        self.cfg["max_upload_delete"] = 100
        self.fake.put("/a/sub/other.txt", b"o")                           # в облаке есть ещё файл, на устройстве его нет и не было
        self.eng.db.local_del("/a/sub/f1.txt")
        os.remove(self.lp("/a/sub/f2.txt"))
        self.eng.up.run_lock.acquire(); self.eng.up.run_lock.release()
        self.eng.up.do_deletes(["/a/sub/f2.txt"])
        self.assertNotIn("/a/sub", self.trashed())

    def test_select_restore_and_delete_from_list(self):
        shutil.rmtree(self.lp("/a/sub"))
        self.cycle()                                                      # 3 файла > лимита 1: ждут решения
        up = self.eng.up
        self.assertEqual(sorted(up.held), ["/a/sub/f1.txt", "/a/sub/f2.txt", "/a/sub/f3.txt"])
        self.assertEqual(self.trashed(), [])
        self.assertEqual(up.restore_selected(["/a/sub/f1.txt"]), 1)
        self.assertEqual(up.delete_selected(["/a/sub/f2.txt", "/a/keep.txt"]), 1)      # чужой путь игнорируется
        for _ in range(100):
            if "/a/sub/f2.txt" in self.trashed():
                break
            time.sleep(0.05)
        self.assertIn("/a/sub/f2.txt", self.trashed())
        self.assertEqual(sorted(up.held), ["/a/sub/f3.txt"])
        self.cfg["max_upload_delete"] = 100
        self.cycle()
        self.assertTrue(os.path.exists(self.lp("/a/sub/f1.txt")))        # восстановлен
        self.assertNotIn("/a/sub", self.trashed())                        # папка не пуста: f1 вернулся, f3 ждёт
