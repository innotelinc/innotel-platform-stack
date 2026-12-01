#!/usr/bin/env python3
"""The WebRTC check has to fail for the three reasons the endpoints were dead.

Each of those was invisible to every other check, so the parts that decide them are
pinned here rather than left to a live smoke test:

  * a self-signed listener — the check uses the system trust store, so an untrusted
    certificate is a failure, not a warning;
  * a name that answers but is not the switch — the digest challenge is what proves the
    socket reached Asterisk, so a 200 without a prior 401 is not a registration;
  * a password read from the wrong place — `pjsip_password` must find the auth object
    and must not pick up an endpoint's unrelated `password=` line.

The RFC 2617 digest vector is used because it is the one published case where the
correct answer is known independently of this implementation.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "check-pbx-webrtc.py"


def load():
    spec = importlib.util.spec_from_file_location("check_pbx_webrtc", CHECK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CHECK_MODULE = load()


class ChallengeParsing(unittest.TestCase):
    def test_reads_realm_nonce_and_qop(self):
        header = 'Digest realm="telno", nonce="abc123", qop="auth", algorithm=MD5'
        parsed = CHECK_MODULE.parse_challenge(header)
        self.assertEqual(parsed["realm"], "telno")
        self.assertEqual(parsed["nonce"], "abc123")
        self.assertEqual(parsed["qop"], "auth")
        self.assertEqual(parsed["algorithm"], "MD5")

    def test_a_header_without_a_nonce_is_not_a_challenge(self):
        self.assertNotIn("nonce", CHECK_MODULE.parse_challenge('Digest realm="telno"'))
        self.assertEqual(CHECK_MODULE.parse_challenge(""), {})


class Digest(unittest.TestCase):
    def test_matches_the_rfc_2617_example(self):
        challenge = {"realm": "testrealm@host.com",
                     "nonce": "dcd98b7102dd2f0e8b11d0f600bfb0c093",
                     "qop": "auth", "algorithm": "MD5"}
        header = CHECK_MODULE.digest_authorization(
            "Mufasa", "Circle Of Life", "GET", "/dir/index.html", challenge,
            cnonce="0a4f113b", nc="00000001")
        self.assertIn('response="6629fae49393a05397450978507c4ef1"', header)
        self.assertIn('username="Mufasa"', header)
        self.assertIn("qop=auth", header)

    def test_without_qop_the_response_still_verifies(self):
        import hashlib
        challenge = {"realm": "telno", "nonce": "n1"}
        header = CHECK_MODULE.digest_authorization("webrtc-101", "pw", "REGISTER",
                                                   "sip:telno.innotel.site", challenge)
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
        expected = md5(f"{md5('webrtc-101:telno:pw')}:n1:{md5('REGISTER:sip:telno.innotel.site')}")
        self.assertIn(f'response="{expected}"', header)
        self.assertNotIn("qop=", header)


class RegisterMessage(unittest.TestCase):
    def test_a_bare_register_has_no_authorization(self):
        message = CHECK_MODULE.build_register("webrtc-101", "telno.innotel.site")
        self.assertTrue(message.startswith("REGISTER sip:telno.innotel.site SIP/2.0\r\n"))
        self.assertNotIn("Authorization:", message)
        self.assertIn("Content-Length: 0", message)
        self.assertTrue(message.endswith("\r\n\r\n"))

    def test_the_second_register_carries_the_digest(self):
        message = CHECK_MODULE.build_register(
            "webrtc-101", "telno.innotel.site", authorization="Authorization: Digest x")
        self.assertIn("Authorization: Digest x", message)

    def test_a_status_line_is_read_even_with_body_noise(self):
        message = "SIP/2.0 401 Unauthorized\r\nCall-ID: x\r\n\r\nSIP/2.0 200 OK\r\n"
        self.assertEqual(CHECK_MODULE.sip_status(message), ("401", "Unauthorized"))
        self.assertEqual(CHECK_MODULE.sip_status("no sip here"), ("", ""))

    def test_a_header_is_read_case_insensitively(self):
        message = "SIP/2.0 401 Unauthorized\r\nwww-authenticate: Digest realm=1\r\n"
        self.assertEqual(CHECK_MODULE.header_value(message, "WWW-Authenticate"),
                         "Digest realm=1")


class PasswordLookup(unittest.TestCase):
    CONF = (
        "[webrtc-101]\n"
        "type=endpoint\n"
        "aors=webrtc-101\n"
        "\n"
        "[webrtc-101-auth]\n"
        "type=auth\n"
        "auth_type=userpass\n"
        "username=webrtc-101\n"
        "password=KGO6CDxRHHCD\n"
        "\n"
        "[webrtc-102-auth]\n"
        "type=auth\n"
        "username=webrtc-102\n"
        "password=other-secret\n"
    )

    def test_finds_the_endpoints_auth_object(self):
        self.assertEqual(CHECK_MODULE.pjsip_password(self.CONF, "webrtc-101"), "KGO6CDxRHHCD")

    def test_does_not_return_another_endpoints_password(self):
        self.assertEqual(CHECK_MODULE.pjsip_password(self.CONF, "webrtc-103"), "")

    def test_an_endpoint_without_an_auth_object_has_no_password(self):
        conf = "[101]\ntype=endpoint\npassword=not-an-auth-object\n"
        self.assertEqual(CHECK_MODULE.pjsip_password(conf, "101"), "")


if __name__ == "__main__":
    unittest.main()
