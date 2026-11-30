# Rebuilding `i2` and `i4` onto ZFS

Written 2026-11-30, after the pool survey that followed the media consolidation. It exists
because the survey ended in "this cannot be done from a shell", and that conclusion is only
useful if it comes with what *can* be done, in what order, and what is lost by not doing it.

## Why this is a runbook and not a task

The estate's goal is the same two pools everywhere — `incus` and `tank`, both ZFS — so a
container can be moved to any host without a conversion step. `i1` and `i3` already carry
that pair. `i2` and `i4` carry a single `tank` that is a **`dir`** pool, which is why
snapshotting `proxy` froze the edge for twelve minutes on 2026-11-30 (see
[`hosts/i2/README.md`](../hosts/i2/README.md)): on `dir` a snapshot is a full copy and Incus
freezes the instance while it copies.

Getting ZFS onto `i2` and `i4` is not a storage-pool edit. Both are single-disk hosts with
the volume group entirely allocated (`vg_free` is `0` on both), so a pool cannot be created
beside the root filesystem — the disk has to be repartitioned, and repartitioning means
reinstalling. There is no `/dev/ipmi*` and no `ipmitool` on any of the five hosts, so it
needs a person with a keyboard, a USB stick, and a window.

## Where it stands

Measured on 2026-11-30 with `lsblk`, `vgs`, `incus storage list`, `incus list`:

| host | disk | volume group | VG free | pools | instances (GiB in use) |
|---|---|---|---|---|---|
| `i1` | — | — | — | `incus` (zfs), `tank` (zfs) | — |
| `i2` | 465.8 G `WDC WD5000AAKX` | `ubuntu-vg` 462.71 G | **0** | `tank` (**dir**) | `auth` 3.03, `genie-preview` 0.54, `nas` 0.31, `regcache` 0.41, `subscribe` 0.41 |
| `i3` | — | — | — | `incus` (zfs), `tank` (zfs) | — |
| `i4` | 465.8 G `ST500DM002` | `ubuntu-vg` 462.71 G | **0** | `tank` (**dir**) | `copilotkit` 1.94, `proxy` 5.69, `terminal` 1.75, `vpn` 0.45 |
| `i5` | 1.8 T `HITACHI HUA72302` | `ubuntu-vg` 1.82 T | **0** | `incus` (zfs) | six instances, 1.38 T free |

Free space is not the constraint — the estate holds about 0.75 T of about 2.9 T raw, and the
fullest host is 22 % used. **The constraint is that every host is one disk with nothing
unallocated on it.**

## What is on the host itself, and is therefore also a restore target

A reinstall takes the host's Docker and its volumes with it. Neither host's Docker is empty:

- **`i2`**: the Asterisk console (`jbtpvwsy7yiq4cawc4aoqf7n-*`, with the `/data` volume that
  holds `console.db`), `scif-api` + `scif-database` (Postgres), `institution-*`,
  `coolify-sentinel`, and `ami-bridge` (a socat sidecar sharing FreePBX's netns).
- **`i4`**: `coolify-sentinel`, `chatterbox-tts`.

`proxy`'s host paths are the other half: `/data` (NPM's vhosts and certificates),
`/usr/src/innotel-deploy`, `/usr/src/innotel-site`. They are **not** in the container's
rootfs, which is exactly what `scripts/backup-proxy.sh` exists to capture — and why a
restore point is a prerequisite for touching `i4` instead of a nice-to-have.

## Prerequisites

1. **Physical or out-of-band console** on the host being rebuilt, plus bootable Ubuntu
   media. Nothing in the estate can reboot a host into an installer today.
2. **A window.** `i2` carries `auth` (Authentik), which gates sign-in at the edge; `i4`
   carries the edge itself.
3. **Restore material** for every instance on that host: `incus export` per instance to `i5`
   (`/tank/rebuild/<host>/`), which has 1.38 T free.
4. **For `i4`: a working `proxy` restore point** *or* an explicit decision to rebuild from a
   hand-made tar (see below). There is none today.

## Order

Do `i2` first: it is not the edge, and finishing it proves the procedure before the host
that carries every door is touched.

### Phase 0 — capture (any host, no downtime)

