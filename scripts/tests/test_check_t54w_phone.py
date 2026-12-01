#!/usr/bin/env python3
"""The T54W check reads three documents it does not own, so the parsing is the part worth
holding still.

The samples below are copied from the live estate on 2026-12-01: the console's served
file (before and after the registrar, password and time zone were filled in), the
handset's own exported configuration, and `pjsip show contacts` from `telno-engine`. A
parser written against a guess would pass these assertions and then read the live phone
as broken — or worse, read a broken one as fine.
"""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "check-t54w-phone.py"
_spec = importlib.util.spec_from_file_location("check_t54w_phone", CHECK)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

#: What the console served for 101 before 2026-12-01: no password, no server, UTC.
SERVED_EMPTY = """# Telno T54W2026 provisioning
# device    : T54W (80:5E:0C:9D:6C:8D)

# -- lines ------------------------------------------------------
account.1.enable = 1
account.1.label = 101
account.1.user_name = 101
account.1.auth_name = 101
account.1.password =
account.1.sip_server.1.address =
account.1.sip_server.1.port = 5060

# -- time -------------------------------------------------------
local_time.time_zone = +0
"""

#: What it serves after the fix: the template's default first, the operator's last.
SERVED_FIXED = """# Telno T54W2026 provisioning
account.1.enable = 1
account.1.user_name = 101
account.1.auth_name = 101
account.1.password = test-secret
account.1.sip_server.1.address = 192.168.1.53
local_time.time_zone = +0
local_time.time_zone_name = United States-New York
local_time.time_zone = -5
"""

#: The handset's export, trimmed: no dial-plan key anywhere, which is the default.
EXPORT_DEFAULT = """#!version:1.0.0.1

### This file is the exported MAC-all.cfg.
local_time.time_zone = -5
local_time.time_zone_name = United States-New York
account.1.auth_name = 101
account.1.user_name = 101
account.1.sip_server.1.address = 192.168.1.53
"""

EXPORT_WITH_RULES = """#!version:1.0.0.1
dialplan.replace.prefix.1 = 9
dialplan.replace.replace.1 = 9
dialplan.dialnow_delay = 3
"""

CONTACTS = """
  Contact:  <Aor/ContactUri..............................> <Hash....> <Status> <RTT(ms)..>
==========================================================================================

  Contact:  101/sip:101@192.168.1.10:5060                  ec13b8cb33 NonQual         nan
  Contact:  102/sip:102@192.168.1.45:15668                 856dbaee1d NonQual         nan
  Contact:  trunk-voipms/sip:newyork1.voip.ms              082c8343bf Avail        66.717

Objects found: 3
"""

ENV_FILE = """# Telno T54W2026 — live console config (gitignored).
PHONE_HOST=192.168.1.10
PHONE_USER=admin
PHONE_PASS="12345"
SIP_REGISTRAR=192.168.1.53

# a comment with PHONE_PASS=ignored in it
"""


class ParseEnv(unittest.TestCase):
    def test_reads_the_two_values_the_check_signs_in_with(self):
        env = check.parse_env(ENV_FILE)
        self.assertEqual(env["PHONE_USER"], "admin")
        self.assertEqual(env["PHONE_PASS"], "12345")  # quotes stripped

    def test_ignores_comments_and_blank_lines(self):
        env = check.parse_env(ENV_FILE)
        self.assertNotIn("# a comment with PHONE_PASS", env)
        self.assertEqual(len(env), 4)

    def test_a_file_that_is_not_an_env_file_reads_as_empty(self):
        self.assertEqual(check.parse_env("Host is up.\n"), {})


class AccountStatus(unittest.TestCase):
    def test_the_vendor_codes_are_not_booleans(self):
        # `3` is "register failed" and is a non-empty string, which reads as true.
        self.assertEqual(check.account_status("3"), "failed")
        self.assertEqual(check.account_status("2"), "registered")
        self.assertEqual(check.account_status("11"), "registered")  # 5 and 11 also register
        self.assertEqual(check.account_status("1"), "registering")
        self.assertEqual(check.account_status("0"), "disabled")
        self.assertEqual(check.account_status("6"), "inexistence")

    def test_a_value_the_map_does_not_know_is_not_a_pass(self):
        self.assertEqual(check.account_status("42"), "unknown")
        self.assertEqual(check.account_status(None), "disabled")


class ServedFile(unittest.TestCase):
    def test_an_empty_server_and_password_are_both_named(self):
        codes = [code for code, _ in check.served_problems(SERVED_EMPTY, "101", "192.168.1.53", "-5")]
        self.assertIn("served_no_server", codes)
        self.assertIn("served_no_password", codes)
        self.assertIn("served_time_zone", codes)

    def test_the_fixed_file_is_clean(self):
        self.assertEqual(check.served_problems(SERVED_FIXED, "101", "192.168.1.53", "-5"), [])

    def test_the_last_value_of_a_repeated_key_is_the_one_the_phone_keeps(self):
        values = check.cfg_values(SERVED_FIXED)
        self.assertEqual(values["local_time.time_zone"], "-5")

    def test_a_zone_that_is_not_the_estate_s_is_a_finding(self):
        codes = [code for code, _ in check.served_problems(SERVED_FIXED, "101", "192.168.1.53", "0")]
        self.assertEqual(codes, ["served_time_zone"])

    def test_a_server_on_another_host_is_named_with_both_addresses(self):
        problems = check.served_problems(SERVED_FIXED, "101", "192.168.1.54", "-5")
        self.assertEqual([code for code, _ in problems], ["served_wrong_server"])
        self.assertIn("192.168.1.53", problems[0][1])
        self.assertIn("192.168.1.54", problems[0][1])


class DialPlan(unittest.TestCase):
    def test_a_default_handset_has_no_dial_plan_keys(self):
        # The export names the time zone, the account and the server; none of those is a
        # rewrite, and a substring match on "plan" would have said otherwise.
        self.assertEqual(check.dialplan_keys(EXPORT_DEFAULT), [])

    def test_every_rewrite_key_is_reported(self):
        self.assertEqual(
            sorted(check.dialplan_keys(EXPORT_WITH_RULES)),
            ["dialplan.dialnow_delay", "dialplan.replace.prefix.1", "dialplan.replace.replace.1"],
        )

    def test_the_newer_digitmap_key_is_a_rewrite_too(self):
        self.assertEqual(check.dialplan_keys("dialplan.digitmap = 1XX|9X."), ["dialplan.digitmap"])


class Contacts(unittest.TestCase):
    def test_a_contact_is_read_as_aor_and_address(self):
        contacts = check.contacts_for(CONTACTS, "101")
        self.assertIn(("101", "192.168.1.10"), contacts)
        self.assertIn(("102", "192.168.1.45"), contacts)

    def test_a_hostname_contact_is_not_read_as_the_handset(self):
        # `trunk-voipms` registers from a name, not an address: it can never be the phone.
        self.assertNotIn("trunk-voipms", [aor for aor, _ in check.contacts_for(CONTACTS, "101")])

    def test_an_empty_list_is_a_failure_not_a_parse_error(self):
        self.assertEqual(check.contacts_for("", "101"), [])


if __name__ == "__main__":
    unittest.main()
