# estate-autoheal — from a Signara alert to a bounded remedy

`alertmanager@innotel.us` pages when a check fails, but the mail carries a *count*,
not the thing that broke: `EstateCheckFailing` says "2 finding(s) in the
`edge_vhost_targets` check". Naming the break is one command away — the check
itself — and applying the remedy is another. `estate-autoheal.py` does both, in
one place, with a list of remedies it is allowed to apply and nothing else.

    heal: EstateCheckFailing edge_vhost_targets -> check-edge-vhost-targets.py
    heal: EstateCheckStale edge_vhost_targets -> start estate-checks.service

## What it does, in order

1. Reads `/api/v2/alerts` from the Alertmanager and drops anything silenced,
   inhibited or suppressed. A silence is a decision somebody made; it is not a
   remedy and this script does not remove one.
2. For a `check` label it finds that check's `ExecStart=` line in
   `/etc/systemd/system/estate-checks.service` and runs it with **the arguments
   the timer passes**, so `--pbx 192.168.1.53` and `--prom $TEXTFILE_DIR/…` stay
   correct. The unit is the inventory; this script keeps no second list.
3. Reads the check's own **verdict from the textfile it writes**, not its exit
   code: `run-estate-checks.py` says it plainly — "it does not decide that a
   failed check failed the unit: the finding is the textfile" — and every check
   exits 0 while publishing its failures. Reading the exit code would report a
   broken check as a repaired one, which is the one thing a healer must never do.
   So it parses `innotel_estate_check_failures{check=…}` for the count and
   `innotel_estate_check_note{…}` for the names, and the log carries both —
   that is the text the alert only counted.
4. Applies the first matching rule in `estate-autoheal-rules.json`, subject to the
   allowlist, the per-run budget and the per-alert cooldown.
5. With `--notify`, publishes the verdict to the estate's ntfy, through the same
   `/etc/innotel/ntfy.env` `estate-notify.sh` reads.

## The boundary

The default is a **dry run**. `--apply` is what acts, and even then only these
kinds can be expressed, from a file committed to the repository:

| kind | what it may do | bound by |
|---|---|---|
| `run-check` | run one check from the unit (with allowlisted `extra_args`) | the check must be in the unit; flags in `limits.allowed_check_flags` |
| `repair` | run one concrete repair helper for a check, then rerun the check | `limits.allowed_repairs` |
| `systemctl` | `start`, `restart`, `is-active` (optional `verify_active`) | `limits.allowed_units` |
| `docker-restart` | restart one container (optional `verify_running`) | `limits.allowed_containers` |
| `probe` | GET a URL and compare the status | `limits.allowed_probe_prefixes` |
| `none` | report that a person is needed | — |

A rule that names anything else is refused before it reaches a shell, and so is a
model's proposal. That is deliberate: the interesting failure here is not "the
healer did nothing", it is "the healer restarted the wrong thing at 03:00".

Two things it will never do by itself: **silence** an alert (a silence expires, the
break does not, and the next run pages again) and **decide that a finding is
acceptable**. A finding it cannot remedy is logged with the reason and left open.

## The model, when it is asked

`--ai` sends the finding and the allowlist to OmniRoute and takes back one JSON
object. `--ai-apply` is a second, separate switch: without it the proposal is a
log line, with it the proposal runs through the same `execute()` a rule uses and
is still refused if it names a unit, container or URL outside `limits`.
Unattended runs therefore have three distinct settings:

| flags | the model can |
|---|---|
| (none) | not be asked |
| `--ai` | suggest, in the log |
| `--ai --ai-apply` | act, within the allowlist |

## Install, and the rollout

The unit is installed **dry run first**, which is how the rules file gets checked
against the estate instead of against the author's memory — and that is what was
done here: the dry run proposed only in-allowlist actions over 26 alerts, and
`--apply` was enabled afterwards on the owner's decision (2026-12-06), with the
rules file as the only thing that bounds it.

    install -m 0644 platform-stack/systemd/estate-autoheal.service /etc/systemd/system/
    install -m 0644 platform-stack/systemd/estate-autoheal.timer   /etc/systemd/system/
    install -m 0644 platform-stack/systemd/estate-watchdog.service /etc/systemd/system/
    install -m 0644 platform-stack/systemd/estate-watchdog.timer   /etc/systemd/system/
    install -m 0755 platform-stack/scripts/estate-autoheal.py      /opt/innotel/
    install -m 0755 platform-stack/scripts/estate-repair.py        /opt/innotel/
    install -m 0755 platform-stack/scripts/estate-watchdog.py      /opt/innotel/
    install -m 0644 platform-stack/scripts/estate-autoheal-rules.json /etc/innotel/
    systemctl daemon-reload
    systemctl enable --now estate-autoheal.timer estate-watchdog.timer

