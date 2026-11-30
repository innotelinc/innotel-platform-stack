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
