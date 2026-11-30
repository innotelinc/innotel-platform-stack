# i2 host configuration

`i2` (`192.168.1.52`) is the Incus host that carries `capstone` (`.30`, the PBX and
n8n stack) and `atheniq` (moved to `ord-atheniq` on 2026-10-27, so the container here
is stopped).

`proxy` (`.71`: NPM, Vault, Technitium, metrics) runs on **`i4`**, not here. This
directory still carries its compose stack, its units and its backup job because that is
where they were written; the install targets below say `i4` for anything that belongs to
`proxy`, so the paths in this table are provenance, not placement.
`blueprint` (`.76`) and `clearpath` (`.83`) moved to `i1` on 2026-10-30; their
addresses are pinned in their own netplan, so nothing on the wire changed.
Placement and CPU/memory caps live in `docs/container-placement.md`.

This directory carries the one kernel setting a service on this host explicitly
asks for, and it is here for the same reason as `hosts/i1`'s: it is a **host**
parameter that no container can set.

## Files

| File | Installed to |
|---|---|
| `modules-load.d/br_netfilter.conf` | `/etc/modules-load.d/br_netfilter.conf` |
| `sysctl.d/99-bridge-nf-off.conf` | `/etc/sysctl.d/99-bridge-nf-off.conf` |
| `fix-br-netfilter.sh` | run in place (`/root/i2-br-netfilter-fix.sh` on the host) |
| `innotel-site/docker-compose.yml` | `/usr/src/innotel-deploy/docker-compose.yml` on `i4`, mounted into `proxy` |
| `innotel-site/reconcile.sh` | `/usr/src/innotel-deploy/reconcile.sh` on `i4`, mounted into `proxy` |
| `innotel-site/innotel-site.service` | `/etc/systemd/system/innotel-site.service` inside `proxy` |
| `innotel-site/innotel-site-reconcile.{service,timer}` | `/etc/systemd/system/` inside `proxy` |
| `../../scripts/backup-proxy.sh` | `/usr/local/sbin/backup-proxy.sh` on `i4` (executed by `proxy-backup.service`) |
| `../../scripts/restore-proxy.sh` | `/usr/local/sbin/restore-proxy.sh` on `i4` (run by hand when restoring) |
| `proxy-backup/proxy-backup.service` | `/etc/systemd/system/proxy-backup.service` on `i4` (host) |
| `proxy-backup/proxy-backup.timer` | `/etc/systemd/system/proxy-backup.timer` on `i4` (host) |
| `monarch/flaresolverr/` | inside `monarch`: the `/patch/sitecustomize.py` mount, plus the Chromium reaper and its units on the host — see [its README](monarch/flaresolverr/README.md) |
| `apparmor/transmission` | `/etc/apparmor.d/transmission` on i2 (host), reloaded with `apparmor_parser -r` |

## Install / re-apply

```sh
install -m 0644 modules-load.d/br_netfilter.conf /etc/modules-load.d/br_netfilter.conf
install -m 0644 sysctl.d/99-bridge-nf-off.conf   /etc/sysctl.d/99-bridge-nf-off.conf
# the two proxy lines below are run on i4, where `proxy` runs
install -m 0755 ../../scripts/backup-proxy.sh     /usr/local/sbin/backup-proxy.sh
install -m 0755 ../../scripts/restore-proxy.sh    /usr/local/sbin/restore-proxy.sh
install -m 0644 apparmor/transmission             /etc/apparmor.d/transmission
apparmor_parser -r                                /etc/apparmor.d/transmission
modprobe br_netfilter                              # no-op when already loaded
sysctl -p /etc/sysctl.d/99-bridge-nf-off.conf
lsmod | grep '^br_netfilter'                       # must list the module
sysctl -n net.bridge.bridge-nf-call-iptables       # must print 0
```

`fix-br-netfilter.sh` does the same and then verifies the bridges, the containers
and the runner — it is the version to run when the host has to be repaired rather
than rebuilt, and it never unloads the module. It lives on i2 as
`/root/i2-br-netfilter-fix.sh`; copy this file over from the repo, do not edit the
host copy.

## The innotel.us site container

`innotel.us` (and `www.`) is served by the `innotel-site` container on the edge.
NPM host 88 forwards to **`innotel-site:80`** — a name, not an address, resolved
through Docker's DNS on `proxy_default`, so the upstream survives the container
being restarted, re-added, or re-addressed.

That only holds if the container is *defined*, not started by hand. It is:

