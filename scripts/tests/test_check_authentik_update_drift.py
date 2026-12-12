#!/usr/bin/env python3
"""Unit tests for check-authentik-update-drift.py — the i2 rollback files against the repo.

The property: `/usr/local/sbin/authentik-update` and the runbook beside the dumps are the
revision's copies of `scripts/authentik-update.sh` and `scripts/ROLLBACK.md`. A hand edit on
the host leaves the updater working and the repository wrong, and nothing else compares the
two.

Two silences matter as much as the comparison:
  * a file the host does not carry is a failure, not a note — the rollback material is what an
    upgrade that went wrong is undone with;
  * a host that does not answer is a finding, never a pass.

Nothing here reaches a network: the revision is a throwaway repository and `ssh` is faked.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

CHECK = SCRIPTS / "check-authentik-update-drift.py"
REAL_RUN = subprocess.run

SCRIPT_PATH, SCRIPT_LOCUS = "/usr/local/sbin/authentik-update", "scripts/authentik-update.sh"
BOOK_PATH, BOOK_LOCUS = ("/var/lib/authentik-update/backups/ROLLBACK.md",
                         "scripts/ROLLBACK.md")
SCRIPT_TEXT = "# authentik-update, the revision's copy\n"
BOOK_TEXT = "# rollback runbook, the revision's copy\n"


def _load():
    spec = importlib.util.spec_from_file_location("check_authentik_update_drift", CHECK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check = _load()


def reader(mapping: dict[str, bytes]):
    return lambda path: mapping.get(path)


REVISION = {SCRIPT_LOCUS: SCRIPT_TEXT.encode(), BOOK_LOCUS: BOOK_TEXT.encode()}


def short(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()[:12]


def sha_lines(entries: dict[str, str]) -> str:
    """`sha256sum` output for the named files, as the host would print it."""
    return "".join(f"{hashlib.sha256(text.encode()).hexdigest()}  {path}\n"
                   for path, text in entries.items())


def fake_ssh(stdout: str = "", returncode: int = 0, error: Exception | None = None):
    """`subprocess.run` with ssh answered here and every other command run for real."""

    def run(argv, **kwargs):
        if argv[0] != "ssh":
            return REAL_RUN(argv, **kwargs)
        if error is not None:
            raise error
        return subprocess.CompletedProcess(argv, returncode, stdout, "error")

    return run


class Comparison(unittest.TestCase):
    def test_matching_copies_produce_nothing(self):
        listing = {SCRIPT_PATH: short(SCRIPT_TEXT), BOOK_PATH: short(BOOK_TEXT)}
        found, compared = check.compare("i2", listing, reader(REVISION))
        self.assertEqual(found, [])
        self.assertEqual(compared, 2)

    def test_a_hand_edit_carries_both_digests(self):
        listing = {SCRIPT_PATH: short(SCRIPT_TEXT + "# hand edit\n"),
                   BOOK_PATH: short(BOOK_TEXT)}
        found, _ = check.compare("i2", listing, reader(REVISION))
        self.assertEqual([(m.kind, m.path, m.host) for m in found],
                         [("drifted", SCRIPT_PATH, "i2")])
        self.assertNotEqual(found[0].installed_digest, found[0].revision_digest)

    def test_a_file_the_host_does_not_have_is_missing_not_drifted(self):
        listing = {BOOK_PATH: short(BOOK_TEXT)}
        found, compared = check.compare("i2", listing, reader(REVISION))
        self.assertEqual([(m.kind, m.path) for m in found], [("missing", SCRIPT_PATH)])
        self.assertEqual(found[0].installed_digest, "")
        self.assertEqual(compared, 2)

    def test_a_revision_without_the_copy_refuses_to_compare(self):
        with self.assertRaises(check.Unreadable):
            check.compare("i2", {}, reader({SCRIPT_LOCUS: SCRIPT_TEXT.encode()}))


class Findings(unittest.TestCase):
    def test_drift_fails_with_both_digests_in_the_message(self):
        mismatch = check.Mismatch(SCRIPT_PATH, "aaaaaaaaaaaa", "bbbbbbbbbbbb", "i2")
        result = check.audit([mismatch], 2, [], "i2")
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.findings], ["drifted"])
        self.assertIn("aaaaaaaaaaaa", result.findings[0].message)
        self.assertIn("bbbbbbbbbbbb", result.findings[0].message)

    def test_a_missing_file_is_a_failure(self):
        mismatch = check.Mismatch(BOOK_PATH, "aaaaaaaaaaaa", "", "i2", kind="missing")
        result = check.audit([mismatch], 2, [], "i2")
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.findings], ["missing"])

    def test_an_unreachable_host_fails_rather_than_passing(self):
        result = check.audit([], 0, ["i2 (192.168.1.52): timed out"], "i2")
        self.assertFalse(result.ok)
        self.assertEqual([f.code for f in result.findings], ["unreachable"])

    def test_a_clean_run_says_how_many_files_it_compared(self):
        result = check.audit([], 2, [], "i2")
        self.assertTrue(result.ok)
        self.assertEqual([f.level for f in result.findings], ["note"])
        self.assertIn("2 file(s)", result.findings[0].message)


class Hosts(unittest.TestCase):
    def test_name_and_address(self):
        self.assertEqual(check.parse_hosts(["i2=192.168.1.52"]), [("i2", "192.168.1.52")])

    def test_a_bare_address_is_its_own_name(self):
        self.assertEqual(check.parse_hosts(["192.168.1.52"]), [("192.168.1.52", "192.168.1.52")])

    def test_an_empty_spec_is_refused(self):
        with self.assertRaises(check.Unreadable):
            check.parse_hosts([""])


class WholeRun(unittest.TestCase):
    """`main` against a real (throwaway) git repository and a faked ssh."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name)
        self.write(SCRIPT_LOCUS, SCRIPT_TEXT)
        self.write(BOOK_LOCUS, BOOK_TEXT)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "-m", "the revision")

    def tearDown(self):
        self.dir.cleanup()

    def write(self, path: str, text: str) -> None:
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def git(self, *args: str) -> None:
        """`--no-verify`: the estate installs its own commit hooks, and this repository
        exists only to be read back by `git show`."""
        done = REAL_RUN(["git", "-C", str(self.repo), "-c", "user.name=t",
                         "-c", "user.email=t@t", *args], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def run_main(self, **ssh) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(check.subprocess, "run", fake_ssh(**ssh)):
            with redirect_stdout(out), redirect_stderr(err):
                code = check.main(["--repo", str(self.repo), "--ref", "HEAD"])
        return code, out.getvalue(), err.getvalue()

    def test_the_revisions_copies_exit_zero(self):
        code, out, _ = self.run_main(stdout=sha_lines({SCRIPT_PATH: SCRIPT_TEXT,
                                                       BOOK_PATH: BOOK_TEXT}))
        self.assertEqual(code, 0)
        self.assertIn("OK", out)
        self.assertIn("2 file(s)", out)

    def test_a_difference_on_the_host_exits_one(self):
        code, out, _ = self.run_main(stdout=sha_lines({SCRIPT_PATH: SCRIPT_TEXT + "# edit\n",
                                                       BOOK_PATH: BOOK_TEXT}))
        self.assertEqual(code, 1)
        self.assertIn("DRIFT", out)
        self.assertIn(SCRIPT_PATH, out)
        self.assertNotIn(BOOK_PATH, out)

    def test_a_host_without_the_runbook_exits_one(self):
        code, out, _ = self.run_main(stdout=sha_lines({SCRIPT_PATH: SCRIPT_TEXT}))
        self.assertEqual(code, 1)
        self.assertIn("MISSING", out)
        self.assertIn(BOOK_PATH, out)

    def test_an_unreachable_host_exits_one_and_says_why(self):
        code, out, _ = self.run_main(returncode=255)
        self.assertEqual(code, 1)
        self.assertIn("UNREAD", out)

    def test_a_revision_without_the_runbook_exits_two(self):
        (self.repo / BOOK_LOCUS).unlink()
        self.git("commit", "-q", "--no-verify", "-am", "drop the runbook")
        code, _, err = self.run_main(stdout="")
        self.assertEqual(code, 2)
        self.assertIn(BOOK_LOCUS, err)


if __name__ == "__main__":
    unittest.main()