`scripts/install-estate-checks.sh` also lands these files at the paths the units
name (and all four units), so a rebuild reinstalls the healer with the checks it
reads; `--verify` holds them to the revision like every other installed file.

## Targeted repair and self-healing

The remediator calls the healer for one named check instead of starting the whole
check suite:

    estate-autoheal.py --apply --heal-check edge_vhost_pins --alertname EstateCheckFailing
    estate-autoheal.py --verify-check edge_vhost_pins

`--heal-check` ignores the cooldown and per-run budget, applies the first allowed
rule for that check, and exits 0 only when the check's own textfile publishes
0 findings. `--verify-check` reads the same textfile and is the remediator's
verification step, so an alert is silenced only after the finding really cleared.

The concrete side effects live in `scripts/estate-repair.py`:

- `installed_checks` syncs the checkout to `origin/main` and runs the installer
- `unit_drift` rewrites mismatched units on each host from `origin/main` and reloads systemd
- `group_compose_freshness` regenerates `groups/` from the member repos, commits and pushes
- `edge_vhost_targets` runs the check's own `--apply` to rewrite generated vhost files
- `edge_vhost_pins` runs the check with `--apply --apply-redirects`

`estate-watchdog.timer` runs `scripts/estate-watchdog.py` every five minutes. It
restores a missing, invalid, or hand-broken healer/remediator file from a known-good
backup or from `origin/main`, enables and starts stopped or failed timers, kills
oneshot services that have hung past their cap, starts the healer if its log has
gone quiet, and restarts the i1 remediator if its `/healthz` fails. A cron entry
`*/5 * * * * root systemctl start estate-watchdog.service` is the last-resort
fallback if the timer itself is disabled.

Then read what it would have done before letting it act:

    journalctl -u estate-autoheal.service -n 40 --no-pager
    tail -f /var/log/estate-autoheal.log

Add `--apply` to `ExecStart=` only after a run's log names commands that are
right for the estate. `--notify` is already on, so every run says what it found
either way.

## The first thing it found (2026-12-06)

The alert set that prompted this was not 26 independent breaks. Two roots covered
most of it:

- **`gateway.innotel.us` answered 502 for every caller**, which made
  `EstateCheckFailing edge_vhost_targets` and `edge_vhost_pins` true twice over,
  and made `sso_ping` fail because `sage`'s model is
  `agy/gemini-3-flash via https://gateway.innotel.us/v1`. The cause was not the
  edge: `gateway-sso` had been recreated by hand without the stack's
  `network_mode: host` and without its `command:`, so oauth2-proxy came up on its
  default `:4180` with no provider and nothing listened on `.71:20128`. Restoring
  it from `extensions/llm/docker-compose.host.yml --env-file .env.host` brought
  the name back (`/` 302 to Authentik, `/ping` 200, `/v1/models` 401 with the
  route exempt) and `sage` with it.
- **The rest were the watcher, not the estate**: `EstateCheckStale` for
  `sso_redirects`, `installed_checks`, `console_ami` and `sso_ping` are a check
  that has not had a clean run in days. That is the `estate-checks.timer` and the
  checks' own findings, which is exactly the `watchdog-restart` and
  `read-the-finding` rules; a stale alert is answered by running the suite, not by
  touching the estate it was watching.

With the door restored and the suite run once, the active set went **26 → 13**,
and the 13 that remain are real findings the healer now names rather than
repairs: `edge_vhost_targets` (1 — one target answering nothing while six
neighbours redirect), `edge_vhost_pins` (2), `unit_drift` (2),
`group_compose_freshness` (1 — a group compose behind the member repos, which
`scripts/gen-group-compose.py` regenerates and a commit finishes),
`installed_checks` (1), `estate_inventory` (1 — a name with no recorded
verdict), `mail_identities` (1), `pbx_moh` (2), `pbx_sso` (4),
`container_address`, `console_ami` and `sso_redirects`. The one it refuses to act
on is `EdgeLoginProxyProbeFailing`: that name answers **301 to its SSO door**, so
"answered 0" is the probe not following a redirect — a probe decision, and not an
estate break to restart.