| Piece | Where |
|---|---|
| content | `/usr/src/innotel-site` on `i4`, read-only through the Incus `site` device |
| definition | `/usr/src/innotel-deploy/docker-compose.yml` (this directory) |
| lifecycle | `innotel-site.service`, `WantedBy=multi-user.target`, enabled |
| drift repair | `innotel-site-reconcile.timer`, every 2 min from boot |

`reconcile.sh` is what makes this need no memory on anyone's part. Every two
minutes it compares the running state to the definition and repairs it: a
container that is missing (pruned, removed, never created) is created; one that is
stopped is started; one that has no compose label — i.e. a bare `docker run` — is
replaced, because its network is whatever that command chose; and one that is
running but *not* on `proxy_default` is force-recreated, since `up -d` alone will
not move it. It exits non-zero if the container cannot be brought back, so
`systemctl list-timers` and the journal show the failure rather than hiding it.

```sh
systemctl list-timers innotel-site-reconcile.timer
journalctl -t innotel-site-reconcile -n 20     # what it repaired, if anything
systemctl start innotel-site-reconcile.service  # run it now
```

A bare `docker run --name innotel-site …` is therefore recoverable rather than
fatal, and `systemctl restart innotel-site.service` is a convenience, not a
requirement.

One ownership detail: host directories mounted into `proxy` must be writable by
the container's root, i.e. owned by the idmap base (`1000000:1000000`). A directory
created as host `root` is not, and a `tee` into it from inside the container fails
with `Permission denied`.

## Rebuilding `proxy`

`proxy` cannot be rebuilt from `incus export` alone: `/data`, `/usr/src/innotel-site`
and `/usr/src/innotel-deploy` are host paths, not rootfs, and a container restored
without them comes up with NPM serving no vhosts. `scripts/backup-proxy.sh` writes
a restore point that holds all of it — rootfs from a snapshot clone, `/data`, the
two deploy directories, the units from inside the container, and a manifest it
checks itself against — and `scripts/restore-proxy.sh` rebuilds from it and then
verifies the result (address, NPM host-conf count, `docker ps`, the innotel-site
units, and `https://innotel.us/` answering 200).

```sh
bash /usr/local/sbin/backup-proxy.sh --offsite root@192.168.1.51:/var/backups/estate/proxy
bash /usr/local/sbin/restore-proxy.sh /var/lib/incus/backups/proxy/<stamp> --replace
```

Restore points land in `/var/lib/incus/backups/proxy` on `i4` and in
`/var/backups/estate/proxy` on i1; the newest three are kept on each. The offsite leg
needs a root key for i1 on `i4`; the key that exists on i2, marked `backup@i2`, is on
the wrong host. Full detail: [`docs/proxy-restore.md`](../../docs/proxy-restore.md).

**State on 2026-11-30: there is no restore point yet.** The units were installed on
`i4` and the first run was stopped by hand: on a `dir` pool a snapshot is a full copy,
and Incus freezes the instance while it copies, so the edge sat frozen for twelve
minutes before the job was killed (the container was thawed and `incusd` restarted to
clear the wedged task; nothing was lost, and `proxy-backup.timer` is disabled).
The fix is the rebuild these notes lead to — on ZFS the snapshot is copy-on-write and
the copy is cheap. See [`docs/rebuild-i2-i4-zfs.md`](../../docs/rebuild-i2-i4-zfs.md).

### It runs on a timer

`proxy-backup.timer` writes one every Sunday at 03:30 (+ up to 45 min of jitter),
`Persistent=true`, so a weekend when i2 was down produces a point at the next boot
rather than a silent gap. It calls `/usr/local/sbin/backup-proxy.sh --keep 3 --offsite
root@192.168.1.51:/var/backups/estate/proxy`, and carries
`OnFailure=estate-notify@%n` so a missed point is announced rather than journaled.

```sh
systemctl list-timers proxy-backup.timer
journalctl -u proxy-backup.service -n 40
systemctl start proxy-backup.service      # run it now
```


The dataset is what bounds it. `/var/lib/incus/backups` is its own ZFS dataset
(`fast/incus-backups`), separate from the pool root where `proxy` itself lives —
an exhausted backup dataset cannot starve a container. It had no quota until
2026-11-02 (`zfs get refquota` was `none`; the 40 G `df` showed was used +
pool-free), so it now carries `refquota=40G`. At 11 G per point, three points are
33 G: `--keep 3` fills the quota without exceeding it.

