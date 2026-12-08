#!/usr/bin/env python3
"""The count in the prose is the number of checks the unit runs.

The unit's `ExecStart=` lines are the install inventory, so they are also the only
honest count of the checks: `test_estate_dashboard.py` holds the panel's threshold to
them, and this file holds the prose to them. Three places quote the number — the
rebuild runbook's verification step, the unit's JOBS comment and the docstring of the
script that drains the queue — and each has been left behind by checks added after it:
the runbook verified 49/49 while the unit ran 52, and both comments still described a
39-check run. A count that drifts reads as a healthy estate, which is the one thing a
rebuild step and a comment about the drain must not do.

Each place is asserted on its own so a failure names the file that needs the edit.
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "systemd" / "estate-checks.service"
RUNBOOK = ROOT / "docs" / "rebuild-i2-i4-zfs.md"
RUNNER = ROOT / "scripts" / "run-estate-checks.py"

CHECK = re.compile(r"/opt/innotel/estate-checks/(check-[a-z0-9-]+)\.py")
PRESENT = re.compile(r"[Tt]he unit runs (\d+) checks")
VERIFIED = re.compile(r"the estate checks are (\d+)/(\d+)")


class EstateCheckCountCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.unit = UNIT.read_text(encoding="utf-8")
        cls.count = len(set(CHECK.findall(cls.unit)))
        assert cls.count > 1, "the unit must name its checks on ExecStart lines"

    def _quoted(self, pattern, text, where):
        found = pattern.findall(text)
        self.assertEqual(1, len(found),
                         f"{where} must state the count once, in the present tense")
        return found[0]

    def test_the_runbook_verifies_what_the_unit_runs(self):
        passed, total = self._quoted(VERIFIED, RUNBOOK.read_text(encoding="utf-8"),
                                     "docs/rebuild-i2-i4-zfs.md")
        self.assertEqual(str(self.count), total,
                         f"the runbook verifies {passed}/{total} and the unit runs "
                         f"{self.count} checks; update the step when a check is added")
        self.assertEqual(passed, total, "the verification step must expect every check")

    def test_the_unit_comment_counts_what_the_unit_runs(self):
        quoted = self._quoted(PRESENT, self.unit, "systemd/estate-checks.service")
        self.assertEqual(str(self.count), quoted,
                         f"the unit comment says {quoted} checks and the unit runs "
                         f"{self.count}; update the sentence when a check is added")

    def test_the_drain_docstring_counts_what_the_unit_runs(self):
        tree = ast.parse(RUNNER.read_text(encoding="utf-8"))
        docstring = ast.get_docstring(tree) or ""
        self.assertTrue(docstring, "run-estate-checks.py lost its docstring")
        quoted = self._quoted(PRESENT, docstring, "scripts/run-estate-checks.py")
        self.assertEqual(str(self.count), quoted,
                         f"the docstring says {quoted} checks and the unit runs "
                         f"{self.count}; update the sentence when a check is added")


if __name__ == "__main__":
    unittest.main()
