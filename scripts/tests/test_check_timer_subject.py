#!/usr/bin/env python3
"""Unit tests for check-timer-subject.py — a timer without its subject.

The two cases that prompted the check are here: `media-db-backup` on `i2` after
`monarch` moved to `i5` (the command names the instance), and `totp-guard` on `i3`
after `auth` moved to `i2` (the script was installed everywhere, so only the declared
subject can see it). One is caught from the unit, the other only from the declaration,
and the difference is the point.

The module under test has hyphens in its filename, so it is loaded by path.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
CHECK = SCRIPTS / "check-timer-subject.py"

sys.path.insert(0, str(SCRIPTS))


def _load():
    spec = importlib.util.spec_from_file_location("check_timer_subject", CHECK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


timer_subject = _load()


def unit(host: str = "i5", timer: str = "media-db-backup.timer",
         execs: list[str] | None = None, working_dir: str = "",
         missing_service: bool = False) -> "timer_subject.TimerUnit":
    return timer_subject.TimerUnit(
        host=host,
        timer=timer,
        service=timer.removesuffix(".timer") + ".service",
        execs=list(execs if execs is not None else []),
        working_dir=working_dir,
        missing_service=missing_service,
    )


class AuditCase(unittest.TestCase):
    def test_a_timer_whose_subject_is_present_is_clean(self):
        timers = [unit(execs=["/usr/local/sbin/backup.sh"])]
        present = {("i5", "program", "/usr/local/sbin/backup.sh"): True}
        self.assertTrue(timer_subject.audit(timers, present).ok)

    def test_a_program_that_is_gone_is_a_failure(self):
        # The installed unit is right and the file it runs was removed with the move.
        timers = [unit(host="i2", timer="orphan.timer", execs=["/usr/local/sbin/orphan.sh"])]
        result = timer_subject.audit(timers, {("i2", "program", "/usr/local/sbin/orphan.sh"): False})
        self.assertFalse(result.ok)
        finding = result.failures[0]
        self.assertEqual(finding.code, "timer_program_missing")
        for expected in ("i2 orphan.timer", "/usr/local/sbin/orphan.sh", "not on this host"):
            self.assertIn(expected, finding.message)

    def test_an_instance_that_moved_is_a_failure(self):
        # media-db-backup left on i2 after monarch went to i5: `incus exec monarch`.
        timers = [unit(
            host="i2",
            timer="media-db-backup.timer",
            execs=["/bin/sh -c 'exec incus exec monarch -- python3 /usr/local/sbin/backup.py'"],
        )]
        result = timer_subject.audit(timers, {("i2", "instance", "monarch"): False})
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.failures], ["timer_instance_missing"])
        self.assertIn("subject moved and the timer stayed", result.failures[0].message)

    def test_the_shell_wrapper_is_not_itself_the_subject(self):
        # `/bin/sh -c '…'` exists everywhere; only what it runs can be missing.
        timers = [unit(execs=["/bin/sh -c 'exec incus exec monarch -- true'"])]
        found = timer_subject.subjects(timers[0])
        self.assertEqual(found, [("instance", "monarch")])

    def test_a_declared_subject_is_checked_where_the_timer_runs(self):
        # totp-guard's script exists on i3; the instance it is about (`auth`) is on i2.
        timers = [unit(
            host="i3",
            timer="totp-guard.timer",
            execs=["/usr/local/sbin/totp-guard.sh"],
        )]
        present = {
            ("i3", "program", "/usr/local/sbin/totp-guard.sh"): True,
            ("i3", "instance", "auth"): False,
        }
        result = timer_subject.audit(timers, present)
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.failures], ["timer_instance_missing"])
        self.assertIn("auth", result.failures[0].message)

    def test_the_declared_subject_passes_on_the_host_that_has_it(self):
        timers = [unit(
            host="i2",
            timer="totp-guard.timer",
            execs=["/usr/local/sbin/totp-guard.sh"],
        )]
        present = {
            ("i2", "program", "/usr/local/sbin/totp-guard.sh"): True,
            ("i2", "instance", "auth"): True,
        }
        self.assertTrue(timer_subject.audit(timers, present).ok)

    def test_a_timer_whose_service_is_not_installed_is_a_failure(self):
        result = timer_subject.audit([unit(missing_service=True)], {})
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.failures], ["timer_without_service"])
        self.assertIn("media-db-backup.service", result.failures[0].message)

    def test_an_unreadable_subject_is_not_a_pass(self):
        result = timer_subject.audit([unit(execs=["/usr/local/sbin/backup.sh"])], {})
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.failures], ["timer_subject_unreadable"])

    def test_a_missing_working_directory_is_a_failure(self):
        timers = [unit(host="i4", timer="job.timer", execs=["/usr/local/bin/job"], working_dir="/srv/job")]
        present = {
            ("i4", "program", "/usr/local/bin/job"): True,
            ("i4", "workdir", "/srv/job"): False,
        }
        result = timer_subject.audit(timers, present)
        self.assertEqual([f.code for f in result.failures], ["timer_working_dir_missing"])


class ParseCase(unittest.TestCase):
    def test_probe_output_groups_timers_and_drops_comment_lines(self):
        text = (
            "# /etc/systemd/system/media-db-backup.service\n"
            "TIMER\tmedia-db-backup.timer\tmedia-db-backup.service\n"
            "ExecStart\t/bin/sh -c 'exec incus exec monarch -- python3 /usr/local/sbin/x.py'\n"
            "WorkingDirectory\t/srv/media\n"
            "TIMER\tgateway-healthcheck.timer\tgateway-healthcheck.service\n"
            "UNIT-MISSING\tgateway-healthcheck.service\n"
        )
        timers = timer_subject.parse_probe("i5", text)
        self.assertEqual([t.timer for t in timers], ["media-db-backup.timer", "gateway-healthcheck.timer"])
        self.assertEqual(timers[0].working_dir, "/srv/media")
        self.assertEqual(len(timers[0].execs), 1)
        self.assertTrue(timers[1].missing_service)

    def test_only_the_estate_timer_listing_is_read(self):
        # `list-unit-files` prints a vendor timer too; the probe filters it by
        # FragmentPath, so no TIMER line is produced for it and it is not a finding.
        timers = timer_subject.parse_probe("i1", "TIMER\tfleet-drill.timer\tfleet-drill.service\n")
        self.assertEqual([t.timer for t in timers], ["fleet-drill.timer"])

    def test_presence_lines_carry_the_exit_status(self):
        answers = timer_subject.parse_presence(
            "SUBJECT\tprogram\t/usr/local/bin/a\t0\n"
            "SUBJECT\tinstance\tmonarch\t1\n"
        )
        self.assertTrue(answers[("program", "/usr/local/bin/a")])
        self.assertFalse(answers[("instance", "monarch")])

    def test_remote_instance_names_keep_their_remote(self):
        self.assertEqual(timer_subject.incus_instances("incus exec i4:proxy -- true"), ["i4:proxy"])
        self.assertEqual(timer_subject.incus_instances("incus exec --mode=non-interactive proxy -- true"), ["proxy"])

    def test_presence_probe_tests_the_right_kind(self):
        script = timer_subject.presence_probe([
            ("program", "/usr/local/sbin/a"),
            ("instance", "auth"),
            ("workdir", "/srv/a"),
        ])
        self.assertIn("test -x /usr/local/sbin/a", script)
        self.assertIn("incus info auth", script)
        self.assertIn("test -d /srv/a", script)

    def test_a_command_that_names_no_instance_has_only_its_program(self):
        unit_with_program = unit(execs=["/usr/local/bin/thing --once"])
        self.assertEqual(timer_subject.subjects(unit_with_program), [("program", "/usr/local/bin/thing")])

    def test_an_exec_start_dash_prefix_is_not_part_of_the_path(self):
        unit_with_dash = unit(execs=["-/usr/local/bin/thing"])
        self.assertEqual(timer_subject.subjects(unit_with_dash), [("program", "/usr/local/bin/thing")])


class NetworkCase(unittest.TestCase):
    """A timer whose subject is an endpoint rather than an instance.

    `chatterbox-warmup` posts to a listener on a port; `i3-alive` opens a socket to
    the neighbouring host; `coolify-watch` asks a URL. The first is in the unit, the
    other two are declared, and neither kind is visible to a program check.
    """

    def test_a_url_in_the_command_is_a_network_subject(self):
        warmup = unit(
            host="i4",
            timer="chatterbox-warmup.timer",
            execs=[
                "/usr/bin/curl -s -o /dev/null -m 150 -X POST "
                "http://127.0.0.1:4123/v1/audio/speech"
            ],
        )
        self.assertEqual(
            timer_subject.subjects(warmup),
            [("program", "/usr/bin/curl"), ("net", "127.0.0.1:4123")],
        )

    def test_a_url_without_a_port_takes_its_scheme_default(self):
        https = timer_subject.web_addresses("curl https://deploy.innotel.us/api/v1/health")
        self.assertEqual(https, [("deploy.innotel.us", 443)])
        http = timer_subject.web_addresses("curl http://example.test/health")
        self.assertEqual(http, [("example.test", 80)])

    def test_a_port_nothing_can_listen_on_is_not_a_subject(self):
        self.assertEqual(timer_subject.web_addresses("curl http://host.test:99999/x"), [])
        self.assertEqual(timer_subject.web_addresses("curl http://host.test:0/x"), [])

    def test_an_endpoint_that_does_not_answer_is_a_failure(self):
        timers = [unit(
            host="i2",
            timer="i3-alive.timer",
            execs=["/root/i3-alive-check.sh"],
        )]
        present = {
            ("i2", "program", "/root/i3-alive-check.sh"): True,
            ("i2", "net", "192.168.1.53:8443"): False,
        }
        result = timer_subject.audit(timers, present)
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.failures], ["timer_network_unreachable"])
        finding = result.failures[0]
        self.assertIn("192.168.1.53:8443", finding.message)
        self.assertIn("endpoint moved and the timer stayed", finding.message)

    def test_a_declared_endpoint_that_answers_is_clean(self):
        timers = [unit(
            host="i2",
            timer="i3-alive.timer",
            execs=["/root/i3-alive-check.sh"],
        )]
        present = {
            ("i2", "program", "/root/i3-alive-check.sh"): True,
            ("i2", "net", "192.168.1.53:8443"): True,
        }
        self.assertTrue(timer_subject.audit(timers, present).ok)

    def test_a_declared_instance_a_script_names_is_checked(self):
        # coolify-server-health runs `incus exec coolify`; the unit names only the script.
        timers = [unit(
            host="i5",
            timer="coolify-server-health.timer",
            execs=["/root/coolify-server-health.sh"],
        )]
        present = {
            ("i5", "program", "/root/coolify-server-health.sh"): True,
            ("i5", "instance", "coolify"): False,
        }
        result = timer_subject.audit(timers, present)
        self.assertEqual([f.code for f in result.failures], ["timer_instance_missing"])
        self.assertIn("coolify", result.failures[0].message)

    def test_the_probe_connects_to_the_endpoint(self):
        script = timer_subject.presence_probe([("net", "192.168.1.53:8443")])
        self.assertIn("/dev/tcp/192.168.1.53/8443", script)
        self.assertIn("timeout 5", script)


if __name__ == "__main__":
    unittest.main()