The script secures that room **before** writing, not after. `--keep` is a
retention policy, and on its own it prunes only once a run has succeeded — the
moment at which there may be nothing left to write into. So it computes what it
needs (newest point + 10 % + 2 G, or `--min-free-gib`), gives up the oldest point
until the space exists, and refuses with a clear error and **nothing written** if
it still does not fit. A run that fails partway deletes its own partial
directory, so a broken export does not quietly consume a third of the quota.

## Why the module is loaded, and why the traversal is off

n8n's sandbox runner (`n8n-sandbox-runner-1` inside `capstone`) refuses to start
unless `/proc/sys/net/bridge/bridge-nf-call-iptables` **exists**, i.e. unless
`br_netfilter` is loaded:

```
{"level":"ERROR","msg":"create runtime","runtime":"docker",
 "error":"bridge netfilter: /proc/sys/net/bridge/bridge-nf-call-iptables does not
          exist: load the br_netfilter kernel module on the host"}
```

On 2026-10-30 it had restarted **1094 times** on that error: `n8n-sandbox-api` was
healthy, the dashboard was up, and every sandbox execution failed, so the symptom
looked like n8n rather than the kernel. The runner's `DOCKER_IGNORE_BR_NETFILTER_ERROR`
(groups/2-voice.yml) covers only the nested dockerd inside a sandbox — it cannot
satisfy the check above, which runs before any sandbox exists.

The module is not free on this host. `br0` carries the containers' **own** LAN
addresses (`capstone` = `192.168.1.30`), and `ontrak0` carries ontrak's, so the
paths that matter here are bridged, not routed. Loading `br_netfilter` with
`bridge-nf-call-iptables=1` sends every bridged frame through the `FORWARD` chain
as well; that is the shape that cut the L2 stretch on 2026-10-27, and the rollback
(`modprobe -r`) then deleted every bridge on the host and took the containers'
network with it.

The runner only needs the file to **exist**, and `0` leaves it present. So the
posture is both: module loaded, host-side bridge traversal off. `systemd-sysctl`
runs after `systemd-modules-load`, so the value is applied to the loaded module at
boot without ordering tricks.

## transmission: a distro profile that mediates a container binary

`monarch`'s `transmission` service could not start its daemon at all. The binary
died during relocation — `Error relocating /usr/lib/libstdc++.so.6: RELRO
protection failed` on Alpine, `cannot apply additional memory protection after
relocation: Permission denied` on glibc.

Every Docker-side explanation was tried and ruled out: the same image, a pristine
container from it, the daemons packaged by Alpine and by Debian, and even
`--security-opt apparmor=unconfined` and `--privileged` all failed identically,
because Docker's profile was never the one denying. The kernel audit log named
the real one:

    apparmor="DENIED" operation="file_mprotect" profile="transmission-daemon"
    name="/var/lib/incus/.../rootfs/usr/lib/libcurl.so.4.8.0" requested_mask="r"

`/etc/apparmor.d/transmission` is a **host** profile that attaches by path to
`/usr/bin/transmission-daemon`, so it mediates the binary executed *inside* the
container. Incus's per-container rendering of it was already `(complain)`; the
host copy was `(enforce)`. The file here is that copy with `complain` added to the
`transmission-daemon` and `transmission-cli` profiles; reloading it let the daemon
start immediately, the service went healthy, and its RPC listed the real torrents.

A service-level `security_opt` in a compose file cannot see a profile that
attaches by path, so this has to be relaxed on the host. It is `complain` rather
than `disable`: the profile is still loaded and denials are still logged, so the
host keeps the confinement and gains only the ability to audit it.

One caveat that will bite later: `/etc/apparmor.d/transmission` belongs to the
`transmission-daemon` package, so an upgrade reinstalls the enforcing copy and
takes the service down again with the same relocation error. Re-running the two
install lines above is the repair; if apt asks about the conffile, keep the
installed (complain) version.

```sh
apparmor_parser -r /etc/apparmor.d/transmission
aa-status | grep -c 'transmission-daemon (enforce)'   # must print 0
docker exec transmission transmission-remote -l       # must list torrents
```

## Rollback

Set the three sysctls back to `1` — never unload the module. Removing this
directory's files only changes what happens at the next boot; the running host
keeps the module until it reboots.

## ARP/SR notes

The experiments below are only probes off this host and only my side of whatever
switching fabric exists between me and `br-lan` endpoints. They are not a proof
that the fabric does not carry the relevant frames; they are a record of what this
host saw under specific transmit/receive setups.

Current posture:

