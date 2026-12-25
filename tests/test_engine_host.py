import os
import subprocess
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")


class TestEngineHostStub(unittest.TestCase):
    def test_stub_is_up_to_date(self):
        """ydsync/engine_host.pyi (для проверки типов) генерируется из исходников движка и не должен отставать."""
        r = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "gen_engine_host.py"), "--check"])
        self.assertEqual(r.returncode, 0, "запусти: python tools/gen_engine_host.py")


if __name__ == "__main__":
    unittest.main()
