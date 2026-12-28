import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import json  # noqa: E402
import urllib.request  # noqa: E402

from test_sync import Base  # noqa: E402
from ydsync import web  # noqa: E402


class TestDupes(Base):
    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return json.loads(r.read())

    def post(self, path, body=None):
        req = urllib.request.Request(self.url + path, json.dumps(body or {}).encode(), method="POST", headers={"X-YD": "1"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def tearDown(self):
        self.srv.shutdown()
        super().tearDown()

    def setUp(self):
        super().setUp()
        self.cfg.update(web_host="127.0.0.1", web_port=0, poll_seconds=1)
        self.srv, self.app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.fake.put("/b/g.txt", b"nope")
        big = b"X" * (2 << 20)
        self.fake.put("/d/one.bin", big)
        self.fake.put("/d/copy/one.bin", big)                 # то же имя, то же содержимое
        self.fake.put("/d/other-name.bin", big)               # то же содержимое, другое имя
        self.fake.put("/d/small1.txt", b"tiny")
        self.fake.put("/d/small2.txt", b"tiny")
        self.fake.put("/d/unique.bin", b"Y" * (2 << 20))
        self.post("/api/select", {"path": "/d", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)

    def scan(self, **body):
        body.setdefault("min_mb", 0)
        self.post("/api/dupes/scan", body)
        for _ in range(200):
            v = self.get("/api/dupes")
            if v["state"] != "running":
                return v
            time.sleep(0.05)
        self.fail("поиск дублей не закончился")

    def paths(self, v):
        return [sorted(f["path"] for f in g["files"]) for g in v["groups"]]

    def test_finds_groups_by_content(self):
        v = self.scan()
        self.assertEqual(v["state"], "done")
        self.assertEqual(self.paths(v), [["/d/copy/one.bin", "/d/one.bin", "/d/other-name.bin"],
                                         ["/d/small1.txt", "/d/small2.txt"]])
        self.assertEqual(v["total_groups"], 2)
        self.assertEqual(v["wasted"], 2 * (2 << 20) + 4)             # лишние копии: две больших и одна маленькая

    def test_min_size_filters_small_files(self):
        v = self.scan(min_mb=1)
        self.assertEqual(self.paths(v), [["/d/copy/one.bin", "/d/one.bin", "/d/other-name.bin"]])

    def test_folder_limits_search(self):
        self.assertEqual(self.scan(folder="/d/copy")["groups"], [])              # одна копия внутри папки: дублей нет
        v = self.scan(folder="/d/")
        self.assertEqual(len(v["groups"]), 2)
        self.assertEqual(self.scan(folder="/dd")["groups"], [])                  # соседняя папка с похожим именем не считается

    def test_downloaded_only_skips_cloud_only_copies(self):
        self.db.x("DELETE FROM local WHERE path=?", ("/d/one.bin",))
        v = self.scan(folder="/d", min_mb=1)
        self.assertEqual(self.paths(v), [["/d/copy/one.bin", "/d/one.bin", "/d/other-name.bin"]])
        v = self.scan(folder="/d", min_mb=1, downloaded_only=True)
        self.assertEqual(self.paths(v), [["/d/copy/one.bin", "/d/other-name.bin"]])

    def test_same_name_splits_groups(self):
        v = self.scan(same_name=True)
        self.assertEqual(self.paths(v), [["/d/copy/one.bin", "/d/one.bin"]])     # другое имя не считается дублем

    def test_only_selected(self):
        self.fake.put("/b/dup.bin", b"X" * (2 << 20))
        self.post("/api/select", {"path": "/b", "selected": True})
        self.eng.interrupt.clear()
        self.eng.cycle(full=True)                                    # /b попало в индекс
        self.post("/api/select", {"path": "/b", "selected": False})   # и больше не выбрано
        v = self.scan(min_mb=1, only_selected=False)
        self.assertTrue(any("/b/dup.bin" in g for g in self.paths(v)))
        v = self.scan(min_mb=1, only_selected=True)
        self.assertFalse(any("/b/dup.bin" in g for g in self.paths(v)))

    def delete(self, groups):
        return self.post("/api/dupes/delete", {"groups": groups})["results"]

    def group(self, name):
        v = self.get("/api/dupes")
        for g in v["groups"]:
            if any(f["path"].endswith(name) for f in g["files"]):
                return g
        self.fail(name)

    def test_delete_extra_copies_keeps_one(self):
        v = self.scan()
        g = v["groups"][0]
        res = self.delete([{"md5": g["md5"], "size": g["size"], "keep": ["/d/one.bin"],
                            "delete": ["/d/copy/one.bin", "/d/other-name.bin"]}])
        self.assertTrue(all(r["ok"] for r in res), res)
        self.assertNotIn("/d/copy/one.bin", self.fake.files)
        self.assertNotIn("/d/other-name.bin", self.fake.files)
        self.assertIn("/d/one.bin", self.fake.files)                 # оставленная копия на месте
        self.assertIn(("/d/copy/one.bin", "false"), self.fake.trashed)   # в корзину Диска, не навсегда
        self.assertFalse(os.path.exists(self.eng.local_path("/d/other-name.bin")))
        self.assertTrue(os.path.exists(self.eng.local_path("/d/one.bin")))
        self.assertEqual(self.paths(self.get("/api/dupes")), [["/d/small1.txt", "/d/small2.txt"]])   # группа исчезла из списка

    def test_cannot_delete_all_copies(self):
        v = self.scan(min_mb=1)
        g = v["groups"][0]
        every = [f["path"] for f in g["files"]]
        res = self.delete([{"md5": g["md5"], "size": g["size"], "keep": [], "delete": every}])
        self.assertFalse(any(r["ok"] for r in res))
        self.assertTrue(all(p in self.fake.files for p in every))
        res = self.delete([{"md5": g["md5"], "size": g["size"], "keep": every[:1], "delete": every[:1]}])
        self.assertFalse(any(r["ok"] for r in res))                  # один файл и на удаление, и на сохранение
        self.assertTrue(all(p in self.fake.files for p in every))

    def test_changed_file_is_not_deleted(self):
        v = self.scan(min_mb=1)
        g = v["groups"][0]
        self.fake.put("/d/other-name.bin", b"changed" * 1000)        # файл успел измениться после поиска
        res = self.delete([{"md5": g["md5"], "size": g["size"], "keep": ["/d/one.bin"],
                            "delete": ["/d/other-name.bin", "/d/copy/one.bin"]}])
        by = {r["path"]: r for r in res}
        self.assertFalse(by["/d/other-name.bin"]["ok"])
        self.assertIn("изменился", by["/d/other-name.bin"]["msg"])
        self.assertIn("/d/other-name.bin", self.fake.files)
        self.assertTrue(by["/d/copy/one.bin"]["ok"])

    def test_kept_copy_changed_deletes_nothing(self):
        v = self.scan(min_mb=1)
        g = v["groups"][0]
        self.fake.put("/d/one.bin", b"changed" * 1000)               # единственная оставляемая копия уже другая
        res = self.delete([{"md5": g["md5"], "size": g["size"], "keep": ["/d/one.bin"],
                            "delete": ["/d/copy/one.bin", "/d/other-name.bin"]}])
        self.assertFalse(any(r["ok"] for r in res))
        self.assertIn("/d/copy/one.bin", self.fake.files)
        self.assertIn("/d/other-name.bin", self.fake.files)


if __name__ == "__main__":
    unittest.main()
