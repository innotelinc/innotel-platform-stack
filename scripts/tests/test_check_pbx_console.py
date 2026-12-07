#!/usr/bin/env python3
"""The console merged into the telno platform, and the check followed it.

Through 2026-12-01 the check watched a standalone `asterisk-console` container on
`:8082` with an `ami-bridge` sidecar. On 2026-12-02 that console was merged into the
telno platform, which runs `network_mode: host` on the telno host and holds the AMI
session itself; `:8082` belongs to nothing and the two reconcilers that pinned the
old console were retired the same day.

The rewrite discovers the platform by environment rather than by a published port
(a host-networked container publishes nothing), separates it from the engine beside
it by the credential it holds, reads the engine's own manager session table instead
of logging in itself, and keeps the retirement closed. These tests pin each of
those, because every one of them can silently pass by finding the wrong container:

    platform_container          the console, not the engine beside it
    manager_sessions            the engine's table, not a login of our own
    retired_port_publishers     :8082 stays closed
    retired units               the reconcilers stay off
"""
from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "check-pbx-console.py"


def load():
    spec = importlib.util.spec_from_file_location("check_pbx_console", CHECK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BASE_ENV = {"PORT": "8080", "AMI_HOST": "127.0.0.1", "AMI_PORT": "5038",
            "AMI_USER": "telno", "ENGINE_CONTAINER": "telno-engine"}


class PlatformCase(unittest.TestCase):
    def setUp(self):
        self.check = load()
        original = self.check.running_containers
        self.addCleanup(setattr, self.check, "running_containers", original)

    def containers(self, rows):
        self.check.running_containers = lambda host, key: rows

    def test_the_console_is_the_one_holding_the_manager_secret(self):
        # The engine beside it runs the same port and the same AMI_* by design.
        self.containers([
            ("telno-engine", "host", {"PORT": "8080", "AMI_HOST": "127.0.0.1"}),
            ("telno", "host", dict(BASE_ENV, AMI_SECRET="secret")),
        ])
        name, env, host_net = self.check.platform_container("192.168.1.53", None)
        self.assertEqual(name, "telno")
        self.assertTrue(host_net)
        self.assertEqual(env["AMI_USER"], "telno")

    def test_a_single_platform_is_found_without_a_secret(self):
        # The merged platform reads the manager secret from its data volume, so its
        # environment may not carry it; a lone matching container is still the platform.
        self.containers([("telno", "host", dict(BASE_ENV))])
        name, _, _ = self.check.platform_container("192.168.1.53", None)
        self.assertEqual(name, "telno")

    def test_no_platform_is_unreadable_not_a_pass(self):
        self.containers([("unrelated", "bridge", {"PORT": "3000"})])
        with self.assertRaises(self.check.Unreadable):
            self.check.platform_container("192.168.1.53", None)

    def test_host_networking_is_reported(self):
        # A bridge-networked container reads 127.0.0.1 as itself, not Asterisk.
        self.containers([("telno", "bridge", dict(BASE_ENV))])
        _, _, host_net = self.check.platform_container("192.168.1.53", None)
        self.assertFalse(host_net)


class RetiredPortCase(unittest.TestCase):
    def setUp(self):
        self.check = load()
        original = self.check.run
        self.addCleanup(setattr, self.check, "run", original)

    def test_anything_publishing_the_retired_port_is_named(self):
        self.check.run = lambda command, timeout=25: "old-console\n\n"
        self.assertEqual(self.check.retired_port_publishers("192.168.1.53", None),
                         ["old-console"])

    def test_nothing_publishing_it_is_empty(self):
        self.check.run = lambda command, timeout=25: "\n"
        self.assertEqual(self.check.retired_port_publishers("192.168.1.53", None), [])


class SessionsCase(unittest.TestCase):
    def setUp(self):
        self.check = load()
        original = self.check.run
        self.addCleanup(setattr, self.check, "run", original)

    def test_the_engine_table_is_parsed_past_the_header(self):
        self.check.run = lambda command, timeout=25: (
            "Username         Address\n"
            "telno            127.0.0.1:41000\n"
            "2 users connected\n")
        self.assertEqual(self.check.manager_sessions("192.168.1.53", "telno-engine", None),
                         [("telno", "127.0.0.1:41000")])

    def test_a_platform_that_names_no_engine_is_unreadable(self):
        with self.assertRaises(self.check.Unreadable):
            self.check.manager_sessions("192.168.1.53", "", None)


class MainCase(unittest.TestCase):
    """Runs `main()` against stubs and records what each step was given."""

    def setUp(self):
        self.check = load()
        self.env = dict(BASE_ENV)
        self.sessions: list[tuple[str, str]] = [("telno", "127.0.0.1:41000")]
        self.banner = "Asterisk Call Manager/5.0.1"
        self.status: int | None = 200
        self.publishers: list[str] = []
        self.platform_error: str | None = None
        self.host_net = True
        self.unit_enabled, self.unit_active = "disabled", "inactive"
        self.session_calls: list[tuple[str, str]] = []
        self.platform_calls: list[str] = []

        self.unit = type("Unit", (), {})()
        self.unit.enabled, self.unit.active = self.unit_enabled, self.unit_active

        self._stub("platform_container", self._platform)
        self._stub("retired_port_publishers", lambda host, key: self.publishers)
        self._stub("manager_sessions", self._sessions)
        self._stub("ami_banner", lambda host, port=5038: self.banner)
        self._stub("http_status", lambda url, timeout=10: self.status)
        self._stub("unit_state", lambda name: self.unit)

    def _stub(self, name, replacement):
        original = getattr(self.check, name)
        self.addCleanup(setattr, self.check, name, original)
        setattr(self.check, name, replacement)

    def _platform(self, host, key):
        self.platform_calls.append(host)
        if self.platform_error:
            raise self.check.Unreadable(self.platform_error)
        return "telno", dict(self.env), self.host_net

    def _sessions(self, host, engine, key):
        self.session_calls.append((host, engine))
        return self.sessions

    def run_check(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            code = self.check.main(list(argv))
        self.stdout, self.stderr = out.getvalue(), err.getvalue()
        return code

    def test_a_live_link_passes(self):
        self.assertEqual(self.run_check(), 0)
        self.assertIn("PASS", self.stdout)
        self.assertIn("console session", self.stdout)
        self.assertIn("the console's AMI link is live", self.stdout)

    def test_the_console_host_defaults_to_the_pbx_host(self):
        self.run_check("--pbx", "192.168.1.53")
        self.assertEqual(self.platform_calls, ["192.168.1.53"])

    def test_the_console_host_is_used_when_the_platform_runs_elsewhere(self):
        self.run_check("--pbx", "192.168.1.53", "--console-host", "192.168.1.71")
        self.assertEqual(self.platform_calls, ["192.168.1.71"])
        self.assertEqual(self.session_calls, [("192.168.1.71", "telno-engine")])

    def test_a_remote_ami_host_is_drift(self):
        # A compose DNS name or a stale address reads like a connection merely down.
        self.env["AMI_HOST"] = "freepbx"
        self.assertEqual(self.run_check(), 1)
        self.assertIn("AMI settings", self.stdout)
        self.assertEqual(self.session_calls, [])

    def test_a_bridge_networked_platform_is_drift(self):
        self.host_net = False
        self.assertEqual(self.run_check(), 1)
        self.assertIn("not host-networked", self.stdout)

    def test_an_unreadable_platform_is_a_note_when_the_wire_and_door_answer(self):
        # An unreachable ssh is its own alarm raised elsewhere; the wire still answers
        # the question this check exists for.
        self.platform_error = "ssh: connect to host 192.168.1.53 port 22: refused"
        self.assertEqual(self.run_check(), 0)
        self.assertIn("NOTE", self.stdout)
        self.assertEqual(self.session_calls, [])

    def test_a_console_that_is_not_attached_is_a_failure(self):
        # The assertion the check exists for: the page says simulated when no session
        # belongs to the platform's manager user, whatever the wire answers.
        self.sessions = [("someone-else", "192.168.1.99:9999")]
        self.assertEqual(self.run_check(), 1)
        self.assertIn("not connected", self.stdout)

    def test_a_silent_wire_is_a_failure(self):
        self.banner = "__unreachable__timed out"
        self.assertEqual(self.run_check(), 1)
        self.assertIn("AMI wire", self.stdout)

    def test_a_revived_retired_port_is_a_failure(self):
        self.publishers = ["old-console"]
        self.assertEqual(self.run_check(), 1)
        self.assertIn("retired :8082", self.stdout)

    def test_a_re_enabled_retired_reconciler_is_a_failure(self):
        self.unit.enabled, self.unit.active = "enabled", "inactive"
        self.assertEqual(self.run_check(), 1)
        self.assertIn("retired units", self.stdout)

    def test_a_platform_health_failure_is_a_failure(self):
        self.status = 503
        self.assertEqual(self.run_check(), 1)
        self.assertIn("platform health", self.stdout)


if __name__ == "__main__":
    unittest.main()
