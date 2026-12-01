#!/usr/bin/env python3
"""The console moved off the PBX host, and the check has two hosts to keep apart.

`docker ps --filter publish=8082` was run on the PBX host, which stopped being where
`asterisk-console` runs when the console moved to its own host on 2026-12-01 while the
switch stayed behind. Rewriting that discovery is the whole point of `--console-host`, and
getting it wrong is invisible: the check finds the console on the PBX host, the PBX host
has no console, and it exits 2 saying the container is missing — which reads like a dead
console rather than a wrong argument.

These tests hold the two apart by recording the host each lookup is given:

    --pbx           the AMI target the console logs in to
    --console-host  where the console's container, its ADMIN_PASSWORD and its HTTP port
                    actually are

They also pin the adoption case: a console that names `ENGINE_CONTAINER` drives a running
engine and has no `ami-bridge` sidecar, so a missing bridge is not a finding.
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


SETTINGS = {"values": {"ami_host": "192.168.1.53", "ami_port": "5038",
                       "ami_user": "telno", "ami_secret": "secret"}}
CONNECTED = {"ami": {"connected": True, "lastError": None}}


class HostCase(unittest.TestCase):
    """Runs `main()` against stubs and records which host each step was given."""

    def setUp(self):
        self.console = load()
        self.calls: dict[str, list] = {"container": [], "api": [], "ami": [], "password": []}
        self.container = "asterisk-console"
        self.engine: str | None = None

        def console_container(host, ssh_key):
            self.calls["container"].append(host)
            return self.container

        def engine_adopted(host, container, ssh_key):
            self.calls.setdefault("adopted", []).append((host, container))
            return self.engine

        def admin_password(host, container, ssh_key):
            self.calls["password"].append(host)
            return "pw"

        def console_api(url, path, password, user="admin"):
            self.calls["api"].append((url, path, user))
            return SETTINGS if path == "/api/settings" else CONNECTED

        def ami_login(host, port, user, secret, timeout=10):
            self.calls["ami"].append((host, port, user))
            return ""

        self.bridge: str | None = None

        def bridge_state(pbx, ssh_key):
            self.calls.setdefault("bridge", []).append(pbx)
            return self.bridge, None

        def freepbx_container(pbx, ssh_key):
            return "freepbx-abc123"

        def stranded_bridge(pbx, bridge, freepbx, ssh_key):
            return ""

        for name, replacement in (("console_container", console_container),
                                  ("engine_adopted", engine_adopted),
                                  ("admin_password", admin_password),
                                  ("console_api", console_api),
                                  ("ami_login", ami_login),
                                  ("bridge_state", bridge_state),
                                  ("freepbx_container", freepbx_container),
                                  ("stranded_bridge", stranded_bridge)):
            self.addCleanup(setattr, self.console, name, getattr(self.console, name))
            setattr(self.console, name, replacement)

    def run_check(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            code = self.console.main([*argv, "--pin-timer", ""])
        self.stdout, self.stderr = out.getvalue(), err.getvalue()
        return code

    def test_the_console_is_found_on_the_console_host_not_the_pbx(self):
        # The regression: discovery read the PBX host and never found the console.
        self.engine = None
        self.run_check("--pbx", "192.168.1.53", "--console-host", "192.168.1.71")
        self.assertEqual(self.calls["container"], ["192.168.1.71"])
        self.assertEqual(self.calls["password"], ["192.168.1.71"])

    def test_the_ami_login_still_goes_to_the_pbx(self):
        # And the other half: the wire is the switch, which is what --pbx names now.
        self.engine = None
        self.bridge = "ami-bridge-1"
        self.run_check("--pbx", "192.168.1.53", "--console-host", "192.168.1.71")
        self.assertEqual(self.calls["ami"], [("192.168.1.53", 5038, "telno")])

    def test_no_login_is_attempted_when_nothing_carries_the_wire(self):
        # Neither a bridge nor an adopted engine: the run already fails on the bridge, and
        # a login that cannot succeed must not be reported as credentials being refused.
        self.engine = None
        self.run_check("--pbx", "192.168.1.53", "--console-host", "192.168.1.71")
        self.assertEqual(self.calls["ami"], [])
        self.assertIn("ami-bridge", self.stdout)

    def test_the_console_url_is_built_from_the_console_host(self):
        # Reading /api/dashboard over the wrong host is the failure this argument caused:
        # the console's HTTP port and its container are on the same host, the AMI target
        # is not.
        self.engine = None
        self.run_check("--pbx", "192.168.1.53", "--console-host", "192.168.1.71")
        urls = {url for url, _, _ in self.calls["api"]}
        self.assertEqual(urls, {"http://192.168.1.71:8082"})

    def test_the_console_host_defaults_to_the_pbx_when_it_is_not_given(self):
        # The pre-2026-12-01 deployment, where both lived on one host, still works.
        self.engine = None
        self.bridge = "ami-bridge-1"
        self.run_check("--pbx", "192.168.1.53")
        self.assertEqual(self.calls["container"], ["192.168.1.53"])
        self.assertEqual(self.calls["ami"], [("192.168.1.53", 5038, "telno")])

    def test_an_adopted_engine_passes_without_an_ami_bridge(self):
        # No bridge exists for an adoption deployment, and demanding one reported drift on
        # a console whose link was live — measured on i3 on 2026-12-01.
        self.engine = "telno-engine"
        self.assertEqual(self.run_check("--pbx", "192.168.1.53",
                                        "--console-host", "192.168.1.71"), 0)
        self.assertIn("adopted engine", self.stdout)
        self.assertNotIn("ami-bridge", self.stdout)
        self.assertEqual(self.calls["ami"], [("192.168.1.53", 5038, "telno")])

    def test_an_unconnected_console_client_is_still_a_failure(self):
        # The adoption case must not weaken the assertion the check exists for.
        self.engine = "telno-engine"
        self.console.console_api = lambda url, path, password, user="admin": (
            SETTINGS if path == "/api/settings"
            else {"ami": {"connected": False, "lastError": "Connection refused"}})
        self.assertEqual(self.run_check("--pbx", "192.168.1.53",
                                        "--console-host", "192.168.1.71"), 1)


class AdoptionCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.console = load()

    def test_the_engine_is_the_one_the_console_names(self):
        original = self.console.run
        self.addCleanup(setattr, self.console, "run", original)
        self.console.run = lambda command, timeout=25: "PORT=8080\nENGINE_CONTAINER=telno-engine\n"
        self.assertEqual(self.console.engine_adopted("192.168.1.71", "asterisk-console", None),
                         "telno-engine")

    def test_a_console_with_no_engine_adopts_nothing(self):
        original = self.console.run
        self.addCleanup(setattr, self.console, "run", original)
        self.console.run = lambda command, timeout=25: "PORT=8080\nENGINE_CONTAINER=\n"
        self.assertIsNone(self.console.engine_adopted("192.168.1.71", "asterisk-console", None))

    def test_an_unreadable_container_is_not_an_engine(self):
        # A container that cannot be inspected is "owns its own switch", which falls back
        # to the bridge assertions rather than inventing an adoption.
        original = self.console.run
        self.addCleanup(setattr, self.console, "run", original)

        def refuse(command, timeout=25):
            raise self.console.Unreadable("no such container")

        self.console.run = refuse
        self.assertIsNone(self.console.engine_adopted("192.168.1.71", "asterisk-console", None))


if __name__ == "__main__":
    unittest.main()
