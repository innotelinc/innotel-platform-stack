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
