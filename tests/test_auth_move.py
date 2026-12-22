import errno
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from test_sync import Base          # noqa: E402
from ydsync import auth, mover, web  # noqa: E402
from ydsync import config as cfgmod  # noqa: E402


class FakeOAuth:
    """Имитация oauth.yandex.ru: device flow и refresh."""

    def __init__(self):
        self.polls = 0
        self.require_secret = False
        self.fail_device = False
        self.approve_after = 2
        self.pending_error = "authorization_pending"
        self.log = []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
                outer.log.append((self.path, form))
                code, body = 200, {}
                if self.path == "/device/code":
                    if form.get("client_id") != "cid" or outer.fail_device:
                        code, body = 400, {"error": "invalid_client"}
                    else:
                        body = {"device_code": "dev123", "user_code": "abcd1234",
                                "verification_url": "https://oauth.yandex.ru/device", "interval": 2, "expires_in": 300}
                elif self.path == "/token" and form.get("grant_type") == "device_code":
                    outer.polls += 1
                    if outer.require_secret and "client_secret" not in form:
                        code, body = 400, {"error": "invalid_client"}
                    elif "client_secret" in form and form["client_secret"] != "sec":
                        code, body = 400, {"error": "invalid_client"}
                    elif form.get("code") != "dev123":
                        code, body = 400, {"error": "invalid_grant", "error_description": "bad code"}
                    elif outer.polls < outer.approve_after:
                        code, body = 400, {"error": outer.pending_error}
                    else:
                        body = {"access_token": "AT1", "refresh_token": "RT1", "expires_in": 31536000, "token_type": "bearer"}
                elif self.path == "/token" and form.get("grant_type") == "authorization_code":
                    if form.get("code") == "CODE1" and form.get("code_verifier") and form.get("client_id") == "cid":
                        body = {"access_token": "AT1", "refresh_token": "RT1", "expires_in": 31536000}
                    else:
                        code, body = 400, {"error": "invalid_grant", "error_description": "bad code"}
                elif self.path == "/token" and form.get("grant_type") == "refresh_token":
                    if form.get("refresh_token") == "RT1":
                        body = {"access_token": "AT2", "refresh_token": "RT2", "expires_in": 31536000}
                    else:
                        code, body = 400, {"error": "invalid_grant"}
                b = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]


