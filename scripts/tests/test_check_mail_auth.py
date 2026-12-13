#!/usr/bin/env python3
"""Unit tests for check-mail-auth.py — the records the public zone must serve.

The failure this check exists to catch is silent by construction: a missing SPF, DKIM
or DMARC record does not stop mail leaving and does not make anything look unhealthy —
it only makes the mail fail verification at the far end. The estate is especially
exposed because Stalwart's automatic DNS publishing is refused by the public zone, so
the records are a hand-maintained set. What is worth locking here is that "no record"
is a **failure** (never a quiet pass), that a split RSA key reads back as one record
(dig prints it as two quoted chunks on one line — measured 2026-10-03), and that a
server that cannot be read is exit 2 rather than a domain that looks unauthenticated.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

CHECK = SCRIPTS / "check-mail-auth.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_mail_auth", CHECK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mail = _load()

#: A dig answer for a long RSA key: one answer line, two quoted character-strings.
RSA_ANSWER = (
    ";; Got answer:\n"
    ";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n"
    ";; OPT PSEUDOSECTION:\n"
    ";; ANSWER SECTION:\n"
    'v1-rsa-20260901._domainkey.innotel.us. 300 IN TXT "v=DKIM1; k=rsa; h=sha256; p=AAAABBBB" "CCCCDDDD"\n'
)
SPF_ANSWER = (
    ";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 2\n"
    ";; ANSWER SECTION:\n"
    'innotel.us. 300 IN TXT "v=spf1 a mx -all"\n'
)
EMPTY_ANSWER = ";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 3\n\n;; Query time: 1 msec\n"
TIMEOUT = ";; communications error to 192.168.1.71#53: timed out\n"


class ParseCase(unittest.TestCase):
    def test_a_split_rsa_key_reads_back_as_one_record(self):
        status, records = mail.parse_answer(RSA_ANSWER)
        self.assertEqual(status, "NOERROR")
        self.assertEqual(len(records), 1)
        self.assertIn("AAAABBBBCCCCDDDD", records[0])

    def test_no_answer_is_an_empty_list_not_an_error(self):
        status, records = mail.parse_answer(EMPTY_ANSWER)
        self.assertEqual(status, "NOERROR")
        self.assertEqual(records, [])

    def test_an_unreachable_server_is_unreadable(self):
        status, records = mail.parse_answer(TIMEOUT)
        self.assertEqual(status, "UNREADABLE")
        self.assertEqual(records, [])

    def test_a_refused_query_is_readable_as_a_status(self):
        # REFUSED is a parseable status; `query_txt` turns it into DnsUnreadable.
        status, _ = mail.parse_answer(";; ->>HEADER<<- opcode: QUERY, status: REFUSED, id: 4\n")
        self.assertEqual(status, "REFUSED")


class MatchCase(unittest.TestCase):
    def test_spf_dmarc_and_dkim_are_recognised_case_insensitively(self):
        self.assertEqual(mail._spf(["V=SPF1 -all"]), "V=SPF1 -all")
        self.assertEqual(mail._dmarc(["v=DMARC1; p=reject"]), "v=DMARC1; p=reject")
        self.assertEqual(mail._dkim(["v=DKIM1; p=abc"]), "v=DKIM1; p=abc")

    def test_a_dkim_record_without_a_key_is_not_a_match(self):
        self.assertIsNone(mail._dkim(["v=DKIM1; k=rsa"]))


class EvaluateCase(unittest.TestCase):
    def _lookup(self, texts):
        return lambda name: ("NOERROR", texts)

    def test_a_published_selector_is_a_note(self):
        finding = mail.evaluate("innotel.us", "s1", self._lookup(["v=DKIM1; p=abc"]))
        self.assertEqual(finding.level, "note")

    def test_a_missing_selector_is_a_failure_naming_it(self):
        finding = mail.evaluate("innotel.us", "s1", self._lookup([]))
        self.assertEqual(finding.level, "fail")
        self.assertIn("s1._domainkey.innotel.us", finding.message)


class AuditCase(unittest.TestCase):
    def test_a_missing_spf_is_a_failure(self):
        result = mail.audit([("innotel.us", "spf", None)])
        self.assertFalse(result.ok)
        self.assertIn("SPF", result.failures[0].message)

    def test_a_missing_dmarc_names_the_underscore_host(self):
        result = mail.audit([("innotel.us", "dmarc", None)])
        self.assertIn("_dmarc.innotel.us", result.failures[0].message)

    def test_a_present_record_i_not_a_failure(self):
        result = mail.audit([("innotel.us", "spf", "v=spf1 -all")])
        self.assertTrue(result.ok)


class CollectCase(unittest.TestCase):
    """The whole read, with `lookup` stubbed: every expected record, no network."""

    def _lookup(self, present: dict[str, list[str]]):
        def lookup(name, server):
            return "NOERROR", present.get(name, [])

        return lookup

    def test_a_fully_published_domain_is_clean(self):
        present = {
            "innotel.us": ["v=spf1 mx -all"],
            "_dmarc.innotel.us": ["v=DMARC1; p=reject"],
            "v1-ed25519-20260901._domainkey.innotel.us": ["v=DKIM1; p=abc"],
            "v1-rsa-20260901._domainkey.innotel.us": ["v=DKIM1; p=def"],
        }
        result, ok, total = mail.collect(
            {"innotel.us": {"dkim": ["v1-ed25519-20260901", "v1-rsa-20260901"]}},
            "192.168.1.71", self._lookup(present),
        )
        self.assertTrue(result.ok)
        self.assertEqual((ok, total), (4, 4))

    def test_a_dropped_dkim_selector_is_a_failure(self):
        present = {
            "innotel.us": ["v=spf1 mx -all"],
            "_dmarc.innotel.us": ["v=DMARC1; p=reject"],
            "v1-rsa-20260901._domainkey.innotel.us": ["v=DKIM1; p=def"],
        }
        result, ok, total = mail.collect(
            {"innotel.us": {"dkim": ["v1-ed25519-20260901", "v1-rsa-20260901"]}},
            "192.168.1.71", self._lookup(present),
        )
        self.assertFalse(result.ok)
        self.assertLess(ok, total)

    def test_an_alias_is_a_note_and_not_a_record(self):
        """A web alias must not inflate the ok/expected series the panel shows."""
        present = {
            "innotel.us": ["v=spf1 mx -all"],
            "_dmarc.innotel.us": ["v=DMARC1; p=reject"],
        }
        result, ok, total = mail.collect(
            {"innotel.us": {"dkim": []}},
            "192.168.1.71", self._lookup(present),
            aliases={"signara.innotel.us": "innotel.us"},
        )
        self.assertTrue(result.ok)
        self.assertEqual((ok, total), (2, 2), "the alias is stated, not counted as a record")
        alias = [f for f in result.findings if f.code == "alias-not-a-mail-domain"]
        self.assertEqual(len(alias), 1)
        self.assertEqual(alias[0].level, "note")
        self.assertIn("web alias", alias[0].message)

    def test_a_retired_domain_that_answers_mx_fails(self):
        """The signara case: a retired name whose MX answer was the parent's, not its own."""
        present = {
            "innotel.us": ["v=spf1 mx -all"],
            "_dmarc.innotel.us": ["v=DMARC1; p=reject"],
        }
        result, _ok, _total = mail.collect(
            {"innotel.us": {"dkim": []}},
            "192.168.1.71", self._lookup(present),
            retired=("signara.innotel.us",),
            mx_lookup=lambda name, server: ("NOERROR", ["1 parse.mailjet.com.", "5 mail.innotel.us."]),
        )
        self.assertFalse(result.ok)
        [failure] = result.failures
        self.assertEqual(failure.code, "retired-domain-publishes-mx")
        self.assertIn("parse.mailjet.com", failure.message)

    def test_a_retired_domain_with_no_mx_is_only_a_note(self):
        present = {
            "innotel.us": ["v=spf1 mx -all"],
            "_dmarc.innotel.us": ["v=DMARC1; p=reject"],
        }
        result, ok, total = mail.collect(
            {"innotel.us": {"dkim": []}},
            "192.168.1.71", self._lookup(present),
            retired=("signara.innotel.us",),
            mx_lookup=lambda name, server: ("NOERROR", []),
        )
        self.assertTrue(result.ok)
        self.assertEqual((ok, total), (2, 2), "a retired name is stated, not counted as a record")

    def test_parse_mx_reads_the_preference_and_host(self):
        """A `CNAME` answer carries the target's `MX`, which is exactly what fooled the name."""
        output = (
            ";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n"
            ";; ANSWER SECTION:\n"
            "signara.innotel.us.\t300\tIN\tCNAME\tinnotel.us.\n"
            "innotel.us.\t300\tIN\tMX\t1 parse.mailjet.com.\n"
            "innotel.us.\t300\tIN\tMX\t5 mail.innotel.us.\n"
        )
        self.assertEqual(mail.parse_mx(output), ["1 parse.mailjet.com.", "5 mail.innotel.us."])

    def test_a_refused_mx_query_raises_dns_unreadable(self):
        def lookup(name, server):
            raise mail.DnsUnreadable(server, "REFUSED")

        with self.assertRaises(mail.DnsUnreadable):
            mail.collect(
                {"innotel.us": {"dkim": []}}, "192.168.1.71", self._lookup({}),
                retired=("signara.innotel.us",), mx_lookup=lookup,
            )

    def test_a_refused_query_raises_dns_unreadable(self):
        def lookup(name, server):
            raise mail.DnsUnreadable(server, "REFUSED")

        with self.assertRaises(mail.DnsUnreadable):
            mail.collect({"innotel.us": {"dkim": []}}, "192.168.1.71", lookup)


