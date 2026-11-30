# i5 host configuration

`i5` (`192.168.1.55`) is a bare-metal Incus host (8 vCPU, 30.3 GiB, ZFS `incus` 1.70 T)
carrying six containers — `atheniq`, `atlas`, `coolify`, `monarch`, `signara`, `telno-turn`.
It is the most committed host in the estate (~75 % of RAM in Incus limits); placement and caps
live in `docs/container-placement.md`.

## Host tooling

Two health checks run here because their subject is an instance on this host: each reads a
database inside `coolify` or `signara` with `incus exec`, which only works where the instance
lives. Their units are also installed on i3 and disabled there, left from when those instances
did.

| File | Installed to | What runs it |
|---|---|---|
| `../../scripts/coolify-server-health.sh` | `/root/coolify-server-health.sh` | `coolify-server-health.timer`, every five minutes: `servers.unreachable_count > 0` |
| `../../scripts/signara-schema-health.sh` | `/root/signara-schema-health.sh` | `signara-schema-health.timer`, every six hours: primary keys, foreign keys, unique indexes |
| `../../scripts/host-health` | `/usr/local/sbin/host-health` | `host-health.timer`, every minute |

Both scripts read their notification targets from `/root/coolify-health.env`, which stays on
the host and is not versioned. `check-timer-subject.py` carries both subjects as declarations:
the units name only the script, so `instance coolify` and `instance signara` are what say
which host can run them.

## The media library (2026-11-30)

`/tank/media-downloads` — 249 G, 355 files — is the estate's **only** media library, and
`monarch` reads it as `/data/media`. It is the copy the move from i2 produced, and the only one
still being written to (12 files in the two days before this pass).

The older copies were removed once each was proved a subset of this one, file by file and
size by size:

| was | size | relation to the library |
|---|---|---|
| `i1:/tank/media-downloads` | 135 G | all 266 files present here, identical sizes |
| `i2:/tank/media-downloads` | 136 G | byte-identical mirror of i1's copy, and `media-sync.timer` kept copying it |
| `i3:/srv/media-downloads` | 35.8 G | 172 files; the only five not here were abandoned dot-file partials from 2026-11-21 |

That freed 307 G in total. The library is now **single-copy**: it lives on this host's `incus`
pool (1.38 T free) and nowhere else, so it is worth knowing that a `zpool` failure here loses
it. i1's `tank` has 635 G free if a second copy is ever wanted — it was deleted rather than kept
because three stale partial copies are not redundancy, they are drift.