class TestAuth(Base):
    def setUp(self):
        super().setUp()
        self.oa = FakeOAuth()
        self.cfg["oauth_base"] = self.oa.base
        self.store = auth.TokenStore(self.cfg)

    def tearDown(self):
        self.oa.srv.shutdown()
        super().tearDown()

    def test_nonstandard_pending_does_not_abort(self):
        self.oa.pending_error = "bad_verification_code"      # Яндекс отвечает нестандартно, пока код не введён
        self.oa.approve_after = 4
        self.cfg["oauth_client_id"] = "cid"
        self.store = auth.TokenStore(self.cfg)
        self.store.login_blocking(lambda js: None, sleep=lambda s: None)
        self.assertEqual(self.store.token(), "AT1")

    def test_builtin_secret_enables_device_flow(self):
        self.oa.require_secret = True
        self.cfg["oauth_client_id"] = "cid"
        self.cfg["oauth_client_secret"] = "sec"          # то же, что вшитый _secret.py
        self.store = auth.TokenStore(self.cfg)
        self.assertTrue(self.store.info()["has_secret"])
        self.store.login_blocking(lambda js: None, sleep=lambda s: None)
        self.assertEqual(self.store.token(), "AT1")
        self.assertTrue(any("client_secret" in f for p, f in self.oa.log if p == "/token"))

    def test_legacy_token_file_then_login(self):
        self.assertEqual(self.store.token(), "test")
        self.assertEqual(self.store.info()["source"], "token_file")
        with self.assertRaises(auth.AuthError):
            self.store.device_start()                      # приложение не задано
        self.store.set_app("cid", "sec")
        shown = []
        self.store.login_blocking(shown.append, sleep=lambda s: None)
        self.assertEqual(shown[0]["user_code"], "abcd1234")
        self.assertEqual(self.store.token(), "AT1")
        self.assertEqual(self.store.info()["source"], "oauth")
        if os.name != "nt":                                   # в Windows права доступа задаются списками ACL профиля, а не chmod
            self.assertEqual(os.stat(self.store.path).st_mode & 0o777, 0o600)
        # новый объект (как другой процесс) видит тот же токен
        self.assertEqual(auth.TokenStore(self.cfg).token(), "AT1")

    def test_wrong_secret_and_refresh(self):
        self.store.set_app("cid", "wrong")
        with self.assertRaises(auth.AuthError):
            self.store.login_blocking(lambda js: None, sleep=lambda s: None)
        self.store.set_app("cid", "sec")
        self.oa.polls = 0
        self.store.login_blocking(lambda js: None, sleep=lambda s: None)
        self.assertTrue(self.store.refresh())
        self.assertEqual(self.store.token(), "AT2")
        self.store.logout()
        self.assertEqual(self.store.token(), "test")       # вернулись к token_file

    def test_pkce_login_without_secret(self):
        import base64, hashlib
        self.store.set_app("cid")                                  # пароля приложения нет
        self.assertTrue(self.store.info()["app_configured"])
        self.assertFalse(self.store.info()["has_secret"])
        shown = []
        self.store.login_blocking(shown.append, sleep=lambda s: None)   # device flow работает и без пароля
        self.assertEqual(self.store.token(), "AT1")
        self.store.logout()
        url, verifier = self.store.pkce_start()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual((q["response_type"], q["client_id"], q["code_challenge_method"]), (["code"], ["cid"], ["S256"]))
        ch = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(q["code_challenge"], [ch])
        self.assertNotIn("client_secret", url)
        with self.assertRaises(auth.AuthError):
            self.store.pkce_finish("WRONG", verifier)
        self.store.pkce_finish(" CODE1 ", verifier)
        self.assertEqual(self.store.token(), "AT1")
        token_posts = [f for path, f in self.oa.log if path == "/token"]
        self.assertTrue(all("client_secret" not in f for f in token_posts))
        self.assertEqual(self.store.info()["source"], "oauth")
        self.assertTrue(self.store.refresh())                       # обновление тоже без пароля
        self.assertEqual(self.store.token(), "AT2")

    def test_use_secret_off_ignores_secret(self):
        self.store.set_app("cid", "sec")
        self.assertTrue(self.store.info()["has_secret"])
        self.cfg["oauth_use_secret"] = False
        st = auth.TokenStore(self.cfg)
        self.assertEqual(st.app(), ("cid", ""))
        url, verifier = st.pkce_start()
        st.pkce_finish("CODE1", verifier)
        ok, msg = st.refresh_report()
        self.assertTrue(ok, msg)
        self.assertIn("без пароля", msg)
        self.assertTrue(all("client_secret" not in f for path, f in self.oa.log if path == "/token"))
        self.assertEqual(st.token(), "AT2")

    def test_default_client_id_from_config(self):
        self.cfg["oauth_client_id"] = "cid"
        st = auth.TokenStore(self.cfg)
        self.assertEqual(st.info()["client_id"], "cid")
        url, _ = st.pkce_start()
        self.assertIn("client_id=cid", url)

    def test_unauthorized_triggers_refresh(self):
        self.store.set_app("cid", "sec")
        self.store.login_blocking(lambda js: None, sleep=lambda s: None)
        self.fake.put("/a/x.txt", b"1")
        api = __import__("ydsync.api", fromlist=["Api"]).Api(self.cfg)
        self.assertEqual(api.token, "AT1")
        self.fake.reject_token = "AT1"                      # облако считает AT1 недействительным
        self.assertEqual(api.list_dir("/")[0]["name"], "a")
        self.assertEqual(api.token, "AT2")