def _load_table():
    """The container address table, loaded by path — it has hyphens in its filename."""
    spec = importlib.util.spec_from_file_location("check_container_addresses", SCRIPTS / "check-container-addresses.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class AddressCase(unittest.TestCase):
    def test_the_authoritative_server_is_an_address_the_container_table_names(self):
        # The 2026-12-09 pass pointed this check at `.74` on a claim that Technitium had
        # moved there, and `.74` is the dev box: the check then read an address no
        # container owns and failed as "zone unreadable" every run. Locking the address
        # to the table is the guard — a move is a table edit *and* this edit, in one
        # commit, which is the point at which somebody has to read a host first.
        table = _load_table()
        addresses = {address for containers in table.EXPECTED.values() for address in containers.values()}
        self.assertIn(mail.AUTHORITATIVE, addresses)


class CommandCase(unittest.TestCase):
    def test_the_query_names_the_authoritative_server_and_the_txt_type(self):
        command = mail.dig_command("innotel.us", "192.168.1.71")
        self.assertIn("TXT", command)
        self.assertIn("@192.168.1.71", command)


class MainCase(unittest.TestCase):
    def _run(self, present):
        def lookup(name, server):
            return "NOERROR", present.get(name, [])

        with tempfile.TemporaryDirectory() as directory:
            prom = Path(directory) / "mail-auth.prom"
            # `main` also reads MX (the retired-domain check) and calls `dig` for it, so a
            # harness that stubs only TXT reaches the network and exits 2 wherever dig is
            # absent — as CI is. Stub both.
            with mock.patch.object(mail, "query_txt", side_effect=lookup), \
                 mock.patch.object(mail, "query_mx", side_effect=lambda name, server: ("NOERROR", [])):
                code = mail.main(["--prom", str(prom), "--domains", "innotel.us"])
            body = prom.read_text(encoding="utf-8") if prom.exists() else ""
        return code, body

    def test_a_clean_domain_exits_zero_and_publishes_status_one(self):
        # Built from the table itself: `main` reads `DOMAINS`, so a rotation that edits
        # the table must not need this fixture edited too — but a rotation that forgets
        # the zone still fails, because the keys below are what the zone answered.
        present = {"innotel.us": ["v=spf1 mx -all"], "_dmarc.innotel.us": ["v=DMARC1; p=reject"]}
        for selector in mail.DOMAINS["innotel.us"]["dkim"]:
            present[f"{selector}._domainkey.innotel.us"] = ["v=DKIM1; p=abc"]
        code, body = self._run(present)
        self.assertEqual(code, 0)
        self.assertIn('innotel_estate_check_last_status{check="mail_auth"} 1', body)
        expected = 2 + len(mail.DOMAINS["innotel.us"]["dkim"])
        self.assertIn(
            f'innotel_estate_check_mail_auth_records_expected{{check="mail_auth"}} {expected}', body
        )

    def test_a_missing_record_exits_one_and_publishes_status_zero(self):
        code, body = self._run({"innotel.us": ["v=spf1 mx -all"]})
        self.assertEqual(code, 1)
        self.assertIn('innotel_estate_check_last_status{check="mail_auth"} 0', body)

    def test_an_unreadable_zone_exits_two(self):
        with mock.patch.object(mail, "query_txt", side_effect=mail.DnsUnreadable("192.168.1.71", "timed out")):
            code = mail.main(["--domains", "innotel.us"])
        self.assertEqual(code, 2)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
