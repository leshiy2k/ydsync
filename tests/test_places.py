import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_upload import Up          # noqa: E402
from ydsync import mover            # noqa: E402


class TestPlaces(Up):
    def setUp(self):
        super().setUp()
        self.fake.put("/ph/2024/a.jpg", b"aaaa")
        self.fake.put("/ph/b.jpg", b"bb")
        self.rules("+ /a\n+ /ph\n")
        self.place = tempfile.mkdtemp(prefix="place")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.place, ignore_errors=True))

    def test_local_path_and_inverse(self):
        self.eng.set_places({"/ph": self.place})
        self.assertEqual(self.eng.local_path("/ph/2024/a.jpg"), os.path.join(self.place, "2024", "a.jpg"))
        self.assertEqual(self.eng.local_path("/ph"), self.place)
        self.assertEqual(self.eng.local_path("/a/x.txt"), self.lp("/a/x.txt"))
        self.assertEqual(self.eng.cloud_of_local(os.path.join(self.place, "2024", "a.jpg")), "/ph/2024/a.jpg")
        self.assertEqual(self.eng.cloud_of_local(self.lp("/a/x.txt")), "/a/x.txt")
        self.assertEqual(self.eng.place_children("/"), ["/ph"])
        # переживает перезапуск движка
        from ydsync.engine import Engine
        e2 = Engine(self.cfg, self.db, self.eng.api, self.sel)
        self.assertEqual(e2.places, {"/ph": os.path.abspath(self.place)})

    def test_download_goes_to_place(self):
        self.eng.set_places({"/ph": self.place})
        self.cycle()
        self.assertEqual(open(os.path.join(self.place, "2024", "a.jpg"), "rb").read(), b"aaaa")
        self.assertFalse(os.path.exists(self.lp("/ph")))                    # в зеркале этой папки нет
        self.assertTrue(os.path.exists(self.lp("/a/x.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.place, ".ydsync-tmp", "x")))

    def test_upload_from_place_including_whole_root_selected(self):
        self.eng.set_places({"/ph": self.place})
        self.cycle()
        with open(os.path.join(self.place, "new.jpg"), "wb") as f:
            f.write(b"newnew")
        self.cycle()
        self.assertIn("/ph/new.jpg", self.fake.files)

    def test_offline_place_deletes_nothing_and_creates_nothing(self):
        self.eng.set_places({"/ph": self.place})
        self.cycle()
        self.assertTrue(os.path.exists(os.path.join(self.place, "b.jpg")))
        gone = self.place + "_unplugged"
        os.rename(self.place, gone)                                         # диск «отключили»
        self.addCleanup(lambda: os.path.exists(gone) and __import__("shutil").rmtree(gone, ignore_errors=True))
        self.cycle(2)
        self.assertIn("/ph/b.jpg", self.fake.files)                         # в облаке ничего не удалено
        self.assertFalse(os.path.exists(self.place))                        # и папка привязки не создана заново
        self.assertFalse(os.path.exists(self.lp("/ph")))
        self.eng.cleanup(force=True)
        os.rename(gone, self.place)                                         # диск вернули
        self.cycle()
        self.assertTrue(os.path.exists(os.path.join(self.place, "b.jpg")))
        self.assertIn("/ph/b.jpg", self.fake.files)

    def test_move_contents_between_folders(self):
        self.cycle()
        src = self.lp("/ph")
        self.assertTrue(os.path.isfile(os.path.join(src, "2024", "a.jpg")))
        st = {}
        mover.move_contents(src, self.place, st)
        self.assertEqual(open(os.path.join(self.place, "2024", "a.jpg"), "rb").read(), b"aaaa")
        self.assertEqual(os.listdir(src), [])
        self.eng.set_places({"/ph": self.place})
        self.cycle()
        self.assertIn("/ph/b.jpg", self.fake.files)                          # перенесённое не считается удалённым
        self.assertTrue(os.path.exists(os.path.join(self.place, "b.jpg")))

    def test_move_contents_refuses_name_clash(self):
        self.cycle()
        os.makedirs(os.path.join(self.place, "2024"))
        with self.assertRaises(mover.MoveError):
            mover.move_contents(self.lp("/ph"), self.place, {})

    def test_prune_keeps_place_root(self):
        self.eng.set_places({"/ph": self.place})
        self.cycle()
        d = os.path.join(self.place, "2024")
        os.remove(os.path.join(d, "a.jpg"))
        self.eng.prune(d)
        self.assertFalse(os.path.exists(d))
        self.assertTrue(os.path.isdir(self.place))


if __name__ == "__main__":
    unittest.main()
