#!/usr/bin/env python3
"""Expired provider credentials are visible, and only an in-pool one fails.

The state this reads is the one that went unnoticed on 2026-12-05 and 2026-12-07:
both Antigravity refresh tokens were rejected by Google, and the only symptom was a
model route failing for whoever used it. Nothing in the estate read
`provider_connections`, so nothing could say the credential was dead.

These tests pin the two levels apart:

    is_active = 1 + expired   FAIL   the router may pick it
    is_active = 0 + expired   WARN   already out of the pool, worth seeing

and pin that a gateway which cannot be read is exit 2, never a pass.
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "check-gateway-providers.py"


def load():
    spec = importlib.util.spec_from_file_location("check_gateway_providers", CHECK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def row(provider="agy", name="owner@example.com", active=0, status="expired",
        code="invalid_grant", kind="unrecoverable_refresh_error"):
    return {"provider": provider, "name": name, "is_active": active,
            "test_status": status, "error_code": code, "last_error_type": kind}


class Done:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


class ExpiryCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.check = load()

    def test_a_terminal_status_is_expired(self):
        self.assertTrue(self.check.expiry(row()))

    def test_an_invalid_grant_is_expired_even_when_the_status_is_not(self):
        self.assertTrue(self.check.expiry(row(status="active")))

    def test_a_healthy_connection_is_not_expired(self):
        healthy = row(status="active", code=None, kind=None)
        self.assertEqual(self.check.expiry(healthy), "")

    def test_an_ordinary_failure_is_not_an_expired_credential(self):
        # A provider outage or a 429 must not be reported as a credential to reconnect.
        transient = row(status="error", code="rate_limited", kind="transient")
        self.assertEqual(self.check.expiry(transient), "")


class ReadCase(unittest.TestCase):
    def setUp(self):
        self.check = load()

    def test_the_query_selects_no_credential(self):
        for forbidden in ("access_token", "refresh_token", "api_key", "id_token", "secret"):
            self.assertNotIn(forbidden, self.check.SQL.lower())

    def test_the_state_is_parsed_from_the_container(self):
        rows = [row(), row(provider="gemini", status="active", code=None, kind=None)]
        calls = []

        def runner(command, **kwargs):
            calls.append(command)
            return Done(json.dumps(rows))

        self.assertEqual(self.check.read_connections("omniroute", runner), rows)
        self.assertEqual(calls[0][:4], ["docker", "exec", "omniroute", "node"])
        self.assertIn("readonly: true", calls[0][5])

    def test_a_failed_command_is_unreadable(self):
        def runner(command, **kwargs):
            return Done(returncode=1, stderr="Error: No such container: omniroute")

        with self.assertRaises(self.check.Unreadable) as caught:
            self.check.read_connections("omniroute", runner)
        self.assertIn("No such container", str(caught.exception))

    def test_output_that_is_not_json_is_unreadable(self):
        def runner(command, **kwargs):
            return Done(stdout="not json")

        with self.assertRaises(self.check.Unreadable):
            self.check.read_connections("omniroute", runner)


class MainCase(unittest.TestCase):
    def setUp(self):
        self.check = load()
        self.rows = [row(active=0), row(provider="gemini", name="main", active=1,
                                          status="active", code=None, kind=None)]
        original = self.check.read_connections
        self.addCleanup(setattr, self.check, "read_connections", original)
        self.check.read_connections = lambda container="omniroute": self.rows

    def run_check(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            code = self.check.main(list(argv))
        self.stdout, self.stderr = out.getvalue(), err.getvalue()
        return code

    def test_an_expired_connection_out_of_the_pool_warns_and_passes(self):
        self.assertEqual(self.run_check(), 0)
        self.assertIn("WARN", self.stdout)
        self.assertIn("out of the pool", self.stdout)
        self.assertIn("no expired connection is in the pool", self.stdout)

    def test_an_expired_connection_in_the_pool_fails(self):
        self.rows[0]["is_active"] = 1
        self.assertEqual(self.run_check(), 1)
        self.assertIn("FAIL", self.stdout)
        self.assertIn("still in the pool", self.stdout)

    def test_an_empty_pool_is_a_failure_not_a_pass(self):
        self.rows = []
        self.assertEqual(self.run_check(), 1)

    def test_a_gateway_that_cannot_be_read_is_exit_two(self):
        def refuse(container):
            raise self.check.Unreadable("docker is not here")

        self.check.read_connections = refuse
        self.assertEqual(self.run_check(), 2)

    def test_a_fully_healthy_pool_is_silent_about_providers(self):
        self.rows = [row(status="active", code=None, kind=None, active=1)]
        self.assertEqual(self.run_check(), 0)
        self.assertNotIn("WARN", self.stdout)
        self.assertNotIn("FAIL", self.stdout)


if __name__ == "__main__":
    unittest.main()
