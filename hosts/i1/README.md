# i1 host configuration

`i1` (`192.168.1.51`) is the bare-metal Incus host: 15.3 GiB RAM, four vCPU, the
`incus` ZFS pool. It carries the edge — `proxy` (`.71`: NPM, Authentik, Vault,
Technitium, metrics) — plus `ontrak` (`.20`) and `monarch` (`.56`, the media
stack). Placement and CPU/memory caps live in `docs/container-placement.md`.

Unlike `i4` (see `hosts/i4/README.md`), this directory does **not** yet carry
i1's netplan or network drop-ins — only the kernel settings a service explicitly
asks for, which is currently one file.

## Files

| File | Installed to |
|---|---|
| `sysctl.d/60-redis-overcommit.conf` | `/etc/sysctl.d/60-redis-overcommit.conf` |
| `systemd/swap-ceiling-check.service.d/10-notify.conf` | `/etc/systemd/system/swap-ceiling-check.service.d/10-notify.conf` |
| `systemd/regcache-credential.service.d/10-remote.conf` | `/etc/systemd/system/regcache-credential.service.d/10-remote.conf` |
| `systemd/vault-replica-sync.service.d/10-notify.conf` | `/etc/systemd/system/vault-replica-sync.service.d/10-notify.conf` |

Existing host files that predate this directory stay where they are:
`/etc/sysctl.d/10-incus-inotify.conf` and `/etc/sysctl.d/30-lxc-inotify.conf`.

## Install / re-apply

```sh
install -m 0644 sysctl.d/60-redis-overcommit.conf /etc/sysctl.d/60-redis-overcommit.conf
sysctl -p /etc/sysctl.d/60-redis-overcommit.conf
sysctl -n vm.overcommit_memory      # must print 1

install -D -m 0644 systemd/swap-ceiling-check.service.d/10-notify.conf \
  /etc/systemd/system/swap-ceiling-check.service.d/10-notify.conf
install -D -m 0644 systemd/regcache-credential.service.d/10-remote.conf \
  /etc/systemd/system/regcache-credential.service.d/10-remote.conf
systemctl daemon-reload
systemctl cat swap-ceiling-check.service | grep OnFailure   # estate-notify@%n
```

## Why the notify drop-ins live here

`systemd/swap-ceiling-check.service` deliberately carries no `OnFailure=`: the check exits 1
on a *standing* condition and its timer runs every ten minutes, so wiring it would notify once
per run for as long as the condition lasts. This host wanted the notification anyway. The
`vault-replica-sync.service` is the opposite case: its own header says a failed run *has* to
say so, and the notification it depends on lived only in `/etc/systemd/system` too.

Both drop-ins were invisible to anyone reading the repository until 2026-11-15, so both are
kept here now and compared by `scripts/check-unit-drift.py`, which reads
`hosts/<host>/systemd/` for the host it is checking. A third override added on a host without
a copy here is a `LOCAL` finding, not a mystery.

## Why regcache's credential check runs from here

