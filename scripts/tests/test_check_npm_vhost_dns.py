#!/usr/bin/env python3
"""Unit tests for check-npm-vhost-dns.py.

The fact behind the check: `app.monarch.innotel.us` answered 200 by name with no record in
DNS, and `grafana.pbx.it.com` was the same fault. The tests here hold the three ways a name
can be misjudged — a resolver that answers nothing at all reported as hundreds of dead
doors, a wildcard treated as a name, and a row the estate has switched off reported as a
promise — plus the one normalisation that decides whether a name is asked twice.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

CHECK = SCRIPTS / "check-npm-vhost-dns.py"
EDGE = "73.68.203.71"


def _load():
    spec = importlib.util.spec_from_file_location("check_npm_vhost_dns", CHECK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


dns = _load()
Row = dns.Row


def resolver(mapping: dict[str, list[str]], asked: list[str] | None = None):
    """A resolver that answers from a dict, recording what it was asked."""
    def resolve(name: str) -> list[str]:
        if asked is not None:
            asked.append(name)
        return mapping.get(name, [])
    return resolve


def answers(**names: str):
    """`answers(innotel_us=EDGE, **{"app.example": EDGE})` — the control plus the names."""
    mapping = {dns.CONTROL: [EDGE]}
    mapping.update({name.replace("_", "."): [address] for name, address in names.items()})
    return mapping


class MissingNameTest(unittest.TestCase):
    def test_a_name_with_no_address_fails(self):
        rows = [Row(kind="proxy_host", id=185, domains=("grafana.pbx.it.com",))]
        code, findings = dns.check(rows, resolver(answers()))
        self.assertEqual(code, 1)
        self.assertEqual([f["domain"] for f in findings if not f["ok"]],
                         ["grafana.pbx.it.com"])

    def test_a_resolved_name_is_not_a_finding(self):
        rows = [Row(kind="redirection_host", id=7, domains=("old.example",))]
        code, findings = dns.check(rows, resolver(answers(**{"old.example": EDGE})))
        self.assertEqual(code, 0)
        self.assertEqual(dns.to_audit(findings).findings, [])

    def test_a_disabled_row_names_nothing(self):
        rows = [Row(kind="proxy_host", id=9, domains=("off.example",), enabled=False)]
        code, findings = dns.check(rows, resolver(answers()))
        self.assertEqual(code, 0)
        self.assertEqual(findings, [])

    def test_a_wildcard_is_a_note_not_a_question(self):
        asked: list[str] = []
        rows = [Row(kind="proxy_host", id=11, domains=("*.<redacted>.example",))]
        code, findings = dns.check(rows, resolver(answers(), asked))
        self.assertEqual(code, 0)
        self.assertEqual(asked, [dns.CONTROL])
        self.assertEqual([f["check"] for f in findings], ["wildcard"])
        self.assertEqual([f.level for f in dns.to_audit(findings).findings], ["note"])

    def test_a_silent_resolver_is_exit_two(self):
        rows = [Row(kind="proxy_host", id=1, domains=("one.example",)),
                Row(kind="proxy_host", id=2, domains=("two.example",))]
        code, findings = dns.check(rows, resolver({}))
        self.assertEqual((code, findings), (2, []))

    def test_an_enabled_row_with_no_name_warns_and_does_not_fail(self):
        rows = [Row(kind="proxy_host", id=12, domains=())]
        code, findings = dns.check(rows, resolver(answers()))
        self.assertEqual(code, 0)
        self.assertEqual([f.level for f in dns.to_audit(findings).findings], ["warn"])


class NormalisationTest(unittest.TestCase):
    def test_a_name_on_two_rows_is_asked_once(self):
        asked: list[str] = []
        rows = [Row(kind="proxy_host", id=1, domains=("same.example",)),
                Row(kind="redirection_host", id=2, domains=("same.example",))]
        dns.check(rows, resolver(answers(**{"same.example": EDGE}), asked))
        self.assertEqual(asked.count("same.example"), 1)

    def test_case_and_the_root_dot_are_the_same_name(self):
        asked: list[str] = []
        rows = [Row(kind="proxy_host", id=1, domains=("MiXeD.Example.",))]
        code, findings = dns.check(rows, resolver(answers(**{"mixed.example": EDGE}), asked))
        self.assertEqual(code, 0)
        self.assertEqual(asked, [dns.CONTROL, "mixed.example"])
        self.assertEqual(findings[0]["domain"], "mixed.example")


class AddressFamilyTest(unittest.TestCase):
    """A name is not dead because the IPv4 query came back empty.

    `dig +short A` on a name that publishes only an AAAA prints nothing, and the check
    asked exactly that until 2026-11-29. The fake `dig` here answers only when it is asked
    for AAAA, so these fail if the check ever goes back to asking one family.
    """

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.asked = Path(self.directory.name) / "asked"
        script = Path(self.directory.name) / "dig"
        script.write_text(
            "#!/bin/sh\n"
            f'for arg in "$@"; do case "$arg" in A|AAAA) echo "$arg" >> "{self.asked}";; esac; done\n'
            'case " $* " in *" AAAA "*) echo 2001:db8::71;; esac\n',
            encoding="utf-8",
        )
        script.chmod(0o755)

    def _resolve(self, name):
        path = self.directory.name + os.pathsep + os.environ.get("PATH", "")
        with mock.patch.dict(os.environ, {"PATH": path}):
            return dns.resolve_with_dig(name)

    def test_both_families_are_asked(self):
        self._resolve("v6.example")
        self.assertEqual(self.asked.read_text(encoding="utf-8").split(), ["A", "AAAA"])

    def test_a_name_that_answers_only_in_aaaa_is_not_dead(self):
        self.assertEqual(self._resolve("v6.example"), ["2001:db8::71"])


if __name__ == "__main__":
    unittest.main()
