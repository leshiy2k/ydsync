import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ydsync import updater as U  # noqa: E402


class FakeDb:
    def __init__(self):
        self.m = {}

    def meta_get(self, k, d=None):
        return self.m.get(k, d)

    def meta_set(self, k, v):
        self.m[k] = v


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


RELEASE = {"tag_name": "v9.9.9", "html_url": "https://example/r", "body": "что нового",
           "assets": [{"name": "ydsync_9.9.9_all.deb", "browser_download_url": "https://example/a.deb", "size": 3},
                      {"name": "ydsync-9.9.9-1.noarch.rpm", "browser_download_url": "https://example/a.rpm", "size": 3},
                      {"name": "ydsync-9.9.9-windows-setup.exe", "browser_download_url": "https://example/a.exe", "size": 3},
                      {"name": "ydsync-9.9.9-macos.dmg", "browser_download_url": "https://example/a.dmg", "size": 3}]}


class TestUpdater(unittest.TestCase):
    def mk(self, **cfg):
        return U.Updater(dict(cfg), FakeDb(), restart=lambda: None)

    def test_versions(self):
        self.assertTrue(U.is_newer("0.28.0", "0.27.6"))
        self.assertTrue(U.is_newer("v0.10.0", "0.9.9"))
        self.assertFalse(U.is_newer("0.27.6", "0.27.6"))
        self.assertFalse(U.is_newer("", "0.27.6"))
        self.assertFalse(U.is_newer("мусор", "0.27.6"))

    def test_check_picks_asset_by_kind_and_persists(self):
        u = self.mk()
        for kind, name in (("deb", ".deb"), ("rpm", ".rpm"), ("windows", "windows-setup.exe"), ("macos", ".dmg")):
            with mock.patch.object(U, "_get", lambda *a, **k: Resp(json.dumps(RELEASE).encode())), \
                    mock.patch.object(U, "install_kind", lambda k=kind: k):
                v = u.check()
            self.assertTrue(v["available"])
            self.assertTrue(v["asset"].endswith(name), (kind, v["asset"]))
        self.assertIn("update_state", u.db.m)
        u2 = U.Updater({}, u.db)
        self.assertEqual(u2.state["latest"], "9.9.9")                # состояние пережило перезапуск

    def _ready(self, kind="windows", digest="sha256:" + "0" * 64, **cfg):
        u = self.mk(update_auto=True, **cfg)
        u.state.update(latest="9.9.9", checked=1.0, error="",
                       asset={"name": "x", "browser_download_url": "https://e/x", "size": 3, "digest": digest})
        calls = []
        u.install = lambda: (calls.append(1), (True, "ok"))[1]
        patch = mock.patch.object(U, "install_kind", lambda: kind)
        patch.start()
        self.addCleanup(patch.stop)
        return u, calls

    def test_interval_is_configurable_and_has_floor(self):
        u = self.mk(update_check_minutes=60)
        n = []
        u.check = lambda: n.append(1)
        u.state["checked"] = 10000.0
        u.tick(now=10000.0 + 59 * 60)
        self.assertEqual(n, [])                                    # час ещё не прошёл
        u.tick(now=10000.0 + 61 * 60)
        self.assertEqual(n, [1])
        self.assertEqual(self.mk(update_check_minutes=1).interval(), 600)          # меньше 10 минут нельзя
        self.assertEqual(self.mk().interval(), 86400)                              # по умолчанию сутки
        off = self.mk(update_check=False)
        off.check = lambda: n.append(2)
        off.tick(now=1e12)
        self.assertEqual(n, [1])                                                   # проверка выключена

    def test_check_retried_sooner_after_error(self):
        u = self.mk(update_check_minutes=1440)
        n = []
        u.check = lambda: n.append(1)
        u.state.update(checked=1000.0, error="нет сети")
        u.tick(now=1000.0 + 1700)
        self.assertEqual(n, [])
        u.tick(now=1000.0 + 1800)
        self.assertEqual(n, [1])                                                   # после ошибки через 30 минут, а не сутки

    def test_auto_install_conditions_and_retry_limits(self):
        u, calls = self._ready("windows")
        B = 1.7e9
        with mock.patch.object(U, "__version__", "0.1.0"):
            self.assertTrue(u.auto_install(now=B))
            self.assertEqual(len(calls), 1)
            self.assertFalse(u.auto_install(now=B + 3600))                    # пауза 6 часов между попытками
            self.assertTrue(u.auto_install(now=B + 6 * 3600 + 1))
            self.assertTrue(u.auto_install(now=B + 12 * 3600 + 2))
            self.assertFalse(u.auto_install(now=B + 24 * 3600))               # третья попытка последняя
            self.assertEqual(len(calls), 3)
            self.assertIn("9.9.9", json.loads(u.db.m["update_auto_state"]))        # переживёт перезапуск

            v, c = self._ready("windows", digest="")
            self.assertFalse(v.auto_install(now=1e9))                              # без контрольной суммы сам не ставит
            d, c = self._ready("deb")
            self.assertFalse(d.auto_install(now=1e9))                              # для пакетов нужен пароль администратора
            off, c = self._ready("macos")
            off.cfg["update_auto"] = False
            self.assertFalse(off.auto_install(now=1e9))
            g, c = self._ready("windows")
            g.auto_guard = lambda: False
            self.assertFalse(g.auto_install(now=1e9))                              # идёт перенос зеркала
            self.assertEqual(c, [])

    def test_auto_docker_needs_portainer(self):
        u, calls = self._ready("docker")
        with mock.patch.object(U, "__version__", "0.1.0"):
            self.assertFalse(u.auto_install(now=1e9))                              # Portainer не настроен
            u.cfg.update(update_portainer_url="https://nas:9443", update_portainer_token="t")
            self.assertTrue(u.auto_install(now=1e9))                               # контрольная сумма для Docker не нужна

    def test_check_error_keeps_old_state(self):
        u = self.mk()
        with mock.patch.object(U, "_get", side_effect=OSError("нет сети")):
            v = u.check()
        self.assertIn("нет сети", v["error"])
        self.assertFalse(v["available"])

    def test_can_install_rules(self):
        u = self.mk()
        u.state.update(latest="9.9.9", asset={"name": "x.deb", "browser_download_url": "u", "size": 1})
        with mock.patch.object(U, "install_kind", lambda: "deb"):
            self.assertTrue(u.view()["can_install"])
        with mock.patch.object(U, "install_kind", lambda: "macos"):
            self.assertFalse(u.view()["can_install"])          # не собранное приложение
        with mock.patch.object(U, "install_kind", lambda: "macos"), mock.patch.object(U, "mac_app_path", lambda: "/Applications/ydsync.app"):
            self.assertTrue(u.view()["can_install"])
        with mock.patch.object(U, "install_kind", lambda: "docker"):
            self.assertFalse(u.view()["can_install"])
            u.cfg["update_webhook"] = "https://portainer/api/stacks/webhooks/x"
            self.assertTrue(u.view()["can_install"])
        u.state["latest"] = "0.0.1"
        with mock.patch.object(U, "install_kind", lambda: "deb"):
            self.assertFalse(u.view()["can_install"])
            ok, _ = u.install()
            self.assertFalse(ok)

    def test_docker_webhook_called(self):
        u = self.mk(update_webhook="https://portainer/hook")
        u.state.update(latest="9.9.9")
        calls = []
        with mock.patch.object(U, "install_kind", lambda: "docker"), \
                mock.patch.object(U.urllib.request, "urlopen", lambda req, timeout=0: calls.append((req.full_url, req.method)) or Resp(b"")):
            u._install("docker")
        self.assertEqual(calls, [("https://portainer/hook", "POST")])
        self.assertIn("Portainer", u.msg)

    def test_download_checks_digest(self):
        data = b"abc"
        u = self.mk()
        good = {"name": "p.deb", "browser_download_url": "u", "size": 3, "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
        with mock.patch.object(U, "_get", lambda *a, **k: Resp(data)):
            path = u._download(good)
            self.assertEqual(open(path, "rb").read(), data)
            with self.assertRaises(RuntimeError):
                u._download(dict(good, digest="sha256:" + "0" * 64))

    def test_deb_install_failure_gives_manual_command(self):
        u = self.mk()
        u.state.update(latest="9.9.9", asset={"name": "p.deb", "browser_download_url": "u", "size": 3,
                                              "digest": "sha256:" + hashlib.sha256(b"abc").hexdigest()})
        fake = mock.Mock(returncode=126, stderr="Error executing command as another user: Not authorized", stdout="")
        with mock.patch.object(U, "_get", lambda *a, **k: Resp(b"abc")), mock.patch.object(U.shutil, "which", lambda n: "/usr/bin/" + n), \
                mock.patch.object(U.subprocess, "run", return_value=fake):
            u._install("deb")
        self.assertTrue(u.cmd.startswith("sudo apt install "))
        self.assertIn("поставь в терминале", u.msg)
        self.assertEqual(u.busy, "")


class TestPortainerApi(unittest.TestCase):
    def test_redeploy_through_api(self):
        u = U.Updater({"update_portainer_url": "https://nas:9443/", "update_portainer_token": "tok",
                       "update_portainer_stack": "ydsync"}, FakeDb(), restart=lambda: None)
        u.state.update(latest="9.9.9")
        calls = []

        def fake(req, timeout=0, context=None):
            calls.append((req.method, req.full_url, req.headers.get("X-api-key"), req.data))
            if req.full_url.endswith("/api/stacks"):
                return Resp(json.dumps([{"Id": 7, "Name": "other", "EndpointId": 1},
                                        {"Id": 5, "Name": "ydsync", "EndpointId": 2, "Env": [{"name": "TZ", "value": "UTC-5"}]}]).encode())
            if req.full_url.endswith("/api/stacks/5/file"):
                return Resp(json.dumps({"StackFileContent": "services: {}"}).encode())
            raise ConnectionResetError("контейнер заменён")
        with mock.patch.object(U, "install_kind", lambda: "docker"), mock.patch.object(U.urllib.request, "urlopen", fake):
            self.assertTrue(u.view()["can_install"])
            u._install("docker")
        put = calls[-1]
        self.assertEqual((put[0], put[1]), ("PUT", "https://nas:9443/api/stacks/5?endpointId=2"))
        self.assertEqual(put[2], "tok")
        body = json.loads(put[3])
        self.assertTrue(body["pullImage"])
        self.assertEqual(body["stackFileContent"], "services: {}")
        self.assertEqual(body["env"], [{"name": "TZ", "value": "UTC-5"}])
        self.assertIn("Portainer", u.msg)

    def test_missing_stack_reports_error(self):
        u = U.Updater({"update_portainer_url": "http://nas:9000", "update_portainer_token": "t"}, FakeDb())
        with mock.patch.object(U.urllib.request, "urlopen", lambda req, timeout=0, context=None: Resp(b"[]")):
            u._install("docker")
        self.assertIn("нет стека", u.msg)
        self.assertEqual(u.busy, "")


class TestPortainerCa(unittest.TestCase):
    def _ctx(self, **cfg):
        u = U.Updater(dict({"update_portainer_url": "https://nas:9443/", "update_portainer_token": "t"}, **cfg), FakeDb(), restart=lambda: None)
        seen = []

        def fake(req, timeout=0, context=None):
            seen.append(context)
            raise RuntimeError("stop")
        with mock.patch.object(U.urllib.request, "urlopen", fake):
            try:
                u._portainer_update()
            except RuntimeError:
                pass
        return seen[0]

    def test_ca_file_turns_verification_on(self):
        import ssl
        with mock.patch("ssl.create_default_context") as m:
            m.return_value = ssl.create_default_context()
            self._ctx(update_portainer_ca="/x/ca.crt", update_portainer_insecure=True)
            m.assert_called_with(cafile="/x/ca.crt")

    def test_insecure_without_ca_does_not_verify(self):
        import ssl
        self.assertEqual(self._ctx(update_portainer_insecure=True).verify_mode, ssl.CERT_NONE)


class TestAdmUpdate(unittest.TestCase):
    def make_apk(self, d):
        import subprocess
        src = os.path.join(d, "src")
        for sub in ("CONTROL", "bin", "lib"):
            os.makedirs(os.path.join(src, sub))
        open(os.path.join(src, "CONTROL", "config.json"), "w").write(
            '{"general": {"package": "ydsync", "version": "9.9.9", "architecture": "x86-64"}}')
        open(os.path.join(src, "CONTROL", "start-stop.sh"), "w").write("#!/bin/sh\n")
        open(os.path.join(src, "bin", "ydsync-run"), "w").write("new")
        open(os.path.join(src, "lib", "x.py"), "w").write("new")
        apk = os.path.join(d, "t.apk")
        subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "packaging", "nas", "mk_apk.py"), src, apk],
                       check=True, capture_output=True)
        return apk

    def test_in_place_replace_keeps_nothing_old_and_updates_control(self):
        import shutil
        d = tempfile.mkdtemp()
        try:
            apk = self.make_apk(d)
            root = os.path.join(d, "AppCentral", "ydsync")
            os.makedirs(os.path.join(root, "bin"))
            open(os.path.join(root, "bin", "ydsync-run"), "w").write("old")
            open(os.path.join(root, "stale"), "w").write("x")
            with mock.patch.object(U, "adm_root", return_value=root):
                U.Updater({}, FakeDb())._install_adm(apk)
            self.assertEqual(sorted(os.listdir(root)), ["CONTROL", "bin", "lib"])
            self.assertEqual(open(os.path.join(root, "bin", "ydsync-run")).read(), "new")
            self.assertIn("start-stop.sh", os.listdir(os.path.join(root, "CONTROL")))
            self.assertFalse(os.path.exists(root + ".old") or os.path.exists(root + ".new"))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_kind_and_asset(self):
        p = "/usr/local/AppCentral/ydsync/lib/ydsync/updater.py"
        with mock.patch.object(U, "__file__", p), mock.patch("os.path.exists", return_value=False):
            self.assertEqual(U.adm_root(), "/usr/local/AppCentral/ydsync")
        a = U.pick_asset([{"name": "ydsync_0.41.4_x86-64.apk"}, {"name": "x.deb"}], "adm")
        self.assertEqual(a["name"], "ydsync_0.41.4_x86-64.apk")
