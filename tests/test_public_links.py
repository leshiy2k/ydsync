"""Вкладка «Ссылки»: список опубликованных объектов, копирование и закрытие доступа."""
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from ydsync import web  # noqa: E402
from test_sync import Base  # noqa: E402


class TestPublicLinks(Base):
    def get(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return json.loads(r.read())

    def post(self, path, body=None):
        req = urllib.request.Request(self.url + path, json.dumps(body or {}).encode(), method="POST", headers={"X-YD": "1"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def setUp(self):
        super().setUp()
        self.cfg.update(web_host="127.0.0.1", web_port=0, poll_seconds=1)
        self.srv, self.app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.fake.put("/p/one.txt", b"1")
        self.fake.put("/p/two.txt", b"22")
        self.fake.public["/p/one.txt"] = "https://yadi.sk/d/one"
        self.fake.public["/p/two.txt"] = "https://yadi.sk/d/two"

    def tearDown(self):
        self.srv.shutdown()
        super().tearDown()

    def wait_done(self):
        end = time.time() + 10
        while time.time() < end:
            j = self.get("/api/public")
            if j["state"] in ("done", "error"):
                return j
            time.sleep(0.1)
        self.fail("список ссылок не прочитан")

    def test_lists_published_items_with_urls(self):
        self.post("/api/public/refresh")
        j = self.wait_done()
        self.assertEqual(j["state"], "done")
        self.assertEqual([(x["path"], x["url"]) for x in j["items"]],
                         [("/p/one.txt", "https://yadi.sk/d/one"), ("/p/two.txt", "https://yadi.sk/d/two")])
        self.assertEqual(self.db.link_get("/p/two.txt"), "https://yadi.sk/d/two")

    def test_unlink_closes_access_and_updates_list(self):
        self.post("/api/public/refresh")
        self.wait_done()
        r = self.post("/api/public/unlink", {"paths": ["/p/one.txt"]})
        self.assertEqual(r["done"], ["/p/one.txt"])
        self.assertNotIn("/p/one.txt", self.fake.public)
        self.assertEqual([x["path"] for x in self.get("/api/public")["items"]], ["/p/two.txt"])
        self.assertIsNone(self.db.link_get("/p/one.txt"))

    def test_many_items_are_paged(self):
        for i in range(450):
            self.fake.put("/m/f%03d.txt" % i, b"x")
            self.fake.public["/m/f%03d.txt" % i] = "https://yadi.sk/d/%d" % i
        self.post("/api/public/refresh")
        j = self.wait_done()
        self.assertEqual(len(j["items"]), 452)
