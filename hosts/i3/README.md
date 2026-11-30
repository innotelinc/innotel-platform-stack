# i3 host configuration

`i3` (`192.168.1.53`) is a bare-metal Incus host (4 vCPU, 15 GiB, ZFS `incus` + `tank`)
carrying eight containers — `apps`, `blueprint`, `distro`, `genesis`, `haproxy`, `magnate`,
`rizzaura`, `sage`. Placement and CPU/memory caps live in
`docs/container-placement.md`.

This directory carries i3's own drop-ins (`systemd/`), its Capstone scripts (`scripts/`), and
the record of the host tools its timers run.

## Host tooling

Until 2026-11-30 these scripts lived only at their install paths. They are in the repository
now, byte for byte, with the units that run them in `../../systemd/`; `check-unit-drift.py`
compares the units, not the scripts, so a change made on the host has to be copied back here.

| File | Installed to | What runs it |
|---|---|---|
| `../../scripts/container-cleanup.sh` | `/usr/local/sbin/container-cleanup.sh` | `container-cleanup.timer`, weekly: Docker debris, journals, apt cache |
| `../../scripts/journald-leak-guard` | `/usr/local/sbin/journald-leak-guard` | `journald-leak-guard.timer`, every five minutes |
| `../../scripts/telno-autodeploy.sh` | `/usr/local/sbin/telno-autodeploy.sh` | `telno-autodeploy.timer`, every five minutes |
| `../../scripts/telno-health.sh` | `/usr/local/sbin/telno-health.sh` | `telno-health.timer`, every two minutes |
| `../../scripts/telno-watch.sh` | `/usr/local/bin/telno-watch.sh` | `telno-watch.timer`: the cantus relay on `127.0.0.1:7443`, the Telno healthz endpoint, trunk registration |
| `../../scripts/fleet-restart-watch.sh` | `/root/fleet-restart-watch.sh` | `fleet-restart-watch.timer`, every ten minutes |
| `../../scripts/i3-mem-watch.sh` | `/root/i3-mem-watch.sh` | `i3-mem-watch.timer`, every five minutes |
| `../../scripts/i3-stagger-policy.sh` | `/root/i3-stagger-policy.sh` | `stagger-policy.timer`: keeps container `restart=` at `no` |
| `../../scripts/i3-stagger-start.sh` | `/root/i3-stagger-start.sh` | `stagger-start.service`: serial start after docker |
| `../../scripts/i3-boot-report.sh` | `/root/i3-boot-report.sh` | `i3-boot-report.service`: boot and previous shutdown state |
| `../../scripts/coolify-server-health.sh` | `/root/coolify-server-health.sh` | `coolify-server-health.timer` — installed here but **disabled**, because the `coolify` instance is on i5 |
| `../../scripts/signara-schema-health.sh` | `/root/signara-schema-health.sh` | `signara-schema-health.timer` — installed here but **disabled**, because `signara` is on i5 |
| `../../scripts/host-health` | `/usr/local/sbin/host-health` | `host-health.timer`, every minute |
| `scripts/capstone-sip-acl.sh` | `/usr/local/sbin/capstone-sip-acl.sh` | `capstone-sip-acl.service` |
| `scripts/capstone-wan-acl.sh` | `/usr/local/sbin/capstone-wan-acl.sh` | `capstone-wan-acl.service` |

The Capstone scripts differ from i2's on purpose — i3 relays no `5062` and accepts a narrower
WAN set — which is why each host carries its own; i2's are in `hosts/i2/scripts/`.

## Retired 2026-11-30: `coolify-authfix-provision`

This timer was enabled here and fired every ten minutes. Its subject is the `coolify`
instance, which is on i5, so `incus info coolify` answered "not found" on every run and the
script returned 0 without doing anything — a failure that could not be seen because it was
not a failure. The timer, its service and its `onfailure-estate-notify.conf` drop-in were
removed from this host (`systemctl disable --now`, then `rm`), and the script was left in
place: it is the repair to run where `coolify` actually lives. The same retirement was made on
i2. The units are kept in `../../systemd/` as the record of what the tool needs, and
`check-timer-subject.py` now declares `instance coolify` for it.
