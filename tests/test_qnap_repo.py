import importlib.util
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

_p = os.path.join(os.path.dirname(__file__), "..", "packaging", "qnap", "make_repo.py")
_spec = importlib.util.spec_from_file_location("make_repo", _p)
mr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mr)


class TestQnapRepo(unittest.TestCase):
    def _src(self, d, names):
        for n in names:
            open(os.path.join(d, n), "wb").write(b"pkg")
        open(os.path.join(d, "ydsync-80.gif"), "wb").write(b"g")
        open(os.path.join(d, "ydsync-100.gif"), "wb").write(b"g")

    def test_xml_parses_and_maps_platforms(self):
        x = mr.build_xml("0.45.0", {"x86_64": "ydsync_0.45.0_x86_64.qpkg", "arm_64": "ydsync_0.45.0_arm_64.qpkg"},
                         "https://u.github.io/ydsync")
        item = ET.fromstring(x).find("item")
        self.assertEqual(item.find("internalName").text, "ydsync")
        self.assertEqual(item.find("version").text, "0.45.0")
        loc = {p.find("platformID").text: p.find("location").text for p in item.findall("platform")}
        self.assertEqual(loc["TS-NASX86"], "https://u.github.io/ydsync/qnap/ydsync_0.45.0_x86_64.qpkg")
        self.assertEqual(loc["TS-X32U"], "https://u.github.io/ydsync/qnap/ydsync_0.45.0_arm_64.qpkg")   # рабочая TS-832XU
        self.assertEqual(len(loc), len(mr.PLATFORMS["x86_64"]) + len(mr.PLATFORMS["arm_64"]))

    def test_only_one_arch(self):
        x = mr.build_xml("1.0", {"arm_64": "ydsync_1.0_arm_64.qpkg"}, "https://h")
        ids = [p.find("platformID").text for p in ET.fromstring(x).find("item").findall("platform")]
        self.assertNotIn("TS-NASX86", ids)

    def test_main_copies_files_and_picks_latest(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as site:
            self._src(src, ["ydsync_0.9.0_x86_64.qpkg", "ydsync_0.10.0_x86_64.qpkg", "ydsync_0.10.0_arm_64.qpkg", "other.txt"])
            self.assertEqual(mr.main(["x", src, site, "https://h/"]), 0)
            self.assertTrue(os.path.exists(os.path.join(site, "qnap", "ydsync_0.10.0_arm_64.qpkg")))
            self.assertFalse(os.path.exists(os.path.join(site, "qnap", "ydsync_0.9.0_x86_64.qpkg")))
            root = ET.parse(os.path.join(site, "qnap", "repo.xml")).getroot()
            self.assertEqual(root.find("item/version").text, "0.10.0")
            self.assertEqual(root.find("item/icon80").text, "https://h/qnap/ydsync-80.gif")

    def test_no_packages_is_an_error(self):
        with tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as site:
            self.assertEqual(mr.main(["x", src, site, "https://h"]), 1)


class TestInitScript(unittest.TestCase):
    def test_no_tools_missing_on_qts(self):
        """В busybox у QTS нет nohup (из-за него демон не запускался): скрипт его не использует."""
        import os
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        s = open(os.path.join(here, "packaging", "qnap", "ydsync.sh"), encoding="utf-8").read()
        code = "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("nohup", code)

    def test_password_not_generated_with_od(self):
        """Пароль веб-интерфейса на QTS получался пустым (там нет od): генерация только через tr и head, пустой пароль в старом конфиге заменяется."""
        import os
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        s = open(os.path.join(here, "packaging", "qnap", "ydsync.sh"), encoding="utf-8").read()
        code = "\n".join(l for l in s.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn(" od ", code)
        self.assertIn('^web_password = ""', code)