- Endpoint scale: the `baseline_some` probe sent `who-has` for four LAN addresses
  (`192.168.1.65`, `.116`, `.117`, `.118`) in one window. That run produced only
  background traffic: no prompt match for `.116`, and the only same-source lines
  closer to `.116` were either `192.168.1.65` self-references or generic other-side
  reflection, not a direct `.115`→`.116` or `.116`↔`.117` pair.
- Blind runs: `blind_pair` / `blind_pair2`-style variants toward
  `192.168.1.116`↔`192.168.1.117` on `br-lan`, with both broadcast-target and
  own-sender-mac variants. None of them fed back any same-interface prompt match
  or cross-interface match during the window, so those runs did not surface the
  ARP traffic we were looking for in that form.

## Timers that moved here

Two jobs follow their subject and run on **i2**. Both were left behind by an earlier
move — `fleet-drill` on `i1` and `totp-guard` on `i3` — and kept firing there into a
host that no longer held what they act on. They are installed from this repository by
hand and compared by `check-unit-drift.py`; `check-timer-subject.py` is the check that
now sees that shape.

| Job | Why i2 | Pieces |
|---|---|---|
| `fleet-drill.timer` (weekly) | the drill targets `i4:proxy`, and only this host carries the `i4` Incus remote | `../../systemd/fleet-drill.{service,timer}`, `systemd/fleet-drill.service.d/10-remote-instance.conf`, `../../scripts/weekly-drill.sh`, `../../scripts/restore-drill.sh`, `../../scripts/gateway-healthcheck-selftest.sh` |
| `totp-guard.timer` (daily) | its subject is the `auth` instance, which runs here | `../../systemd/totp-guard.{service,timer}`, `systemd/totp-guard.service.d/10-probe-host.conf`, `../../scripts/totp-guard.sh` |

`media-db-backup.timer` is the opposite direction: it ran here while `monarch` did
and followed it to **i5** on 2026-11-29 (installed by
`../../scripts/install-media-db-backup.sh`, units `../../systemd/media-db-backup.*`).


## The other hand-installed tools (2026-11-30)

`fleet-drill` and `totp-guard` were not the only things on this host installed by hand. The
scripts below are in the repository now — byte for byte, with the units that run them —
because the host was otherwise the only copy.

| File | Installed to | What runs it |
|---|---|---|
| `../../scripts/i3-alive-check.sh` | `/root/i3-alive-check.sh` | `i3-alive.timer`: ICMP plus `192.168.1.53:8443`, the dead-man switch for i3 |
| `../../scripts/artex-db-backup.sh` | `/usr/local/sbin/artex-db-backup.sh` | `artex-db-backup.timer`, nightly |
| `../../scripts/ontrak-bolt-watch.sh` | `/usr/local/sbin/ontrak-bolt-watch.sh` | `ontrak-bolt-watch.timer`, every minute |
| `../../scripts/coolify-proxy-guard.sh` | `/usr/local/sbin/coolify-proxy-guard.sh` | `coolify-proxy-guard.service`: keeps Coolify's Traefik down |
| `../../scripts/coolify-authfix-provision.sh` | `/usr/local/sbin/coolify-authfix-provision.sh` | nothing on this host — see below |
| `scripts/capstone-sip-acl.sh` | `/usr/local/sbin/capstone-sip-acl.sh` | `capstone-sip-acl.service` |
| `scripts/capstone-wan-acl.sh` | `/usr/local/sbin/capstone-wan-acl.sh` | `capstone-wan-acl.service` |
| `../../scripts/host-health` | `/usr/local/sbin/host-health` | `host-health.timer`, every minute |

The two Capstone scripts are **this host's**, not shared: the SIP allow-list here also covers
`5062`, the telno/christ gateway port that `capstone-telno-relay.service` forwards to the
PBX, and the WAN allow-list leaves `8083` reachable from the edge and the LAN only. i3 runs
the same two units with a shorter list, so its copies live in `hosts/i3/scripts/`.

`coolify-authfix-provision.timer` was enabled here until 2026-11-30, firing every ten minutes
at an instance this host does not have (`incus info coolify` answers "not found"), so every
run returned in silence. `coolify` is on i5. The units stay in `../../systemd/` as the record
of what the tool needs; the timer was retired on **i2 and i3** (`systemctl disable --now`, then
the unit and its drop-in removed), because a no-op that runs 144 times a day is a check that
can only ever say nothing. `check-timer-subject.py` declares `instance coolify` for it, so a
copy that is re-enabled where the instance is absent fails instead of returning quietly.
