#!/usr/bin/env python3
"""The pin job's password repair.

A redeploy recreates the console with `ADMIN_PASSWORD` in its environment and the older
hash still on the volume, so the job meets HTTP 401 and has to move the volume, not the
environment. It also has to do that without knowing whether the image named the account
`admin` or `admin@innotel.us` — the image has done both, within one afternoon.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

RECONCILER = Path(__file__).resolve().parents[1] / "ensure-console-ami.py"

#: What the setter answers when asked for an account that does not exist, copied from the
#: container on 2026-11-30 while the image's account was the address.
PROBE = "No user '__no_such_user__'. Existing: admin@innotel.us\n"


def load():
    spec = importlib.util.spec_from_file_location("ensure_console_ami", RECONCILER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Accounts(unittest.TestCase):
    def setUp(self):
        self.job = load()

    def test_the_probe_names_the_account_the_image_created(self):
        with mock.patch.object(self.job, "run_any", return_value=(2, PROBE)):
            self.assertEqual(self.job.console_users("192.168.1.52", "console", None),
                             ["admin@innotel.us"])

    def test_several_accounts_are_read_as_a_list(self):
        with mock.patch.object(self.job, "run_any",
                               return_value=(2, "No user 'x'. Existing: admin@innotel.us, ops\n")):
            self.assertEqual(self.job.console_users("h", "c", None),
                             ["admin@innotel.us", "ops"])

    def test_an_unreadable_account_list_is_not_a_guess(self):
        with mock.patch.object(self.job, "run_any",
                               return_value=(2, "Warning: key\ncontainer not found\n")):
            with self.assertRaises(self.job.Unreadable):
                self.job.console_users("h", "c", None)

    def test_the_probe_goes_in_on_stdin_and_never_in_the_argument_list(self):
        # The image refuses an argument password (usage text, exit 2) since 2026-12-01,
        # which is exactly how this job failed every ten minutes without saying so.
        with mock.patch.object(self.job, "run_any", return_value=(2, PROBE)) as asked:
            self.job.console_users("h", "c", None)
        command = asked.call_args.args[0][-1]
        self.assertIn("docker exec -i c", command)
        self.assertIn("printf %s", command)
        self.assertIn("| node server/set-password.js __no_such_user__", command)
        self.assertNotIn("set-password.js __no_such_user__ " + self.job.PROBE_TEXT,
                         command)


class Alignment(unittest.TestCase):
    def setUp(self):
        self.job = load()

    def test_the_password_is_piped_from_the_container_environment(self):
        with mock.patch.object(self.job, "run", return_value="") as ran:
            self.job.set_console_password("h", "c", "admin", None)
        command = ran.call_args.args[0][-1]
        self.assertIn("docker exec -i c sh -lc", command)
        self.assertIn('printf %s "$ADMIN_PASSWORD" | node server/set-password.js admin',
                      command)
        self.assertNotIn("$ADMIN_PASSWORD\"'", command.replace("\\\"", "\""))

    def test_the_declared_account_is_the_one_that_moves(self):
        with mock.patch.object(self.job, "console_users",
                               return_value=["other", "admin@innotel.us"]), \
             mock.patch.object(self.job, "set_console_password") as setter:
            user = self.job.align_console_password("h", "c", None)
        self.assertEqual(user, "admin@innotel.us")
        setter.assert_called_once_with("h", "c", "admin@innotel.us", None)

    def test_a_renamed_account_is_used_instead_of_failing(self):
        with mock.patch.object(self.job, "console_users", return_value=["admin"]), \
             mock.patch.object(self.job, "set_console_password") as setter:
            user = self.job.align_console_password("h", "c", None)
        self.assertEqual(user, "admin")
        setter.assert_called_once_with("h", "c", "admin", None)

    def test_an_empty_database_is_refused_rather_than_invented(self):
        with mock.patch.object(self.job, "console_users", return_value=[]):
            with self.assertRaises(self.job.Unreadable):
                self.job.align_console_password("h", "c", None)

    def test_a_name_that_could_break_the_command_is_refused(self):
        with mock.patch.object(self.job, "run",
                               side_effect=AssertionError("must not run")):
            with self.assertRaises(self.job.Unreadable):
                self.job.set_console_password("h", "c", "admin'; rm -rf /", None)


if __name__ == "__main__":
    unittest.main()
