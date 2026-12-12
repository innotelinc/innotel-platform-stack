#!/usr/bin/env python3
"""The alert rules and the checks they watch must name the same checks.

`EstateCheckStale` and `EstateCheckNotPinned` key on a series, so they can only speak
about a check whose textfile reached node-exporter. `EstateCheckAbsent` is the rule that
catches the other case — a check that never reported at all — and it can only do that
because it lists each known check by name, one `absent(...)` branch each. That list is
the one place the rule set and the checks can silently drift: add a fourth check with no
branch, and its absence is invisible again, which is the failure the whole rule exists to
close (`docs/container-placement.md` §2026-10-01).

So this reads the checks' `CHECK` constants and the rule file, and fails if the two sets
are not the same. It parses the YAML as text on purpose — the point is the presence of a
branch per check, and that is a string, not a structure.
"""
from __future__ import annotations

import importlib.util
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
RULES = ROOT / "extensions/monitoring/prometheus/rules/estate-checks.yml"
TESTS = ROOT / "extensions/monitoring/prometheus/rules/tests/estate-checks.test.yml"

sys.path.insert(0, str(SCRIPTS))

#: The scripts that publish the shared metric family, each exporting `CHECK`.
CHECK_SCRIPTS = [
    # The install guard's `--verify`, on the timer (2026-11-15): every file the unit runs,
    # against `scripts/<name>` at `origin/main`. A copy replaced after a clean install is
    # otherwise invisible: the checks keep running and keep publishing, asserting an older
    # revision of themselves.
    "check-installed-checks",
    # The scanner's folder, exercised over real SMB rather than only on the filesystem
    # (2026-11-19): the write bit on `Scans` is granted by a Samba stanza, and a stanza is
    # a file — `read only` dropped hands every reader the write bit with no other symptom.
    "check-scan-share",
    # Every other unit this host carries, against `systemd/<name>` at the revision
    # (2026-11-15). The estate keeps its units in the repository and installs them by
    # hand; nothing compared the two until this.
    "check-unit-drift",
    # The authentik rollback files on i2, against `scripts/` (2026-12-12): the updater the
    # update timer runs, and the runbook beside the dumps it writes. Both are the host's
    # copy, so a hand edit there leaves the repository describing another file — and a
    # missing one is what the upgrade that went wrong would look for. It arrived with a
    # branch, because a check whose absence is silent is the failure this list exists to
    # catch.
    "check-authentik-update-drift",
    "check-container-addresses",
    "check-container-limits",
    "check-estate-inventory",
    "check-address-latency",
    "check-host-disk",
    "check-alert-delivery",
    "check-mail-auth",
    "check-mail-relay",
    "check-group-compose-freshness",
    "check-authentik-privilege",
    "check-sso-callbacks",
    "check-dmarc-alignment",
    # The edge's own two invariant checks and the mount table. They were added to the
    # timer on 2026-10-29 without branches here, which is exactly the silence this test
    # exists to catch: a textfile that stops arriving would have alerted on nothing.
    "check-edge-vhost-targets",
    # The pin: a pinned door's target must hold in NPM's *row*, not only in the file NPM
    # regenerates from it, and a name that must stay a redirect must not gain a proxy
    # host. It arrived with the rule branch, because a check whose absence is silent is
    # the failure this list exists to catch.
    "check-edge-vhost-pins",
    "check-edge-sso-door",
    # The PBX's Authentik-only sign-in (2026-11-25). Three owners outside this repo can
    # undo it: NPM's row, `gui_auth.php` (framework code an upgrade overwrites), and the
    # `raw PREROUTING` rule a docker restart loses. Its arrival moved the dashboard's
    # reporting threshold with it, in the same change.
    "check-pbx-sso",
    # The console's live AMI link (2026-11-25), added the day the page read "Simulated ·
    # AMI connection closed" while every other check was green: the sidecar, the stored
    # settings and the console's own client are three owners outside this repo, and the
    # link can go down without a single door closing.
    "check-pbx-console",
    # The audio a call on hold plays (2026-11-25), added with the mount and the class
    # definition that publish it. Three owners outside this repository can drop it and
    # leave the PBX answering everything while `mode=files` plays silence, so a textfile
    # that stops arriving must be named rather than read as a quiet green.
    # The desk phone on reception (2026-12-01): registered, served a usable MAC file, and on
    # the default dial plan. Its line can stop registering while every door answers; the
    # file the terminals console serves can carry an empty server, which the handset
    # ignores by keeping its last config; and a dial-plan rewrite put back on the handset
    # means numbers are not dialled as typed. It arrived with a branch, because a check
    # whose absence is silent is the failure this list exists to catch.
    "check-t54w-phone",
    "check-pbx-moh",
    # The WSS registration path a browser takes (2026-12-01). It was added to the timer
    # with a branch but without this line, so the guard did not know the check existed.
    "check-pbx-webrtc",
    "check-mount-stacks",
    # The mail server's traffic, which is the only source the mail dashboard has.
    "check-mail-traffic",
    # NPM's host list against the vhost files it wrote: a deleted row whose file still
    # proxies, and a row whose port no longer matches the file nginx serves.
    "check-npm-config-drift",
    # The name every enabled row publishes (2026-11-29): `app.monarch.innotel.us`
    # answered 200 by name with no DNS record, and row 185 `grafana.pbx.it.com` was the
    # same fault in `pbx.it.com`. A vhost nobody can look up is invisible to every check
    # that starts from a name, so its own absence has to be named. It arrived with a
    # branch.
    "check-npm-vhost-dns",
    # A timer installed where its subject no longer lives (2026-11-29). `media-db-backup`
    # stayed on i2 after `monarch` went to i5 and `totp-guard` stayed on i3 after `auth`
    # went to i2; both fired on schedule into a host that could not do the work, and the
    # only symptom was a failed oneshot nobody read. It arrived with a branch, because a
    # check whose absence is silent is the failure this list exists to catch.
    "check-timer-subject",
    # Written on the edge on 2026-10-27 after a `docker exec` sat for 18 h 20 m and took
    # i4 to load 13, then left there unowned for six days: the script lived in
    # /opt/innotel/estate-checks and published nothing, so it was the same silence this
    # list exists to catch — a check that exists is not a check that runs.
    "check-stuck-processes",
    # Publishing since before this list was complete, which is why their absence was
    # the silence the rule exists for: a textfile that stops arriving alerts on nothing.
    "check-deploy-door",
    "check-mail-sso",
    "check-stalwart-oidc-cache",
    # The runbook's own preflight, published every half hour (2026-11-14). The check above
    # reads the copy; this one reads the eleven facts the apply depends on — the units, the
    # leaf's SAN against the upstream the proxy actually uses, the anchor, the DNAT rules,
    # whether the provider answers from inside the container, both users' read access and
    # the bearer probe. It arrived with a branch, because a check whose absence is silent
    # is the failure this list exists to catch.
    "check-stalwart-oidc-preflight",
    # The mailbox -> identity mirror. It is the one job here that retries every fifteen
    # minutes and is deliberately not wired to `OnFailure=` (96 messages a day for one
    # standing cause), so its verdict has to be a series or it is a journal line the next
    # run overwrites — which is why it arrived with a branch rather than after one.
    "check-mail-identities",
    # The vault pair: one asks whether the path is the vault, the other whether the disk
    # under it is still trustworthy. Both arrived with a branch, because a check whose
    # textfile stops arriving must not read as a quiet green.
    "check-vault-mount",
    "check-vault-disk",
    # The Orion NAS door: the proxy's issuer, that issuer's discovery and the redirect the
    # door emits are three statements of one fact, and its failure mode is a 500 at the
    # callback that a bogus code produces too. It arrived with a branch.
    "check-orion-signin",
    # And the one that was missing for two months, found by the test below the first time it
    # ran: `check-media-doors.py` has published `media_doors` into the family since the media
    # estate collapsed onto two names, and had no branch — so the check could have stopped
    # reporting entirely and `EstateCheckAbsent` would not have named it. The list being
    # typed by hand is what let that happen; the test is what stops the next one.
    "check-media-doors",
    # The apps a request crosses (2026-11-17): the doors answered while Radarr was
    # dead behind them, and nothing looked at the app rather than at its door.
    "check-media-apps",
    # What comes back after a reboot (2026-11-17): all nine of i2's instances ran with
    # `boot.autostart=false` on the day the host rejoined, so a reboot would have taken the
    # media stack and its Prometheus offline in silence. It arrived with a branch, because a
    # check whose absence is silent is the failure this list exists to catch.
    "check-container-autostart",
    # The learner-facing door, added the day the class hosts were verified (2026-11-14).
    # `class.atheniq.courses` is where every classroom link in `atheniq-work` goes, and the
    # failure it guards — a 200 where a sign-in should be — is one an app *looks* healthy
    # through: the page loads, the edge answers, every other check is green. It arrived with
    # a branch, because a check whose absence is silent is the failure this list exists to
    # catch.
    "check-atheniq-doors",
    # The zombie count, added 2026-11-15 after two containers leaked unreaped children for
    # weeks with nothing reporting it. It arrived with a branch, because the whole point of
    # the check is that the leak is silent: a textfile that stops arriving must be named.
    "check-zombie-processes",
    # The age of a vault-held credential (2026-11-17): a secret that is never
    # rotated looks identical to one rotated yesterday, which is why nothing else
    # could have reported the Mailjet pair. It arrived with a branch.
    "check-credential-age",
    # And the shape of the history rather than the moment (2026-11-17): a check
    # that goes red and green every few runs costs the same attention as an
    # outage and looks like neither.
    "check-estate-flaps",
    # And whether the gateway can still authenticate the providers it offers
    # (2026-12-07): both Antigravity refresh tokens were rejected by Google and
    # nothing read `provider_connections`, so a dead credential was invisible
    # until a route failed. It arrived with a branch.
    "check-gateway-providers",
    # Who answers a name (2026-11-20): the catalog was served from a container over plain
    # HTTP while the stack itself was healthy, so every check above reported the estate
    # fine and the page still failed. A series that stopped arriving would leave the one
    # question nobody else asks unwatched.
    "check-edge-front-door",
    # retired_instances publishes into the family from the unit already, and had no line
    # here — which is the silent-absence this list exists to catch.
    "check-retired-instances",
    # sso_redirects publishes into the family from the unit already, and carried no
    # line here — the silent absence this list exists to catch.
    "check-sso-redirects",
    # The vault token's own renewal (2026-11-17): the one check that writes, because
    # the credential `check-credential-age` reads is periodic and nothing renewed it.
    # Publishing here is what makes a renewal that stops holding a metric instead of
    # an expiry nobody sees until the check above goes red.
    "check-vault-token-renewal",
    # Three that publish into the family from ExecStart lines the unit already carries,
    # and had no line here: their textfiles could have stopped arriving and
    # `EstateCheckAbsent` - the rule that exists for exactly that - would not have named
    # them. Found by the test below on 2026-11-21, the same way `check-media-doors` was.
    "check-oidc-redirect-agreement",
    "check-smtp-credentials",
    "check-vaultwarden-config-drift",
]