class TestMove(Base):
    def fill(self, root):
        for p, data in (("a/f1.txt", b"one"), ("a/sub/f2.bin", b"x" * 5000), ("b/g.txt", b"g")):
            fp = os.path.join(root, p)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "wb") as f:
                f.write(data)
            os.utime(fp, (1_700_000_000, 1_700_000_000))

    def test_rename(self):
        old, new = os.path.join(self.tmp, "o"), os.path.join(self.tmp, "n", "m")
        self.fill(old)
        st = {}
        mover.move(old, new, st)
        self.assertEqual(st["mode"], "rename")
        self.assertFalse(os.path.exists(old))
        self.assertEqual(open(os.path.join(new, "a/sub/f2.bin"), "rb").read(), b"x" * 5000)

    def test_copy_across_devices_and_resume(self):
        old, new = os.path.join(self.tmp, "o"), os.path.join(self.tmp, "n")
        self.fill(old)
        real = os.rename

        def exdev(a, b):
            raise OSError(errno.EXDEV, "cross-device")
        os.rename = exdev
        try:
            st = {}
            mover.move(old, new, st)
        finally:
            os.rename = real
        self.assertEqual(st["mode"], "copy")
        self.assertEqual(st["done"], st["total"])
        self.assertFalse(os.path.exists(old))
        self.assertEqual(os.stat(os.path.join(new, "a/f1.txt")).st_mtime, 1_700_000_000)
        self.assertEqual(sorted(os.listdir(new)), ["a", "b"])

    def test_checks(self):
        o = os.path.join(self.tmp, "o")
        self.fill(o)
        with self.assertRaises(mover.MoveError):
            mover.check(o, o)
        with self.assertRaises(mover.MoveError):
            mover.check(o, os.path.join(o, "inner"))
        busy = os.path.join(self.tmp, "busy")
        os.makedirs(busy)
        open(os.path.join(busy, "x"), "w").close()
        with self.assertRaises(mover.MoveError):
            mover.check(o, busy)


