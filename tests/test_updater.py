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
            self.assertFalse(u.view()["can_install"])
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
        u.state.update(latest="9.9.9", asset={"name": "p.deb", "browser_download_url": "u", "size": 3})
        fake = mock.Mock(returncode=126, stderr="Error executing command as another user: Not authorized", stdout="")
        with mock.patch.object(U, "_get", lambda *a, **k: Resp(b"abc")), mock.patch.object(U.shutil, "which", lambda n: "/usr/bin/" + n), \
                mock.patch.object(U.subprocess, "run", return_value=fake):
            u._install("deb")
        self.assertTrue(u.cmd.startswith("sudo apt install "))
        self.assertIn("поставь в терминале", u.msg)
        self.assertEqual(u.busy, "")
