import hashlib
import ssl
import unittest
from unittest import mock

from ydsync import tls, updater


class TestGithubContext(unittest.TestCase):
    def test_roots_loaded_and_fingerprints(self):
        ctx = tls.github_context()
        names = {dict(x[0] for x in c["subject"]).get("commonName") for c in ctx.get_ca_certs()}
        self.assertIn("Root YE", names)
        self.assertIn("Root YR", names)
        for pem, fp in ((tls.ISRG_ROOT_YE, "E14FFCAD5B0025731006CAA43A121A22D8E9700F4FB9CF852F02A708AA5D5666"),
                        (tls.ISRG_ROOT_YR, "E57B7E6F150C419102E8D5C055729FF967B9D1A829BF00CEC89CA604EBF4A86F")):
            der = ssl.PEM_cert_to_DER_cert(pem.strip())
            self.assertEqual(hashlib.sha256(der).hexdigest().upper(), fp)

    def test_verification_stays_on(self):
        ctx = tls.github_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_updater_get_uses_context(self):
        with mock.patch("urllib.request.urlopen") as uo:
            updater._get("https://api.github.com/x")
        ctx = uo.call_args.kwargs["context"]
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