#: Checks that publish `innotel_estate_check_*` without a `scripts/check-*.py` of their
#: own, so there is no `CHECK` constant to import. `probe-audit.sh` reports the healthcheck
#: a container could not run; `sso-ping-probe.sh` is the edge's external `/ping` probe for
#: the distroless oauth2-proxy gates, which cannot carry an in-container healthcheck at
#: all. Both write the same family but live in `/usr/local/sbin`, so they are named here
#: rather than imported - and their absence is a page, since a probe that stops
#: publishing is the silence the rule is for.
EXTERNAL_CHECKS = {"probe_audit", "sso_ping"}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _block(text: str, alert: str) -> str:
    """The text of the `- alert: <alert>` rule, up to the next `- alert:` or the end."""
    start = re.search(rf"^      - alert: {re.escape(alert)}\n", text, re.MULTILINE)
    if start is None:
        raise AssertionError(f"no rule named {alert} in {RULES.name}")
    tail = text[start.end():]
    end = re.search(r"^      - alert: ", tail, re.MULTILINE)
    return tail[: end.start()] if end else tail


def _case(text: str, name: str) -> str:
    """The text of the promtool test's `- name: <name>` case, up to the next case."""
    start = re.search(rf"^  - name: {re.escape(name)}\n", text, re.MULTILINE)
    if start is None:
        raise AssertionError(f"no case named {name} in {TESTS.name}")
    tail = text[start.end():]
    end = re.search(r"^  - name: ", tail, re.MULTILINE)
    return tail[: end.start()] if end else tail


class RuleCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.checks = {_load(name).CHECK for name in CHECK_SCRIPTS} | EXTERNAL_CHECKS
        cls.text = RULES.read_text(encoding="utf-8")

    def test_there_is_an_absent_rule(self):
        self.assertIn("absent(", _block(self.text, "EstateCheckAbsent"))

    def test_every_check_has_an_absent_branch(self):
        block = _block(self.text, "EstateCheckAbsent")
        named = set(re.findall(r'check="([^"]+)"', block))
        self.assertEqual(
            named,
            self.checks,
            "every check must be named in EstateCheckAbsent, or its absence is silent again",
        )

    def test_no_absent_branch_names_a_check_that_does_not_exist(self):
        # The other direction: a removed check leaves a branch that can never fire.
        named = set(re.findall(r'check="([^"]+)"', _block(self.text, "EstateCheckAbsent")))
        self.assertEqual(named - self.checks, set())

    def test_every_script_that_publishes_the_family_is_listed_here(self):
        # The tests above are exact about the two things CHECK_SCRIPTS feeds them — the
        # `CHECK` constants and the rule's branches — and blind to the list itself, which
        # is typed by hand. So a new `check-*.py` could publish a series that nothing can
        # miss, which is the same silence one level up. Membership in the family is not a
        # matter of remembering: `estate_check.write_prom` is what makes a textfile into
        # an `innotel_estate_check_*` series, so importing it is the declaration.
        publishers = {
            path.stem
            for path in sorted(SCRIPTS.glob("check-*.py"))
            # `check-edge-liveness.py` publishes on its own channel by design (it is meant
            # to run on a host that is not the edge, so it cannot depend on the edge's
            # textfile directory); it names no `write_prom` call, which is what keeps this
            # assertion honest rather than special-cased.
            if "write_prom" in path.read_text(encoding="utf-8")
        }
        self.assertEqual(
            sorted(publishers - set(CHECK_SCRIPTS)),
            [],
            "a script that publishes innotel_estate_check needs a line in CHECK_SCRIPTS, "
            "and therefore a branch in EstateCheckAbsent",
        )

    def test_no_two_scripts_claim_one_check_name(self):
        # Everything here is keyed on the label value, so two scripts that declare the same
        # `CHECK` are one series: whichever wrote its textfile last would supply both
        # verdicts, and one door going dark would read as the other one's green. A
        # copy-paste is how this happens, and nothing else in the estate would notice it.
        names = [_load(name).CHECK for name in CHECK_SCRIPTS]
        shared = sorted({name for name in names if names.count(name) > 1})
        self.assertEqual(shared, [], "two checks publishing one series")

    def test_every_listed_check_is_run_by_the_unit(self):
        # And the last direction: a name in this list with no ExecStart passes the branch
        # test while the check never runs, so its branch can never fire either. The unit
        # is the authority for what runs; the dashboard's reporting count is derived from
        # the same file and has its own test.
        unit = (ROOT / "systemd" / "estate-checks.service").read_text(encoding="utf-8")
        run = set(re.findall(r"estate-checks/(check-[a-z0-9-]+)\.py", unit))
        self.assertEqual(
            sorted(set(CHECK_SCRIPTS) - run),
            [],
            "every check in CHECK_SCRIPTS must have an ExecStart, or its absence is silent",
        )

    def test_each_branch_keeps_the_check_label(self):
        # Without label_replace the whole rule fires as one anonymous series, and the
        # annotation cannot say which check went missing.
        block = _block(self.text, "EstateCheckAbsent")
        self.assertEqual(block.count("label_replace("), len(self.checks))
        # The summary is what a reader sees first, so it has to carry the name too.
        self.assertIn("{{ $labels.check }}", block)

    def test_the_other_rules_reference_the_shared_family(self):
        for alert in ("EstateCheckFailing", "EstateCheckCouldNotRun", "EstateCheckStale",
                      "EstateCheckNotPinned", "EstateCheckNotRunning"):
            self.assertIn("innotel_estate_check", _block(self.text, alert), alert)

    def test_the_stale_window_is_a_whole_day(self):
        # The checks run every 30 minutes, so 24h is the point at which "not one clean run
        # for a whole day" is unambiguous. Locked here so a later edit cannot quietly
        # widen the window back to a day-and-change.
        block = _block(self.text, "EstateCheckStale")
        self.assertRegex(block, r">\s*24\s*\*\s*60\s*\*\s*60")
        self.assertIn("24 hours", block)

    def test_a_frozen_textfile_has_its_own_rule(self):
        # `EstateCheckAbsent` only speaks about a series that is gone and `EstateCheckStale`
        # waits a whole day for a clean run, so a textfile that is scraped but no longer
        # written — the shape a stopped timer takes — read green under both. Two hours is
        # four missed runs of the 30-minute timer.
        block = _block(self.text, "EstateCheckNotRunning")
        self.assertIn("last_run_timestamp", block)
        self.assertRegex(block, r">\s*2\s*\*\s*60\s*\*\s*60")
        self.assertIn("two hours", block)

    def test_the_promtool_test_carries_every_branch(self):
        # `EstateCheckAbsent` fires on a series that is *missing*, so the only way to
        # exercise a branch is to hand promtool an estate with every check in it but one.
        # That makes the test file a second copy of the branch list, and on 2026-11-15 it
        # was six branches behind: the rule grew, the cases did not, and the first run that
        # could reach them (shellcheck had been failing ahead of them) reported six
        # absences the rule should never have had. Both directions are checked, because a
        # case naming a check the rule does not know passes while testing nothing.
        text = TESTS.read_text(encoding="utf-8")
        feeds = r'last_run_timestamp\{check="([^"]+)"\}'
        self.assertEqual(
            set(re.findall(feeds, _case(text, "all checks reporting means no absent alert"))),
            self.checks,
            "the all-reporting case must feed every check, or it is testing an absence",
        )
        self.assertEqual(
            set(re.findall(r"check: ([a-z_]+)", _case(text, "no check reporting fires once per known check"))),
            self.checks,
            "the nothing-reporting case must expect one alert per branch",
        )
        self.assertEqual(
            self.checks - set(re.findall(feeds, _case(text, "a check with no series at all is absent"))),
            {"estate_inventory"},
            "the one-absent case must omit exactly the check it says it omits",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
