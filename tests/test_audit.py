"""Исправления по техническому аудиту (0.47.0): токен, повторы запросов, лимиты веб-сервера, архив, база состояния."""
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ydsync import api as apimod, archive, auth, config as cfgmod, web  # noqa: E402
from ydsync.db import DB  # noqa: E402


def mkstore(d):
    cfg = dict(cfgmod.DEFAULTS)
    cfg.update(state_dir=d, token_file=os.path.join(d, "none"))
    return auth.TokenStore(cfg)


class TestRefreshSerialized(unittest.TestCase):
    def test_parallel_401_refresh_once(self):
        with tempfile.TemporaryDirectory() as d:
            st = mkstore(d)
            calls = []

            def fake_refresh():
                calls.append(1)
                time.sleep(0.2)
                st.d["access_token"] = "new"
                st._write()
                return True
            st.refresh = fake_refresh              # type: ignore[method-assign]
            st.d["access_token"] = "old"
            st._write()
            res = []
            ths = [threading.Thread(target=lambda: res.append(st.try_refresh("old"))) for _ in range(6)]
            [t.start() for t in ths]
            [t.join() for t in ths]
            self.assertEqual(len(calls), 1)
            self.assertEqual(res, [True] * 6)        # остальные потоки видят уже новый токен и не получают отказ

    def test_token_tmp_is_unique_and_removed(self):
        with tempfile.TemporaryDirectory() as d:
            st = mkstore(d)
            st.d = {"access_token": "x"}
            st._write()
            self.assertEqual(sorted(os.listdir(d)), ["oauth.json"])
            self.assertEqual(oct(os.stat(os.path.join(d, "oauth.json")).st_mode & 0o777), "0o600")


class TestAmbiguousMove(unittest.TestCase):
    def mk(self, call, meta):
        a = apimod.Api.__new__(apimod.Api)
        a.base = "http://x"
        a._call = call                                # type: ignore[method-assign]
        a.meta = meta                                 # type: ignore[method-assign]
        a._op_wait = lambda js, **k: None             # type: ignore[method-assign]
        return a

    def test_lost_reply_then_404_means_moved(self):
        def call(m, u, tolerate=(), retried=None):
            retried.append("TimeoutError")
            return 404, {}
        a = self.mk(call, lambda p: {"type": "file"} if p == "/b" else None)
        a.move("/a", "/b")                            # без исключения: первая попытка прошла

    def test_404_without_retry_is_error(self):
        def call(m, u, tolerate=(), retried=None):
            return 404, {}
        a = self.mk(call, lambda p: None)
        with self.assertRaises(apimod.ApiError):
            a.move("/a", "/b")

    def test_retry_but_state_not_matching_is_error(self):
        def call(m, u, tolerate=(), retried=None):
            retried.append(500)
            return 404, {}
        a = self.mk(call, lambda p: {"type": "file"})           # источник на месте: перемещения не было
        with self.assertRaises(apimod.ApiError):
            a.move("/a", "/b")


class TestWebLimits(unittest.TestCase):
    def test_connection_limit_gives_503_and_frees_slot(self):
        class H(web.BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(1.5)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = web._Limited(("127.0.0.1", 0), H)
        srv.max_conn = 1
        srv.queue_wait = 0.3
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            s1 = socket.create_connection(("127.0.0.1", port))
            s1.sendall(b"GET / HTTP/1.0\r\n\r\n")
            time.sleep(0.3)
            s2 = socket.create_connection(("127.0.0.1", port))
            s2.settimeout(8)
            self.assertIn(b"503", s2.recv(100))
            self.assertIn(b"200", s1.recv(100))
            time.sleep(0.3)
            s3 = socket.create_connection(("127.0.0.1", port))      # слот освободился
            s3.sendall(b"GET / HTTP/1.0\r\n\r\n")
            s3.settimeout(8)
            self.assertIn(b"200", s3.recv(100))
        finally:
            srv.shutdown()

    def test_handler_has_read_timeout(self):
        h = web.make_handler(object(), "u", "p")
        self.assertEqual(h.timeout, 120)


class TestArchiveSymlink(unittest.TestCase):
    def test_symlink_in_middle_of_path_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            arch, outside = os.path.join(d, "arch"), os.path.join(d, "outside")
            os.makedirs(arch)
            os.makedirs(outside)
            open(os.path.join(outside, "f.txt"), "w").close()
            os.symlink(outside, os.path.join(arch, "2026-01-01"))

            class E:
                archive_root = arch
            with self.assertRaises(ValueError):
                archive.safe_abs(E, "2026-01-01/f.txt")
            os.makedirs(os.path.join(arch, "ok"))
            self.assertEqual(archive.safe_abs(E, "ok/x.txt")[0], os.path.join(arch, "ok", "x.txt"))


class TestStateCheck(unittest.TestCase):
    def test_quick_check_ok_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            db = DB(os.path.join(d, "cloud.db"), 16, os.path.join(d, "state.db"), os.path.join(d, "events.db"))
            self.assertTrue(db.check_state())
            bad = os.path.join(d, "bad.db")
            with open(bad, "wb") as f:
                f.write(b"garbage-garbage-garbage" * 200)
            db.state_path = bad
            with self.assertLogs("ydsync", "ERROR"):
                self.assertFalse(db.check_state())


class TestPackageExtract(unittest.TestCase):
    def _tar(self, d, items):
        import io
        import tarfile
        p = os.path.join(d, "x.tar")
        with tarfile.open(p, "w") as t:
            for name, kind, data in items:
                ti = tarfile.TarInfo(name)
                if kind == "sym":
                    ti.type, ti.linkname = tarfile.SYMTYPE, data
                    t.addfile(ti)
                else:
                    ti.size = len(data)
                    t.addfile(ti, io.BytesIO(data))
        return p

    def test_symlink_parent_and_escaping_link_are_refused(self):
        import tarfile
        from ydsync import updater
        with tempfile.TemporaryDirectory() as d:
            dest, outside = os.path.join(d, "dest"), os.path.join(d, "outside")
            os.makedirs(dest)
            os.makedirs(outside)
            p = self._tar(d, [("bin", "sym", outside), ("evil", "sym", "../outside"), ("ok", "sym", "lib/x"),
                              ("bin/ydsync-run", "reg", b"x")])
            with tarfile.open(p) as t:
                res = {m.name: updater._member_safe(dest, os.path.normpath(m.name), m) for m in t}
            self.assertEqual(res, {"bin": False, "evil": False, "ok": True, "bin/ydsync-run": True})
            os.symlink(outside, os.path.join(dest, "bin"))        # родитель уже стал ссылкой: файл под ним нельзя
            with tarfile.open(p) as t:
                m = [m for m in t if m.name == "bin/ydsync-run"][0]
            self.assertFalse(updater._member_safe(dest, "bin/ydsync-run", m))


class TestArchiveDirLink(unittest.TestCase):
    def test_last_component_dir_symlink_refused(self):
        with tempfile.TemporaryDirectory() as d:
            arch, outside = os.path.join(d, "arch"), os.path.join(d, "outside")
            os.makedirs(arch)
            os.makedirs(outside)
            os.symlink(outside, os.path.join(arch, "link"))

            class E:
                archive_root = arch
            with self.assertRaises(ValueError):
                archive.safe_abs(E, "link")


if __name__ == "__main__":
    unittest.main()
