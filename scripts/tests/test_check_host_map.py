#!/usr/bin/env python3
"""Unit tests for check-host-map.py — the rows, and how a container row is asked.

The map grew a second kind of row: a container has no root login of its own, so
`root@<container>` answers `Permission denied` while the container is healthy. The
check reads those rows through the host named in the Kind column. What has to hold
is that the kind is read from the row rather than guessed, that a container is
never mistaken for a host, and that only the container rows take the `incus exec`
path — a host that quietly went through another host would be a check that cannot
report the host is down.

The module under test has hyphens in its filename, so it is loaded by path.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

CHECK = SCRIPTS / "check-host-map.py"

TABLE = """# Host map

| Address | Hostname | Kind | What runs there | Verified |
|---|---|---|---|---|
| `192.168.1.51` | `i1` | Incus host (bare metal) | five containers | `incus list` |
| `192.168.1.22` | `terminal` | container on `i4` | termix | `docker ps` |
| `192.168.1.54` | `i4` | Incus host (bare metal) | four containers | `incus list` |
| `192.168.1.56` | `monarch` | container on **`i5`** | media | `docker ps` |
"""


def _load():
    spec = importlib.util.spec_from_file_location("check_host_map", CHECK)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


chm = _load()


class HostMapCase(unittest.TestCase):
    def setUp(self):
        self.doc = Path(tempfile.mkdtemp()) / "host-map.md"
        self.doc.write_text(TABLE)
        self._saved = chm.DOC
        chm.DOC = self.doc

    def tearDown(self):
        chm.DOC = self._saved

    def test_every_row_is_read_with_its_kind(self):
        self.assertEqual(
            chm.rows(),
            [
                ("192.168.1.51", "i1", "Incus host (bare metal)"),
                ("192.168.1.22", "terminal", "container on `i4`"),
                ("192.168.1.54", "i4", "Incus host (bare metal)"),
                ("192.168.1.56", "monarch", "container on **`i5`**"),
            ],
        )

    def test_the_header_is_not_a_row(self):
        self.assertEqual(len(chm.rows()), 4)

    def test_only_hosts_are_indexed_by_name(self):
        self.assertEqual(chm.host_addresses(chm.rows()), {"i1": "192.168.1.51", "i4": "192.168.1.54"})

    def test_a_container_names_its_parent(self):
        self.assertEqual(chm.container_host("container on `i4`"), "i4")
        self.assertEqual(chm.container_host("container on **`i5`**"), "i5")
        self.assertIsNone(chm.container_host("Incus host (bare metal)"))

    def test_a_container_row_is_asked_through_its_host(self):
        argv = chm.argv_for("ssh -o BatchMode=yes", "192.168.1.22", chm.PROBE, "192.168.1.54", "terminal")
        self.assertEqual(argv[:2], ["ssh", "-o"])
        self.assertEqual(argv[-2], "root@192.168.1.54")
        self.assertIn("incus exec terminal", argv[-1])
        self.assertNotIn("root@192.168.1.22", argv)

    def test_a_host_row_is_asked_directly(self):
        argv = chm.argv_for("ssh -o BatchMode=yes", "192.168.1.51", chm.PROBE)
        self.assertEqual(argv[-2], "root@192.168.1.51")
        self.assertEqual(argv[-1], chm.PROBE)


if __name__ == "__main__":
    unittest.main()