class TestWebAuthMove(Base):
    def setUp(self):
        super().setUp()
        import logging
        logging.getLogger("ydsync").setLevel(logging.INFO)
        self.oa = FakeOAuth()
        self.oa.approve_after = 1
        self.cfg.update(oauth_base=self.oa.base, web_host="127.0.0.1", web_port=0, poll_seconds=1)
        self.make()
        self.srv, self.app = web.start(self.cfg, self.eng, self.db, self.sel, self.eng.api)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.restarted = threading.Event()
        self.app.restart_fn = self.restarted.set
        self.cp = os.path.join(self.tmp, "config.toml")
        with open(self.cp, "w", encoding="utf-8") as f:
            f.write('mirror_root = "%s"\n' % self.cfg["mirror_root"])
        self.app.config_path = self.cp

    def tearDown(self):
        self.srv.shutdown()
        self.oa.srv.shutdown()
        super().tearDown()

    def call(self, path, body=None):
        req = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(),
                                     headers={"X-YD": "1"}, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_login_flow(self):
        code, js = self.call("/api/auth")
        self.assertEqual((js["source"], js["app_configured"]), ("token_file", False))
        self.assertEqual(self.call("/api/auth/start", {})[0], 400)
        self.call("/api/auth/app", {"client_id": "cid", "client_secret": "sec"})
        code, js = self.call("/api/auth/start", {})
        self.assertEqual(js["user_code"], "abcd1234")
        # опрос идёт каждые >=2 с; дожидаемся успеха
        deadline = time.time() + 15
        while time.time() < deadline and self.call("/api/auth")[1]["flow"]["state"] != "ok":
            time.sleep(0.3)
        info = self.call("/api/auth")[1]
        self.assertEqual((info["flow"]["state"], info["source"]), ("ok", "oauth"))
        self.assertNotIn("client_secret", json.dumps(info))
        self.call("/api/auth/logout", {})
        self.assertEqual(self.call("/api/auth")[1]["source"], "token_file")

    def test_web_device_flow_with_secret(self):
        self.call("/api/auth/app", {"client_id": "cid", "client_secret": "sec"})
        code, js = self.call("/api/auth/start", {})
        self.assertEqual((js["mode"], js["user_code"]), ("device", "abcd1234"))
        deadline = time.time() + 15
        while time.time() < deadline and self.call("/api/auth")[1]["flow"]["state"] != "ok":
            time.sleep(0.3)
        self.assertEqual(self.call("/api/auth")[1]["flow"]["state"], "ok")

    def test_no_secret_goes_to_code_flow(self):
        self.oa.require_secret = True              # как у настоящего Яндекса для AsustorDisk
        self.call("/api/auth/app", {"client_id": "cid"})
        code, js = self.call("/api/auth/start", {})
        self.assertEqual(js["mode"], "code")
        self.assertEqual(self.call("/api/auth/code", {"code": "CODE1"})[0], 200)

    def test_web_code_flow_fallback(self):
        self.oa.fail_device = True                      # Яндекс не принял device flow: запасной вариант
        self.call("/api/auth/app", {"client_id": "cid", "client_secret": "sec"})
        code, js = self.call("/api/auth/start", {})
        self.assertEqual((js["mode"], "code_challenge" in js["url"]), ("code", True))
        self.assertEqual(self.call("/api/auth/code", {"code": "nope"})[0], 400)
        self.assertEqual(self.call("/api/auth")[1]["flow"]["state"], "error")
        self.call("/api/auth/start", {})
        self.assertEqual(self.call("/api/auth/code", {"code": "CODE1"})[0], 200)
        info = self.call("/api/auth")[1]
        self.assertEqual((info["flow"]["state"], info["source"]), ("ok", "oauth"))

    def test_mirror_change_requires_decision(self):
        old = self.cfg["mirror_root"]
        os.makedirs(os.path.join(old, "d"))
        open(os.path.join(old, "d", "f.txt"), "w").write("hi")
        new = os.path.join(self.tmp, "newplace")
        code, js = self.call("/api/settings", {"values": {"mirror_root": new}})
        self.assertEqual(code, 400)
        self.assertEqual(cfgmod.load(self.cp)["mirror_root"], old)               # ничего не изменилось
        # «не переносить»: только конфиг, нужен перезапуск
        code, js = self.call("/api/settings", {"values": {"mirror_root": new}, "mirror_action": "keep"})
        self.assertEqual((code, js["restart_required"], js["moving"]), (200, ["mirror_root"], False))
        self.assertTrue(os.path.exists(os.path.join(old, "d", "f.txt")))
        self.assertEqual(cfgmod.load(self.cp)["mirror_root"], new)

    def test_mirror_move(self):
        old = self.cfg["mirror_root"]
        os.makedirs(os.path.join(old, "d"))
        open(os.path.join(old, "d", "f.txt"), "w").write("hi")
        new = os.path.join(self.tmp, "moved")
        code, js = self.call("/api/settings", {"values": {"mirror_root": new}, "mirror_action": "move"})
        self.assertEqual((code, js["moving"]), (200, True))
        self.assertTrue(self.restarted.wait(10))
        self.assertEqual(open(os.path.join(new, "d", "f.txt")).read(), "hi")
        self.assertFalse(os.path.exists(old))
        self.assertEqual(cfgmod.load(self.cp)["mirror_root"], new)
        self.assertEqual(self.call("/api/status")[1]["move"]["state"], "done")

    def test_mirror_move_bad_target_changes_nothing(self):
        old = self.cfg["mirror_root"]
        os.makedirs(old, exist_ok=True)
        code, js = self.call("/api/settings", {"values": {"mirror_root": old + "/inner", "download_workers": "7"},
                                               "mirror_action": "move"})
        self.assertEqual(code, 400)
        self.assertNotEqual(self.cfg["download_workers"], 7)


if __name__ == "__main__":
    unittest.main()
