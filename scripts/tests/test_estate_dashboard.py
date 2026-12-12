#!/usr/bin/env python3
"""The provisioned estate-checks dashboard must stay loadable and pointed at the checks.

A dashboard is code in this repo (it is provisioned read-only from
`extensions/monitoring/grafana/dashboards`), so it can break the same way anything else
can: a malformed file leaves Grafana with no dashboard and nothing in CI notices, and a
Grafana-generated datasource uid breaks every panel's query (the datasource pins `uid:
prometheus` for exactly that reason — see provisioning/datasources/datasource.yml).

This is also where the dashboard and the checks are held together. The panels query
`innotel_estate_check`, the family `scripts/estate_check.py` writes; if that name or the
latency metric changes, this fails rather than leaving a dashboard that quietly shows
nothing.
"""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DASHBOARDS = ROOT / "extensions/monitoring/grafana/dashboards"
DASHBOARD = DASHBOARDS / "estate-checks.json"
UNIT = ROOT / "systemd" / "estate-checks.service"
DATASOURCE_UID = "prometheus"


class DashboardCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = DASHBOARD.read_text(encoding="utf-8")
        cls.doc = json.loads(cls.raw)

    def test_it_is_valid_json_with_an_identity(self):
        self.assertTrue(self.doc["title"])
        self.assertEqual(self.doc["uid"], "innotel-estate-checks")

    def test_it_is_not_ui_editable(self):
        # Provisioned dashboards are versioned here, not clicked into existence.
        self.assertFalse(self.doc["editable"])

    def test_every_panel_and_target_uses_the_pinned_datasource(self):
        panels = self.doc["panels"]
        self.assertTrue(panels, "a dashboard with no panels shows nothing")
        for panel in panels:
            self.assertEqual(panel["datasource"]["uid"], DATASOURCE_UID, panel["title"])
            for target in panel["targets"]:
                self.assertEqual(target["datasource"]["uid"], DATASOURCE_UID, panel["title"])

    def test_panel_ids_are_unique(self):
        ids = [panel["id"] for panel in self.doc["panels"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_it_queries_the_shared_metric_family(self):
        self.assertIn("innotel_estate_check", self.raw)

    def test_it_charts_the_address_latency_the_check_publishes(self):
        # The panel that makes the power-save regression visible; if the metric is renamed
        # the dashboard must be renamed with it.
        self.assertIn("innotel_estate_check_address_latency_ms", self.raw)

    def test_it_charts_the_disk_headroom_the_check_publishes(self):
        self.assertIn("innotel_estate_check_host_disk_percent", self.raw)

    def test_it_shows_whether_the_alert_receiver_delivered(self):
        # The one number that says a silenced receiver is not a healthy one; if the check
        # is renamed the panel must go with it, or the dashboard shows a stale green.
        self.assertIn("innotel_estate_check_alert_delivered", self.raw)

    def test_it_shows_how_many_mail_auth_records_resolved(self):
        # The panel that makes a dropped SPF/DKIM/DMARC record visible; if the check's
        # metric is renamed the panel must go with it, or the dashboard shows a stale green.
        self.assertIn("innotel_estate_check_mail_auth_records_ok", self.raw)

    def test_it_shows_the_messages_a_tightened_dmarc_policy_would_drop(self):
        # The number the `p=reject` decision is waiting on. `p=reject` fails silently —
        # unaligned mail is dropped and the symptom is a reset link that never arrives —
        # so this has to be visible before the policy moves, not after.
        self.assertIn("innotel_estate_check_dmarc_messages_both_fail", self.raw)

    def test_it_shows_what_a_green_check_noticed(self):
        # A note is true and is not a failure, so it reaches no alert — which is why it has
        # to reach the page. Before 2026-10-29 the notes went to the terminal only, and a
        # green row that had noticed three things read exactly like one that had noticed
        # nothing.
        self.assertIn("innotel_estate_check_note", self.raw)
        self.assertIn("innotel_estate_check_notes", self.raw)
        panel = next(p for p in self.doc["panels"] if p["title"] == "What the checks noticed")
        self.assertEqual([t["expr"] for t in panel["targets"]], ["innotel_estate_check_note"])
        row = next(p for p in self.doc["panels"]
                   if p["title"] == "Status, failures, warnings and notes by check")
        self.assertIn("innotel_estate_check_notes", [t["expr"] for t in row["targets"]])

    def test_the_reporting_threshold_matches_the_checks_the_unit_runs(self):
        # "Checks reporting" goes green at a number, and that number is how many checks
        # should be publishing — which is what the unit decides, one ExecStart line each.
        # Let to drift by hand, the panel reads either a permanent red or a green that
        # tolerates a check going silent, which is the silence this dashboard exists to
        # break. `check-mail-relay` arrived on 2026-10-09 and moved this from 7 to 8;
        # `check-authentik-privilege` arrived on 2026-10-23 and moved it from 9 to 10;
        # `check-mount-stacks` arrived on 2026-10-29 and moved it from 14 to 15, and
        # `check-media-doors` the same day took it to 17. `check-edge-vhost-pins` took it
        # to 24 on 2026-11-09: the pins were compared to the file, and the row to the
        # file, but never the pin to the row — which is the comparison that would have
        # caught the TV door's repair being undone by its own panel.
        # `check-vault-mount` (2026-11-14) took the unit to 25 and the number was left
        # at 24 — the exact drift this test exists to catch, and it did: a threshold one
        # short is a green panel that tolerates one silent check. `check-mail-identities`
        # took it to 26 the same day, `check-vault-disk` to 27, and `check-orion-signin` to
        # 28; all four are counted now. `check-stalwart-oidc-preflight` took it to 29 on
        # 2026-11-14, published rather than remembered for the same reason the mail copy
        # is: every half-done subset of that apply looks identical from outside.
        # `check-atheniq-doors` took it to 30 the same day: the classroom's gate fails by
        # being absent rather than by breaking, so nothing else in the estate would say so.
        # `check-installed-checks` took it to 31 on 2026-11-15. The guard compared the
        # install to the revision only when somebody installed, so a copy replaced after
        # a clean install was invisible to every panel here: 30 checks reported, one of
        # them asserting an older revision of itself. `check-unit-drift` took it to 32
        # the same day: the estate's own units installed on a host by hand, against the
        # repository's copies, so a unit edited during an incident is a failing check.
        # `check-scan-share` took it to 40 on 2026-11-19: the household's read-only door
        # onto the scanner's folder is granted by a Samba stanza, so the writer probe and
        # the refused second writer are the only things that assert it.
        # `check-zombie-processes` took it to 33 later that day, counting unreaped
        # children on all four hosts: a container that leaks them holds the PID space it
        # was given, `docker exec` fails against it, and nothing else here looks at the
        # reaper. The two lines met in this merge, so 33 is neither side's number.
        # `check-pbx-sso` is the 45th (2026-11-25). The number had drifted four behind
        # the unit's own list by then — the same silent green, four checks wide, that this
        # test exists to catch, and it had been green on the panel while it drifted.
        # `check-pbx-console` is the 46th, the same day: the console's AMI link read
        # "Simulated" twice while every other light was green. `check-pbx-moh` is the
        # 47th: the classes are published through a mount from the console's volume, and
        # a mount dropped by a redeploy leaves a directory of subdirectories that
        # `mode=files` plays as silence — no door closes, so nothing else reports it.
        # `check-npm-vhost-dns` is the 48th (2026-11-29): `app.monarch.innotel.us` and
        # `grafana.pbx.it.com` were enabled vhosts with no record in DNS, which every
        # other edge check is blind to because each one starts from a name.
        # `check-timer-subject` is the 49th, the same day: two timers had been left on
        # hosts their subject had moved off, and a failed oneshot was the only trace.
        # `check-t54w-phone` is the 50th (2026-12-01): the reception handset's line can
        # stop registering while every door answers, so no other check here sees it.
        # `check-pbx-webrtc` is the 51st, the same day: the WSS path a browser softphone
        # takes, added to the unit in the commit that followed the desk-phone check —
        # and the threshold was left at 49 through both, the drift this test caught.
        # `check-gateway-providers` is the 52nd (2026-12-07): both Antigravity refresh
        # tokens were rejected by Google and nothing in the estate read the gateway's
        # provider state, so a dead credential was invisible until a route failed.
        # `check-authentik-update-drift` is the 53rd (2026-12-12): the updater installed
        # on i2 and the rollback runbook beside its dumps were put under version control
        # that day, and the copy that runs is still the host's — so a hand edit there
        # leaves the repository describing another file, and the rollback is the one
        # procedure that cannot be rehearsed before it is needed.
        unit = UNIT.read_text(encoding="utf-8")
        checks = set(re.findall(r"/opt/innotel/estate-checks/(check-[a-z0-9-]+)\.py", unit))
        self.assertTrue(checks, "the unit must run the checks")
        panel = next(p for p in self.doc["panels"] if p["title"] == "Checks reporting")
        green = panel["fieldConfig"]["defaults"]["thresholds"]["steps"][-1]["value"]
        self.assertEqual(green, len(checks), f"the unit runs {sorted(checks)}")
        # The count sat at 50 while four checks were missing from the unit: 47
        # checks plus `probe_audit`, `sso_ping` and one series still inside Prometheus's
        # five-minute staleness window. The `unless`-style exclusion names the two separate
        # jobs on the edge that publish the same metric family, because the panel counts
        # the unit's checks and not every writer of `last_run_timestamp`.
        self.assertIn('check!~"probe_audit|sso_ping"', panel["targets"][0]["expr"])

    def test_it_shows_the_processes_stuck_for_over_an_hour(self):
        # The check arrived on 2026-11-02 after an 18-hour `docker exec` took i4 to load 13
        # with nothing misconfigured, so no other panel could see it. Its series has to be
        # on the page, or the check's findings live only in a textfile nobody opens.
        self.assertIn("innotel_estate_stuck_processes", self.raw)
        panel = next(p for p in self.doc["panels"] if p["title"] == "Stuck processes")
        self.assertEqual([t["expr"] for t in panel["targets"]], ["innotel_estate_stuck_processes"])

    def test_it_shows_which_music_on_hold_class_lost_its_audio(self):
        # `check-pbx-moh.py` publishes a count per class and side. The status panel says the
        # check is red; this one says which class, which is the difference between a page
        # and a five-minute investigation. If the metric is renamed the panel must move
        # with it, or the page goes quiet exactly when hold music does.
        self.assertIn("innotel_estate_check_moh_files", self.raw)
        panel = next(p for p in self.doc["panels"]
                     if p["title"] == "Music on hold: files per class")
        self.assertEqual([t["expr"] for t in panel["targets"]],
                         ["innotel_estate_check_moh_files"])

    def test_the_rationale_is_written_where_the_next_reader_looks(self):
        # Grafana ignores unknown top-level keys, which is what lets `__comment` carry the
        # "why" beside the JSON rather than in a separate doc nobody opens.
        self.assertIsInstance(self.doc.get("__comment"), str)
        self.assertIn("estate_check", self.doc["__comment"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