`regcache-credential.service` belongs to the host that runs the `regcache` container
(`docs/unit-apply-checklist.md`), and on 2026-11-18 that is **`i2`** (`192.168.1.79`), not
this host: i1's own instance of that name is `STOPPED`. The unit and its timer were
installed here when `regcache` lived here and stayed, for two reasons that are still true —
this host holds the `tls` remote to i2, so `incus exec i2:regcache` reaches the running
container, and `estate-notify@` (the unit's `OnFailure=`) has its `/etc/innotel/ntfy.env`
here and not on i2.

So the unit needs one override, `Environment=INCUS=i2:regcache`, to ask the container that
serves `192.168.1.79:5000` rather than the dead local copy. Without it the check exits 2 with
`CANNOT RUN: no container registry in regcache` — a finding about the subject, not the token
— and its `Result=` reads `success` while it proves nothing.

It was written on the host on 2026-11-18 and landed here the same day, so
`scripts/check-unit-drift.py` reports it against this directory instead of as a `LOCAL`
override. If the unit ever moves to i2, this drop-in goes with it — and that move has to take
`estate-notify` with it.

## Why overcommit lives here and not in the container

`monarch` is an Incus container, and `vm.overcommit_memory` is a **global** kernel
parameter — it is not namespaced, so a container cannot change it. Running
`sysctl -w vm.overcommit_memory=1` inside `monarch` fails with *"permission
denied on key"*, and a `/etc/sysctl.d` file written there is inert. Redis runs
inside the `monarch` container (Homarr ships it and starts it on `:6379`), so the
setting has to be made on the host that runs that container.

The value is shared by every container on i1; 1 means the kernel never refuses an
allocation for exceeding the commit limit, which is what Redis asks for so its
background saves cannot fail under memory pressure.

## Gateway health check and the drills

The gateway check and the drills are i1/i2 tools rather than `estate-checks` entries:
the check's timer runs every two minutes and a drill restarts the edge, so neither
belongs behind a 60-file queue that runs every half hour. They are installed by hand
from this repository — there is no installer for them, which is why they were only
versioned on 2026-11-29 — and `check-unit-drift.py` compares the units here with the
revision like every other unit the estate keeps.

| File | Installed to |
|---|---|
| `../../scripts/gateway-healthcheck.sh` | `/usr/local/bin/gateway-healthcheck.sh` on i1 and i2 |
| `../../scripts/gateway-healthcheck-selftest.sh` | `/usr/local/lib/gateway-healthcheck-selftest.sh` on i1 and i2 |
| `../../scripts/weekly-drill.sh` | `/usr/local/sbin/weekly-drill.sh` on i1 and i2 |
| `../../scripts/restore-drill.sh` | `/usr/local/sbin/restore-drill.sh` on i1 and i2 |
| `../../systemd/gateway-healthcheck.{service,timer}` | `/etc/systemd/system/` on i1 and i2 |
| `../../systemd/gateway-healthcheck.service.d/10-vantage.conf` | `/etc/systemd/system/gateway-healthcheck.service.d/10-vantage.conf` on i1 and i2 |
| `systemd/gateway-healthcheck.service.d/20-peers.conf` | `/etc/systemd/system/gateway-healthcheck.service.d/20-peers.conf` — this host's peer list |

Re-apply each row with `install -m 0755 <repo path> <destination>`, then
`systemctl daemon-reload`. `20-peers.conf` differs by host on purpose: each watcher
suppresses a page a peer already sent and names the peers' verdicts in the one that
does go out, so the file has to say where *this* watcher is.

`fleet-drill` — the weekly self-test, restore drill and live-check run — is on **i2**,
not here: its `DRILL_INSTANCE` reaches `i4:proxy` through the i4 Incus remote, which
this host does not have. The disabled stale units were removed from i1 on 2026-11-29.

## The other hand-installed tools (2026-11-30)

The gateway check was not the only thing running from `/usr/local/sbin` and `/root` with
nothing in the repository holding a copy. The scripts below are in `scripts/` now, byte for
byte, with the units that run them in `systemd/`.

| File | Installed to | What runs it |
|---|---|---|
| `../../scripts/host-health` | `/usr/local/sbin/host-health` on i1, i2, i3 and i5 | `host-health.timer`, every minute: storage and container metrics for node-exporter |
| `../../scripts/estate-timer-audit` | `/usr/local/sbin/estate-timer-audit` on i1 and i4 | `estate-timer-audit.timer`, daily: timers that are failing, silent or idle |
| `../../scripts/media-sync.sh` | `/usr/local/sbin/media-sync.sh` | retired 2026-11-30 with `media-sync.timer` — the library moved to i5, see `hosts/i5/README.md` |
| `../../scripts/coolify-watch.sh` | `/root/coolify-watch.sh` | `coolify-watch.timer`: `https://deploy.innotel.us/api/v1/health` every three minutes |
| `../../scripts/hub-watchdog.sh` | `/root/hub-watchdog.sh` | `hub-watchdog.timer`: the claude-mem hub on `127.0.0.1:37700` |
| `../../scripts/monarch-start-catcher.py` | `/usr/local/sbin/monarch-start-catcher.py` | `monarch-start-catcher.service`: records the client behind an `incus start` |

Re-apply a row with `install -m 0755 <repo path> <destination>` and then `systemctl
daemon-reload`.

Each service in that table carries `systemd/<unit>.service.d/onfailure-estate-notify.conf`
(`OnFailure=estate-notify@%n`) on the host. Thirteen such drop-ins were also only on the hosts
until this pass — i1's four among them — and `check-unit-drift.py` compares them now, which is
how they were found. `signara-schema-health` carries a second one, `zz-retry.conf`, because at
boot the signara postgres container is not ready yet. `check-unit-drift.py` compares the units; it does not compare the scripts, so
a change made to one of these on a host has to be copied back here.

## The media library left, and the mirror with it (2026-11-30)

`/tank/media-downloads` here was the source `media-sync.timer` mirrored to i2 every thirty
minutes. `monarch` moved to i5 and reads i5's own library, so this copy stopped being anything
but a stale duplicate: its newest file was 2026-11-16, all 266 of its files were present on i5
with identical sizes, and no container on this host mounted it. The dataset and the timer were
retired together — the timer because the thing it copied had already moved, the dataset because
freeing 135 G is the point of not keeping three copies of one library.