```sh
# on the host being rebuilt
incus list --format csv -c n | while read -r name; do
    incus config show "$name" > "/root/$name.config.yaml"
    incus export "$name" "/var/lib/incus/exports/$name.tar.gz"
done
# and the host's own Docker state, which `incus export` does not touch
docker ps -a --format '{{.Names}}\t{{.Image}}' > /root/docker-inventory.txt
docker volume ls --format '{{.Name}}' > /root/docker-volumes.txt
```

Copy the exports and the inventory to `i5`. Record `netplan`/`/etc/network/interfaces`,
`/etc/hosts`, the Incus preseed (`/var/lib/incus/preseed.yaml`), and `incus config show`
for the host profile — every one of them is a decision that is easy to lose.

### Phase 1 — `i2`

1. Install Ubuntu Server, manual partitioning: 1 GiB ESP, 60 GiB `/` (ext4), the rest
   **unformatted** as `sda3`.
2. `apt install -y zfsutils-linux`, then create the pair the other hosts have:

   ```sh
   zpool create -o ashift=12 incus /dev/sda3
   zfs create incus/tank
   systemctl enable --now zfs-import-cache zfs-mount
   incus storage create incus zfs source=incus
   incus storage create tank  zfs source=incus/tank
   ```

   This is `i3`'s layout exactly: `incus` is the zpool, `incus/tank` its child dataset, so
   the two Incus pools share the device without either owning the whole disk.
3. Restore the host's own services first — the console (with its `/data` volume),
   `scif-*`, `ami-bridge` — then `incus import` each instance export and start it.
   `auth` goes first among the instances: the edge's sign-in depends on it.
4. Verify: `incus storage list` shows two `zfs` pools; `zpool status` is clean; `incus list`
   shows every instance `RUNNING`; `ensure-console-ami.py` puts the console's AMI settings
   back; the estate checks are 49/49.

### Phase 2 — `i4`

Identical partitioning and pool creation. The difference is `proxy`:

- **With a restore point** (the intended path): `restore-proxy.sh <stamp> --replace` on
  `i4`, which rebuilds the container, `/data`, and the deploy directories and then verifies
  itself (address, NPM host-conf count, `docker ps`, the innotel-site units, and
  `https://innotel.us/` answering 200).
- **Without one** (today): stop `proxy`, tar `/data`, `/usr/src/innotel-deploy`,
  `/usr/src/innotel-site` and the units from inside the container to `i5`, `incus export
  proxy`, reinstall, `incus import`, unpack the directories back onto the host, start.
  This is hand work with no verification step — say so in the change record.

Record `incus config show proxy` and the netplan inside it before either path: `.71` is the
edge address, and how it is attached (static on the instance, or routed/ARP by the host) has
to be reproduced exactly, not guessed.

## `i5` cannot gain a second pool without being repartitioned

`i5`'s 1.8 T is 100 G `ubuntu-lv` for `/` and 1.7 T `ubuntu-vg/incus` as a `zfs_member`;
`vg_free` is `0`. A `tank` pool there needs the same repartition — but `i5` also holds
1.38 T of the estate's data (the media library among it), so its rebuild is a copy-out and
copy-back, not a reinstall. Treat it as a third phase with its own window.

## The shared pool question

"One storage pool for everything" cannot be a pool on one host mounted by the others: Incus
pool drivers are `dir`, `btrfs`, `lvm`, `zfs` and `ceph` — **NFS is not one**, so an NFS
export from `i5` can be mounted *inside* instances but cannot be an Incus pool.

Two honest options:

- **Ceph** across `i5` + `i3` + `i1` (three monitors, one OSD network): the only way to get
  a genuinely shared pool every host can place instances on. It costs a dedicated network
  and RAM the hosts have (14–30 G), and it is a larger project than this rebuild.
- **Per-host pools plus one bulk host** — which is what the estate does now: `i5` carries the
  bulk data and 1.38 T free, `i1` carries `tank` at 635 G free, and instances that need bulk
  space are placed on those hosts. This is not a shared pool, but it is one place for the
  data, and it needs no reinstall.

## Open items

- `proxy` has **no restore point**; `proxy-backup.timer` is disabled on `i4` because a
  `dir`-pool snapshot freezes the edge. This closes itself once `i4` has ZFS.
- The offsite leg needs a root key for `i1` on `i4`; the existing key is on `i2`.
- The console's admin password drifts on every Coolify redeploy (the environment carries the
  new one, the volume keeps the old hash). The pin job now re-applies it and says so; the
  durable fix is a start-up hook in the image.
