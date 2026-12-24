import os
import plistlib
import sys
import unittest
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ydsync import autostart  # noqa: E402

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class TestAutostartFiles(unittest.TestCase):
    def test_task_xml_is_valid_and_restarts_on_failure(self):
        x = autostart.task_xml(["C:\\Program Files\\Python 3\\pythonw.exe", "-m", "ydsync", "daemon"], user="PC\\Иван")
        root = ET.fromstring(x.encode("utf-8").split(b"?>", 1)[1])         # объявление UTF-16 для разбора отбрасываем
        self.assertEqual(root.find("t:Triggers/t:LogonTrigger/t:UserId", NS).text, "PC\\Иван")
        self.assertEqual(root.find("t:Settings/t:ExecutionTimeLimit", NS).text, "PT0S")
        self.assertEqual(root.find("t:Settings/t:RestartOnFailure/t:Interval", NS).text, "PT1M")
        self.assertEqual(root.find("t:Actions/t:Exec/t:Command", NS).text, "C:\\Program Files\\Python 3\\pythonw.exe")
        self.assertEqual(root.find("t:Actions/t:Exec/t:Arguments", NS).text, "-m ydsync daemon")

    def test_task_xml_escapes_special_characters(self):
        x = autostart.task_xml(["C:\\a&b\\py.exe", "-m", "ydsync", "daemon"], user="D\\u<1>")
        root = ET.fromstring(x.encode("utf-8").split(b"?>", 1)[1])
        self.assertEqual(root.find("t:Actions/t:Exec/t:Command", NS).text, "C:\\a&b\\py.exe")
        self.assertEqual(root.find("t:Principals/t:Principal/t:UserId", NS).text, "D\\u<1>")

    def test_launchd_plist(self):
        d = plistlib.loads(autostart.launchd_plist(["/usr/bin/python3", "-m", "ydsync", "daemon"], log="/tmp/y.log"))
        self.assertEqual(d["Label"], autostart.LABEL)
        self.assertTrue(d["RunAtLoad"])
        self.assertEqual(d["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(d["ProgramArguments"][-1], "daemon")

    def test_winsw_xml_has_no_password_and_restarts(self):
        x = autostart.winsw_xml(["C:\\Py\\pythonw.exe", "-m", "ydsync", "daemon"], user="PC\\u", config="C:\\Users\\u\\AppData\\Roaming\\ydsync\\config.toml")
        root = ET.fromstring(x)
        self.assertEqual(root.find("id").text, "ydsync")
        self.assertEqual(root.find("serviceaccount/username").text, "PC\\u")
        self.assertIsNone(root.find("serviceaccount/password"))
        self.assertEqual(root.find("onfailure").get("action"), "restart")
        self.assertEqual(root.find("arguments").text, "-m ydsync daemon")
        self.assertIn("YDSYNC_CONFIG", [e.get("name") for e in root.findall("env")])

    def test_cli_service_config_prints_xml(self):
        import io
        import contextlib
        from ydsync import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.main(["autostart", "service-config"])
        self.assertEqual(rc, 0)
        self.assertIn("<service>", buf.getvalue())


@unittest.skipUnless(sys.platform == "win32", "задание Планировщика есть только в Windows")
class TestWindowsTask(unittest.TestCase):
    def test_create_query_delete(self):
        name = "ydsync-test-%d" % os.getpid()
        try:
            ok, msg = autostart._win_on(name)
            self.assertTrue(ok, msg)
            ok, msg = autostart._win_status(name)
            self.assertTrue(ok, msg)
        finally:
            ok, msg = autostart._win_off(name)
        self.assertTrue(ok, msg)
        self.assertFalse(autostart._win_status(name)[0])



class TestTrayAutostart(unittest.TestCase):
    def test_tray_command_and_plist(self):
        from ydsync import autostart
        cmd = autostart.tray_command()
        self.assertEqual(cmd[-3:], ["-m", "ydsync.tray", "--minimized"])
        self.assertEqual(cmd[0], autostart.daemon_command()[0])

    def test_mac_tray_command_uses_bundle_not_resources(self):
        from unittest import mock
        from ydsync import autostart
        exe = "/Applications/ydsync.app/Contents/MacOS/ydsync-tray"
        for e in (exe, "/Applications/ydsync.app/Contents/Resources/app/ydsync-daemon"):
            with mock.patch.object(autostart.sys, "platform", "darwin"), mock.patch.object(autostart.sys, "executable", e), \
                    mock.patch.object(autostart.sys, "frozen", True, create=True), \
                    mock.patch.object(autostart.os.path, "realpath", lambda p: p):
                self.assertEqual(autostart.tray_command(),
                                 ["/usr/bin/open", "-g", "-a", "/Applications/ydsync.app", "--args", "--minimized"])

    def test_restart_self_spawns_on_windows_without_service(self):
        from unittest import mock
        from ydsync import autostart
        with mock.patch.object(autostart.os, "name", "nt"), mock.patch.object(autostart.os, "_exit") as ex, \
                mock.patch.object(autostart.subprocess, "Popen") as po, \
                mock.patch.dict(autostart.os.environ, {}, clear=False):
            autostart.os.environ.pop("YDSYNC_SUPERVISED", None)
            autostart.restart_self()
        self.assertEqual(po.call_args.kwargs["env"]["YDSYNC_WAIT_PID"], str(os.getpid()))
        ex.assert_called_once_with(3)

    def test_restart_self_only_exits_under_supervisor(self):
        from unittest import mock
        from ydsync import autostart
        with mock.patch.object(autostart.os, "name", "nt"), mock.patch.object(autostart.os, "_exit") as ex, \
                mock.patch.object(autostart.subprocess, "Popen") as po, \
                mock.patch.dict(autostart.os.environ, {"YDSYNC_SUPERVISED": "1"}):
            autostart.restart_self()
        po.assert_not_called()
        ex.assert_called_once_with(3)

    def test_wait_old_daemon_waits_for_pid(self):
        from unittest import mock
        from ydsync import autostart
        seq = iter([True, True, False])
        with mock.patch.dict(autostart.os.environ, {"YDSYNC_WAIT_PID": "4242"}), \
                mock.patch.object(autostart, "pid_alive", lambda p: next(seq)), mock.patch.object(autostart.time, "sleep"):
            autostart.wait_old_daemon(5)
            self.assertNotIn("YDSYNC_WAIT_PID", autostart.os.environ)

    def test_file_log_written_on_windows(self):
        import logging
        import tempfile
        from unittest import mock
        from ydsync import cli
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli.os, "name", "nt"):
            h = cli.setup_file_log({"state_dir": d})
            try:
                logging.getLogger("ydsync").warning("проверка журнала")
                h.flush()
                self.assertIn("проверка журнала", open(os.path.join(d, "ydsync.log"), encoding="utf-8").read())
            finally:
                logging.getLogger().removeHandler(h)
                h.close()

    def test_mac_tray_plist_roundtrip(self):
        import plistlib
        import tempfile
        from unittest import mock
        from ydsync import autostart
        with tempfile.TemporaryDirectory() as d, mock.patch.object(autostart, "_mac_tray_path", lambda: os.path.join(d, "t.plist")):
            ok, _ = autostart._mac_tray(True)
            self.assertTrue(ok)
            j = plistlib.load(open(os.path.join(d, "t.plist"), "rb"))
            self.assertEqual(j["Label"], autostart.TRAY_LABEL)
            self.assertTrue(j["RunAtLoad"])
            autostart._mac_tray(False)
            self.assertFalse(os.path.exists(os.path.join(d, "t.plist")))

    def test_restart_falls_back_to_spawn(self):
        from unittest import mock
        from ydsync import autostart
        with mock.patch.object(autostart, "_run", return_value=(1, "нет")), \
                mock.patch.object(autostart, "_spawn_detached", return_value=(True, "ok")) as sp:
            if os.name == "nt" or sys.platform == "darwin":
                self.assertEqual(autostart.daemon_start(), (True, "ok"))
                sp.assert_called()
            else:
                self.assertEqual(autostart.daemon_restart(), (False, "нет"))


class TestMacHeal(unittest.TestCase):
    def setUp(self):
        import tempfile
        from unittest import mock
        self.mock = mock
        self.home = tempfile.mkdtemp()
        self.calls = []
        self.patches = [
            mock.patch.object(autostart.sys, "platform", "darwin"),
            mock.patch.object(autostart.sys, "frozen", True, create=True),
            mock.patch.object(autostart.sys, "executable", "/Applications/ydsync.app/Contents/Resources/app/ydsync-tray"),
            mock.patch.dict(os.environ, {"HOME": self.home}),
            mock.patch.object(autostart, "_run", lambda cmd, *a, **k: (self.calls.append(cmd) or (0, ""))),
            mock.patch.object(autostart.os, "getuid", lambda: 501, create=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def _write_old(self, exe):
        path = autostart._mac_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(plistlib.dumps({"Label": autostart.LABEL, "ProgramArguments": [exe]}))
        return path

    def test_rewrites_translocated_path(self):
        path = self._write_old("/private/var/folders/x/AppTranslocation/ID/d/ydsync.app/Contents/Resources/app/ydsync-daemon")
        self.assertTrue(autostart.mac_heal())
        with open(path, "rb") as f:
            args = plistlib.load(f)["ProgramArguments"]
        self.assertEqual(args[0], "/Applications/ydsync.app/Contents/Resources/app/ydsync-daemon")

    def test_no_plist_means_autostart_not_enabled(self):
        self.assertFalse(autostart.mac_heal())
        self.assertFalse(os.path.exists(autostart._mac_path()))

    def test_translocated_run_does_not_write_agent(self):
        with self.mock.patch.object(autostart.sys, "executable", "/private/var/folders/x/AppTranslocation/ID/d/ydsync.app/Contents/Resources/app/ydsync-tray"):
            ok, msg = autostart._mac_on()
            self.assertFalse(ok)
            self.assertFalse(autostart.mac_heal())


class TestMacBootstrap(unittest.TestCase):
    def test_noop_outside_frozen_mac(self):
        if "PyQt5" not in sys.modules:
            try:
                import PyQt5  # noqa: F401
            except ImportError:
                self.skipTest("нет PyQt5")
        from ydsync import tray
        self.assertFalse(tray.mac_bootstrap())


class TestFrozenDir(unittest.TestCase):
    def test_mac_bundle_main_exe_maps_to_resources_app(self):
        from unittest import mock
        exe = "/Applications/ydsync.app/Contents/MacOS/ydsync-tray"
        with mock.patch.object(autostart.sys, "platform", "darwin"), mock.patch.object(autostart.sys, "executable", exe), \
                mock.patch.object(autostart.os.path, "realpath", lambda p: p):
            self.assertEqual(autostart.frozen_dir(), "/Applications/ydsync.app/Contents/Resources/app")
        exe = "/Applications/ydsync.app/Contents/Resources/app/ydsync-daemon"
        with mock.patch.object(autostart.sys, "platform", "darwin"), mock.patch.object(autostart.sys, "executable", exe), \
                mock.patch.object(autostart.os.path, "realpath", lambda p: p):
            self.assertEqual(autostart.frozen_dir(), "/Applications/ydsync.app/Contents/Resources/app")


if __name__ == "__main__":
    unittest.main()
