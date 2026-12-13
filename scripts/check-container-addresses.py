#!/usr/bin/env python3
"""Fail when a container is not at the LAN address the estate expects it at.

WHY THIS EXISTS
---------------
Every service here is reached **by address**, not by name: the A records point at
`192.168.1.x`, each compose file publishes `192.168.1.x:port`, and every consumer dials
that address. So a container's address is not an implementation detail — it is the
interface, and the estate has no way to route around it.

That is exactly what went wrong on 2026-10-01. The `ontrak` container was recreated with
a new MAC, the router's DHCP reservation no longer matched it, and it came up on `.20`
instead of `.21`. Everything that binds a specific LAN address died at once:

  * `ontrak-sync-api` and `ontrak-sync-web` were `Exited (255)` — `docker compose` had
    been told `ONTRAK_API_BIND=192.168.1.21` and the box did not have that address, so
    the containers could never start;
  * the family stack (Genie, Sentinel, Tix, Training) kept *running* only because it
    binds `0.0.0.0` — they were up on an address nothing dials, which is down with
    extra steps;
  * `sync.ontrak.innotel.us` and `genie.ontrak.innotel.us` returned nothing.

Nothing reported any of that. `docker compose` failure looked like an application
problem, the DNS name resolved to the *right* answer for the wrong host, and the only
signal was a person noticing a dashboard was blank. This check is that signal.

THE RULES
---------
1. **The expectation table is the contract.** A running container whose IPv4 is not
   the address the table names is a failure, whatever its state looks like.
2. **A declared bind is a promise about the container's own address.** Where the table
   records the env vars a stack publishes on (`binds`), the value must be an address
   the container actually has. This is the `Exited (255)` case, caught by name rather
   than by symptom.
3. **DHCP is drift in waiting.** A container that gets its address from DHCP is
   reported: it is the state that produced this outage, and it will produce it again
   the next time the container is recreated or the lease expires. "Pinned" means a
   static address in whichever manager the container actually uses — netplan
   (`dhcp4: false`), systemd-networkd (an `Address=` and no `DHCP=ipv4`), or
   ifupdown (`iface eth0 inet static`). The estate has all three, so a check that
   only read netplan would call a pinned container DHCP.
4. **The table must not be stale in the other direction.** A running container the
   table does not know about is reported, because the table is only worth having if it
   is the estate as it is.
5. **A stopped container is not a finding.** It has no address to be wrong. It is
   reported so an operator knows what the table is covering.

The address table lives here rather than in a doc because a doc cannot fail a build.
`docs/container-placement.md` keeps the reasoning; this keeps the invariant.

    ./scripts/check-container-addresses.py                 # live, over ssh to each host
    ./scripts/check-container-addresses.py --hosts i1=root@192.168.1.51,...
    ./scripts/check-container-addresses.py --json

Reaching the hosts: with key-based `ssh` the check just runs. This estate reaches its
hosts with a password, so where `sshpass` is installed, set `SSHPASS` and it is handed
through (`SSHPASS='…' ./scripts/check-container-addresses.py`). Without either, the
check exits 2 rather than reporting a pass it cannot stand behind.

Exit codes: 0 = every address holds, 1 = at least one does not, 2 = the check could not
run (a host it needs was unreachable — never silently a pass).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from estate_check import Audit, Finding, read_host, ssh, write_prom  # noqa: E402

#: The `check` label this check publishes its metrics under (see estate_check).
CHECK = "container_address"

# --------------------------------------------------------------------------------------
# The estate as it should be
# --------------------------------------------------------------------------------------

#: host → {container: IPv4}. The addresses every A record and every published port names.
#: The table is the estate as it is, not as any one change left it: `i4` holds the edge's
#: companions (`terminal`, `vault`, `vpn`, `sage`, `telno`, `telno-turn`); the media and
#: business containers (`atlas`, `genesis`, `rizzaura`, `www`) moved to `i1`, and on
#: 2026-11-02 **`i3` was retired** — `distro`, `magnate`, `mail`, `monitor`, `onyx`, `pi`,
#: `signara` and `subscribe` all run on `i2` now, and `proxy` came back there on
#: 2026-10-26 — every one of them keeping its address through the move, because the
#: address is pinned in its own manager inside the container and `incus copy` carries the
#: rootfs. Read the entry that matches the host the container is on *now*; a stale row
#: here is a false alarm on every run, and a row for a host that no longer exists is
#: worse: the check cannot read it, so every run exits 2.
#: `nas` (`.89`, the Orion desktop) and `regcache` (`.79`) joined the table on 2026-10-24,
#: when `auvik` (`.72`), `atheniq` (`.59`), `blueprint` (`.76`) and `regcache` (`.79`)
#: were converted from netplan `dhcp4: true` to static — the addresses had not moved,
#: but DHCP is how they would (rule 3), and those four were the warnings left in this
#: check. `clearpath` (`.83`, `app.denovocredit.com`) joined the same day: it went onto
#: `i2` statically in its own netplan, and a second, device-less `clearpath` left on `i4`
#: by the first attempt was deleted rather than listed — a name on two hosts is a warning
#: about the estate, not a row for the table.
#: `mail` moved on again: it runs on `i2` since 2026-11-02, having been on `i1`, then
#: `i4` (2026-10-09), then `i3` (2026-10-15) before that host was retired — and
#: `check-alert-delivery.py` derives the host it reads the mail log on from this table —
#: so a stale row here does not merely warn, it leaves the estate unable to prove that
#: its alerts are *delivered* rather than only configured (the probe reads a mail log on
#: a host the server has left, and the check exits 2 instead of reporting).
#: `acme` (`.49`) was retired off i1 on 2026-10-02 and is no longer an address to watch.
#: `www` (`.80`) was retired on 2026-10-29: the public landing page it was named for is
#: served from `ord-atheniq` (`104.238.162.5:8086`, the target of the edge's
#: `innotel.us www.innotel.us` vhost), the container has been stopped since its host was
#: shut down on 2026-10-28 00:42, its rootfs volume is empty and its `boot.autostart` is
#: false — so nothing dials `.80` and nothing would answer if something did. Keeping the
#: row made `check-address-latency.py` fail on an address no A record or vhost names,
#: which is a false alarm in the loud direction: the check is supposed to report a dark
#: address *someone dials*. The container itself is still there, empty; deleting it is a
#: separate decision and no check depends on it.
#: `monitor` (`.88`, SigNoz) **left this table on 2026-11-16**, the day after SigNoz left
#: the estate. It had joined on 2026-10-26 as the last running container no row named;
#: what was true then is not now — no `signoz` container runs on any of the four hosts,
#: `.88` answers nothing, and the inventory `i2` published before it was switched off does
#: not list a `monitor`. The row therefore asserted an address nothing owns, and
#: `check-address-latency.py` dials every row in this table, so it kept a red check red
#: for a service that had been removed. Same shape as `capstone` above: re-add the row
#: with the address the day something is placed there.
#: `sage` (`.94`), `telno` (`.95`) and `telno-turn` (`.96`) joined the same day, for the
#: same reason `monitor` had: they run on `i4` and no row named them, so the check warned
#: about three containers that were behaving. All three are static in their own netplan
#: (`60-<name>.yaml`, `dhcp4: false`).
EXPECTED: dict[str, dict[str, str]] = {
    "i1": {
        # `atheniq` (.59) and `mail` (.15) were still listed under `i2`, where neither
        # has run for as long as the table has been wrong — every run reported "i2
        # atheniq: not present" until 2026-11-14. Both pin the address in their own
        # netplan, so only the host key moves. `mail` is what `check-mail-relay`,
        # `check-mail-sso` and `check-stalwart-oidc-cache` read, by address rather than
        # by host, which is why the check was the only thing that noticed.
        # `atheniq` (`.59`) left this host again on 2026-11-29: `incus list` on `.51` does
        # not name it and `i5` runs it at the same address, so the row is in the `i5`
        # block. Only the host key moved — the address is pinned in its own netplan.
        # `auvik` (`.72`) is **not** a row any more (2026-11-14). The container is
        # STOPPED with `boot.autostart: false` and nothing dials `.72` — none of the
        # edge's proxy_host blocks names it — so the row was asserting an address the
        # estate does not serve. `check-address-latency`, which reads this table, failed
        # on it every run: a dark address with no door in front of it is not an outage,
        # it is a row outliving its service. Re-add the row with its address the day the
        # container is started again.
        # Moved from i2 on 2026-10-30 (stopped, copied, started, then deleted there).
        # Each keeps the address pinned in its own netplan, so only the host key moved.
        # `genesis` (`.66`) moved on to `i3` on 2026-11-29; its row is in the `i3` block.
        "mail": "192.168.1.15",
        "ontrak": "192.168.1.21",
        # `regcache` (.79) and `rizzaura` (.62) are **not** rows here any more. Both
        # containers still exist on this host but are STOPPED (`incus list` on i1 and
        # i2, 2026-11-16): they are the copies the 2026-10-30 move left behind, and
        # only the `i2` rows run, at these same addresses. Two rows for one service
        # published `innotel_estate_check_address_latency_ms` twice with identical
        # labels — a duplicate series in the textfile, not a second measurement.
        # `sage` (.94) and `vault` (.73) arrived from `i4` on 2026-11-15 to make room for
        # the edge, which needed the ~2 GiB they held and `i4` did not have. `i4` keeps
        # both stopped as the rollback, so the address answers on exactly one host.
        "vault": "192.168.1.73",
        # `workloads` (`.113`) runs here and no row named it, so the check warned about a
        # container that was behaving (`i1 workloads: running and not in the table`).
        # The Coolify panel that used to live in it moved to its own `coolify` instance
        # on `i2` (`.85`) on 2026-11-20, and the `.113:8000` forward was retired; the row
        # stays because the container still runs here (`mintmark-web`), not the panel.
        "workloads": "192.168.1.113",
        # `atheniq-next` (`.120`) is **not a row** any more (2026-11-20). The cutover it was
        # built for was scrapped, and the lab went with it: the container is STOPPED, its
        # `boot.autostart` is false, and the edge's vhost for `next.atheniq.courses` is
        # disabled — so `.120` answers nothing and nothing dials it. A row is a promise that
        # the address still serves, which stopped being true the moment the box was stopped;
        # keeping it would have made `check-address-latency` fail every run on an address
        # nobody expects to answer, the false alarm the notes above describe for `auvik`,
        # `capstone`, `monitor` and `www`. The row comes back with the address the day the
        # container is started again; `docs/atheniq-stays-on-59-2026-11-20.md` has the
        # decision, and the address itself stays pinned in the container's own netplan.
        # `onyx` (`.60`) runs here since the 2026-11-15 rebalance, which is why it is an
        # `i1` row rather than the `i3` row it was first written as (see the note there).
        "onyx": "192.168.1.60",
    },
    # `monarch` (`.56`) is an `i2` row. It was listed under `i1` and the check reported
    # "i1 monarch: not present" on every run; i2 is up and running (owner, 2026-11-16) and
    # the container is there. The address is pinned in its own netplan, so only the host
    # key moves — the same shape as `atheniq` and `mail` above.
    "i2": {
        # Re-read on 2026-11-29: `auth`, `genie-preview`, `nas`, `regcache` and `subscribe`
        # run here. `atlas` and `monarch` are in the `i5` block, `blueprint` in `i3`,
        # `rizzaura` in `i3`; each keeps the address pinned in its own netplan, so only
        # the host key moved — the same rule as `atheniq` and `mail` above.
        # `auth` (`.127`) runs here and no row named it, so the check warned about a
        # container that was behaving (`i2 auth: running and not in the table`).
        "auth": "192.168.1.127",
        # "helper-sudo" (.150) runs here and no row named it, so the check warned
        # about a container that was behaving ("i2 helper-sudo: running and not in the table").
        "helper-sudo": "192.168.1.150",
        # `coolify` (`.85`) **left this block on 2026-11-20**: the panel was live-migrated
        # to `i3` (1.99 GB over `incus move`, which is why the panel went dark for half an
        # hour) and answers from there; it moved on to `i5` on 2026-11-29 and the row with it. Filed
        # here it reports `i2 coolify: not present`, and two rows for one address publish
        # the same `address_latency` series twice — the duplicate the `regcache`/
        # `rizzaura` note above describes. The stopped copy left on this host is the
        # rollback and belongs in no row, same as `onyx-retired`.
        # `clearpath` (`.83`) **left this table on 2026-11-29**. `incus list` on all five
        # hosts names no container called `clearpath`, the address has no ARP entry and no
        # DNS name, and the service the A record dials is served by the `coolify` stack on
        # `i5` (`clearpath.innotel.site` -> `192.168.1.85:4010`). The row asserted an
        # address nothing owns, so `check-address-latency.py`, which dials every row, kept
        # failing on it — the `auvik`/`monitor`/`www` shape above. Re-add the row with an
        # address the day a container is placed there again.
        # `copilotkit` (`.114`) went back to `i3` on 2026-11-21 and on to `i4` on 2026-11-29;
        # filed here it reported `i2 copilotkit: not present` while the running container
        # sat in no row at all. The address never moved — it is pinned in the container's
        # netplan — so only the host key changes, as it did for `atheniq` and `mail`.
        "genie-preview": "192.168.1.24",
        "nas": "192.168.1.89",
        "regcache": "192.168.1.79",
        # `sage` (`.94`) left this block on 2026-11-21: `incus list` on `.53` reports it
        # RUNNING there and the `i2` copy is gone, so filed here it reports
        # `i2 sage: not present` while the running container sits in no row. The row is in
        # the `i3` block; the address is unchanged because it is pinned in its netplan.
        # `subscribe` (`.58`) returned here from `i3` on 2026-11-18 — see `copilotkit` above.
        "subscribe": "192.168.1.58",
    },
    # `capstone` (`.30`, Zeus telephony) is **not** a row any more. It stopped on
    # 2026-11-02 and cannot be started on `i2`: the host reports 4.8 GiB total (1.3 GiB
    # available after the edge, mail, monitor and magnate) and the container's own stack
    # ran at 4.3 GiB against a 6 GiB cap, so a start there takes the box down rather than
    # bringing telephony up. It has no vhost (`capstone.innotel.us` resolves to the edge
    # and lands on the default server) and nothing on the estate dials `.30`, so the row
    # was asserting a service the estate does not run — and `check-address-latency`, which
    # reads this table, failed every run on a deliberately stopped container. Re-add the
    # row with the address the day it is placed on a host that can hold it.
    # `i3` (`192.168.1.53`) is a host again as of 2026-11-15 and took six of `i2`'s
    # containers while `i2` is reinstalled. Every one of them keeps the address it had —
    # it is pinned in the container's own netplan — so only the host key moved, which is
    # the point of the pin. `docs/estate-rebalance-2026-11-15.md` §14 has the cutover.
    # `subscribe` (`.58`) is a row under `i2`, where it came back on 2026-11-18.
    # `copilotkit` came back with it and then moved to `i3` again on 2026-11-21, so it is
    # a row here: filed under `i2` it reported `i2 copilotkit: not present` while the
    # running container sat in no row at all — the same false alarm in both directions
    # this table's own notes describe for `onyx`.
    "i3": {
        # Re-read on 2026-11-29: `apps` (`.124`), `blueprint` (`.76`), `distro` (`.61`),
        # `genesis` (`.66`), `haproxy` (`.126`), `magnate` (`.57`), `rizzaura` (`.62`) and
        # `sage` (`.94`) run here. `copilotkit` (`.114`) left for `i4`, and `coolify`
        # (`.85`) and `signara` (`.44`) for `i5`; each keeps the address pinned in its own
        # netplan, so only the host key moved. `apps` and `haproxy` had no row at all, so
        # the check warned about two healthy containers whose addresses were in no table.
        "apps": "192.168.1.124",
        "blueprint": "192.168.1.76",
        "distro": "192.168.1.61",
        "genesis": "192.168.1.66",
        "haproxy": "192.168.1.126",
        "magnate": "192.168.1.57",
        # `rizzaura` (`.62`) is a row here, not under `i4`: the re-read at the top of this
        # block names it here, `docs/host-map.md` and the `docs/container-placement.md`
        # table both read the container on `i3` on 2026-11-29, and the 2026-12-09 pass that
        # moved it swept `rizzaura`, `sage` and `atheniq` into `i4` together with no host
        # read behind any of them. Filed in `i4` it reports `i4 rizzaura: not present` about
        # a container that runs here while the running one sits in no row — the same false
        # alarm in both directions the `onyx` note below describes. The address is pinned in
        # its own netplan, so the host key is the only thing that changes.
        "rizzaura": "192.168.1.62",
        # `sage` (`.94`) moved here from `i2` on 2026-11-21, and the 2026-11-29 re-read at
        # the top of this block names it here. A later edit left the row under `i4`, where
        # it reported `i4 sage: not present` about a container that was running here all
        # along — the false alarm the `onyx` note below describes. Its public door moved to
        # the Coolify host (`.85:8791`, plain HTTP) on 2026-12-12, so
        # `edge-vhost-targets.tsv` names a published port; this row is the container.
        "sage": "192.168.1.94",
        # `onyx` is imported here and **STOPPED**: it mounts the USB block device
        # (`main-pool-usb`, `/dev/sdc`) and must not run detached from it. It used to be an
        # `i2` row; `i2` is up and running on 2026-11-16 (owner) (§19), so this copy is the only one
        # left and it waits here for the disk, or for the replacement host that can take it.
        # `onyx` (`.60`) is **not a row** while it is STOPPED waiting for its USB disk:
        # nothing answers and the check dialled it every run. Same shape as `auvik`,
        # `capstone`, `monitor` and `www`; re-add the row the day it runs.
        # `onyx` (`.60`) **is** a row again (2026-11-17), and it belongs *here*, under `i1`:
        # the container runs on this host at `.60`, and the check reported exactly that —
        # `i1 onyx: running and not in the table` — while a row filed under `i3` reported
        # `i3 onyx: not present`. An address the estate dials plus a row in the wrong host
        # block is the same false alarm in both directions.
        # `onyx-retired` (stopped, `i3`) is the copy the 2026-11-15 rebalance left behind as
        # the rollback, which is why the name appears on two hosts and only one is a row.
        # This dict must hold **no** `onyx` row: filed here it reported `i3 onyx: not
        # present` on every run while the running container was in no row at all.
        # `coolify` (`.85`) was a row here from 2026-11-20 to 2026-11-29, when the panel
        # moved on to `i5` and took its row with it. The check is what asked for it:
        # it reported `i3 coolify: running and not in the table` while a stopped copy sat
        # in `i2`'s list. The deploy panel was live-migrated off `i2` that evening — 1.99 GB
        # over `incus move`, which is why the panel went dark for half an hour and every
        # door behind it read as dead — and it answers `.85:8000` from this host now.
        # **This row is the reason the address must follow the container**: filed under
        # `i2` it would report `i2 coolify: not present` on every run while a healthy panel
        # served the estate from here. The stopped copy left on `i2` is the rollback, the
        # same shape as `onyx-retired` above, and belongs in no row.
        # `pi` (`.70`) **left this table on 2026-11-20**: the owner removed the container,
        # so the row asserted an address nothing owns and `check-address-latency.py`, which
        # dials every row, reddened the same run that noticed the absence. Same shape as
        # `auvik`, `capstone`, `monitor`, `www`, `telno` and `ontrak-tix-db`: re-add the row
        # with the address the day something is placed there.
    },
    "i4": {
        # No `rizzaura` or `atheniq` row here. Both were moved into this block by the
        # 2026-12-09 pass without a host read, and the docs put `rizzaura` on `i3` and
        # `atheniq` on `i5`; their rows are in those blocks with the reasoning beside them.
        # A row filed on a host the container does not run on is not harmless — it reports
        # `not present` on every run while the running container sits in no row at all.
        # Created 2026-11-15: the Tix database left host Docker for a capped container
        # (1 GiB hard, `swap=0`), which is what made its memory a number instead of an
        # absence. It answers `.68:5432` and `ontrak-tix-db-1` on the host is stopped with
        # its volume intact — no data was deleted (`estate-rebalance` §12.4).
        # `ontrak-tix-db` (`.68`) is **not a row** while its container is STOPPED: the
        # volume is intact and its host-Docker original is stopped beside it, so nothing
        # answers and nothing dials it. A row here made `check-address-latency.py` fail on a
        # deliberately stopped container every run — the same false alarm the notes above
        # describe for `auvik`, `capstone`, `monitor` and `www`. Re-add it the day it starts.
        # `proxy` (.71) arrived from `i2` on 2026-11-15 and is the edge again
        # (`estate-rebalance` §15). `sage` and `vault` left the other way the same
        # evening, because the edge needs more RAM than this host had free with them
        # running; their stopped copies remain here as the rollback.
        "proxy": "192.168.1.71",
        # `dns` (`.74`) is **not** a row any more (2026-12-12). `.74` is the dev box, not an
        # Incus host: `docs/host-map.md` records that neither `.30` nor `.74` answers, and
        # neither it nor `docs/container-placement.md` places a `dns` container on any host —
        # the authoritative resolver is Technitium inside `proxy` at `.71`, which is the
        # address `check-mail-auth.py` reads the zone from (`AUTHORITATIVE`), so the check
        # and this table agree by the `proxy` row rather than by a `dns` row of their own.
        # The row came in
        # from the same 2026-12-09 pass that misfiled `rizzaura`, `sage` and `atheniq`, and
        # a row for an address no host owns either reads as a missing container or leaves
        # `check-address-latency` dialling silence every run — the `auvik`/`monitor`/`www`
        # shape above. Re-add it with the host and address a live `incus list` names the day
        # a `dns` container runs.
        # `copilotkit` (`.114`) moved here from `i3` on 2026-11-29: `incus list` on `.54`
        # reports it RUNNING and the `i3` copy is gone. Address unchanged, as always.
        "copilotkit": "192.168.1.114",
        # `telno` (`.95`) is **not a row** any more (2026-11-17). `incus list` on all four
        # hosts shows no `telno` instance at all — `i4` carries `telno-turn` (`.96`) and
        # `telno-restore-check`, and the check reported `i4 telno: not present` on every
        # run. The row asserted an address nothing owns, which is the same shape as
        # `auvik`, `capstone`, `monitor` and `www` above. Re-add it with the address the
        # day telno runs again.
        # `terminal` (`.22`) is back (2026-11-18): the web terminal is `termix` on `:8080`,
        # with `guacd` (`:4822`), `zapit` (`:5150`) and `zapit-landing` (`:8081`) in the
        # same container. It had been STOPPED through the 2026-11-15 rebalance, so this
        # table dropped the row and nobody re-added it when the container came back — and
        # the vhost had gone dark with the row, so `terminal.innotel.us` resolved to the
        # edge and answered `TLS alert, unrecognized name` while a healthy terminal ran
        # behind it. That is the failure a row would have caught: the note that removed it
        # said "re-add it the day the terminal runs again", and that day was not noticed.
        "terminal": "192.168.1.22",
        "vpn": "192.168.1.43",
    },
    # `i5` (`192.168.1.55`) is a host the checks read since 2026-11-29: `incus list`
    # there names six running containers, and until it was added every one of their rows
    # reported `not present` against whichever host it had left. The addresses are
    # unchanged — each is pinned in its own netplan — so only the host key moved, the
    # same shape as `atheniq` and `mail` before them.
    "i5": {
        # `atheniq` (`.59`) is a row here: `docs/host-map.md` and the
        # `docs/container-placement.md` table both read it on `i5` on 2026-11-29, and the
        # `i1` note above says the same. The 2026-12-09 pass filed it under `i4` with no
        # host read behind it, and `i4 atheniq: not present` is what that bought — the false
        # alarm in both directions that this table's `onyx` note describes. Only the host
        # key changes; the address is pinned in the container's own netplan.
        "atheniq": "192.168.1.59",
        "atlas": "192.168.1.90",
        # `coolify` (`.85`) is here rather than `i3` since 2026-11-29: the panel moved
        # again, and filed under `i3` it reported `not present` while the panel served the
        # estate from this host. The address follows the container; the row follows the
        # address.
        "coolify": "192.168.1.85",
        "monarch": "192.168.1.56",
        "signara": "192.168.1.44",
        "telno-turn": "192.168.1.96",
    },
}

#: Where each host is reachable. Overridable with `--hosts`.
#: `i4` (`root@192.168.1.54`) joined this table on 2026-10-02: it took the edge and three
#: other containers off i1, so the addresses the estate dials now live there too, and a
#: table that skipped it would leave those addresses unwatched. `i3` (`192.168.1.53`) was
#: removed on 2026-11-02 when it was retired and **is back as of 2026-11-15**, carrying six
#: of `i2`'s containers — the addresses below are unchanged, so leaving it out now would
#: leave six dialled addresses unread. A host in this table must exist — the check exits 2
#: on one it cannot read, so a retired host left behind reads as an estate-wide outage
#: rather than as a stale row.
#: `i2` (192.168.1.52) was **decommissioned on 2026-11-16**
#: (`docs/estate-rebalance-2026-11-15.md` §19) and is out of this table for the reason
#: written above: a host named here that cannot be read exits 2, which would report the
#: decommission as an estate-wide outage.
HOSTS: dict[str, str] = {
    "i1": "root@192.168.1.51",
    "i2": "root@192.168.1.52",
    "i3": "root@192.168.1.53",
    "i4": "root@192.168.1.54",
    # `i5` (`192.168.1.55`) joined on 2026-11-29. `incus list` there names six running
    # containers and no check read the host, so every row for them reported `not present`
    # against whichever host they had left. A host the estate runs containers on is a
    # host every check reads — the same gap the `i4` note above describes.
    "i5": "root@192.168.1.55",
}

#: host → container → {env var: address it must have}. Rule 2, for the stacks whose whole
#: failure mode is "the address in `.env` is not the one the box has".
BINDS: dict[str, dict[str, dict[str, str]]] = {
    "i1": {
        "ontrak": {
            "ONTRAK_API_BIND": "192.168.1.21",
            "ONTRAK_WEB_BIND": "192.168.1.21",
        }
    }
}

#: host → container → the mount point that container's stack cannot work without.
#: Checked inside the container (rule 4), because a bind mount that did not arrive
#: leaves an address-correct container that still cannot serve.
DATA_MOUNTS: dict[str, dict[str, str]] = {
    #: The edge's `/data` is a host bind mount (`estate-rebalance` §15.1), so rule 4 asks the
    #: host that actually runs `proxy` for its mount table — `i2` after the 2026-10-26
    #: recreation, `i4` after the 2026-11-15 move. Pointing this at a host that no longer
    #: holds the container makes the probe answer about something else and pass.
    "i4": {"proxy": "/data"},
}

#: What each address is for. Reported, so a failure names the thing that broke.
ROLES: dict[str, str] = {
    "192.168.1.21": "ontrak family + Ontrak Sync",
    "192.168.1.24": "the Genie preview (`innotel/ontrak-genie:main`)",
    "192.168.1.56": "monarch — media",
    # The LMS moved off this container on 2026-10-27 (NPM hosts 240/242/243 now forward
    # to 104.238.162.5:18080). The container itself did not stay on i2: by 2026-10-27 the
    # copy on i2 was STOPPED and this address belongs to the `atheniq` container running
    # on `ord` (the VPS, 104.238.162.5), reached over the `offload-l2` VXLAN/WireGuard
    # stretch. It still serves the apps that have not moved yet (the SSO pair, the two
    # python portals and the course-generation console), so a failure here is still an
    # outage for those — but no longer for the LMS.
    "192.168.1.59": "the AthenIQ container on ord (LMS migrated out; remaining apps here)",
    "192.168.1.71": "the Cerulean edge (NPM, Authentik, Vault, DNS)",
    "192.168.1.15": "mail (SMTP/IMAP)",
    "192.168.1.22": "the web terminal",
    "192.168.1.43": "WireGuard VPN",
    "192.168.1.73": "Vaultwarden + Linkwarden + Meilisearch",
    "192.168.1.76": "blueprint",
    "192.168.1.79": "regcache",
    "192.168.1.124": "apps",
    "192.168.1.126": "haproxy",
    "192.168.1.127": "auth",
    "192.168.1.89": "the NAS desktop (`nas.innotel.us`)",
    "192.168.1.94": "sage",  # the container; the sage.innotel.tech door now dials 192.168.1.85:8791
    "192.168.1.95": "telno",
    "192.168.1.96": "telno-turn (TURN relay)",
}


# --------------------------------------------------------------------------------------
# The decision — pure, so it is the thing under test
# --------------------------------------------------------------------------------------


@dataclass
class Instance:
    """One instance as it actually is."""

    name: str
    state: str
    address: str | None = None
    #: False when no manager declares the address static — see rule 3.
    pinned: bool = True
    #: `container` or `virtual-machine`. A VM is not a container: it has no cgroup to
    #: probe and, unless something runs an agent inside the guest, no address incus can
    #: report — so the rules that read those are container-shaped (see `audit`).
    kind: str = "container"
    #: Whether the container's required mount point (rule 4) was observed to be a
    #: mount point. None means "not observed": the probe is only run for the
    #: containers in `DATA_MOUNTS`, and a caller (a test, or a host that could not
    #: be read) may supply no answer. None is never a finding — an absent
    #: observation is not evidence that the mount is missing.
    data_mounted: bool | None = None


def audit(observed: dict[str, Iterable[Instance]]) -> Audit:
    """Compare what the hosts report against `EXPECTED` / `BINDS`."""
    out = Audit()

    for host, wanted in EXPECTED.items():
        seen = {inst.name: inst for inst in observed.get(host, [])}

        for name, address in sorted(wanted.items()):
            inst = seen.pop(name, None)
            if inst is None:
                out.findings.append(
                    Finding("missing", "fail", f"{host} {name}: not present (the table expects {address})")
                )
                continue
            if inst.state != "RUNNING":
                out.findings.append(
                    Finding("stopped", "note", f"{host} {name}: {inst.state} — no address to be wrong")
                )
                continue
            if inst.address is None:
                if inst.kind == "virtual-machine":
                    out.findings.append(
                        Finding(
                            "vm_no_address",
                            "note",
                            f"{host} {name}: a virtual machine with no address incus can see — "
                            "its guest reports one only with an agent installed, so this is "
                            "not the renumber rule 1 is about",
                        )
                    )
                    continue
                out.findings.append(
                    Finding("no_address", "fail", f"{host} {name}: running with no IPv4 (the table expects {address})")
                )
                continue
            # The LMS moved off this container on 2026-10-27 (NPM hosts 240/242/243
            # now forward to 104.238.162.5:18080). The container itself did not stay on
            # i2: by 2026-10-27 the copy on i2 was STOPPED and this address belongs to the
            # atheniq container running on ord (the VPS, 104.238.162.5), reached over the
            # offload-l2 VXLAN/WireGuard stretch. It still serves the apps that have not
            # moved yet (the SSO pair, the two python portals and the course-generation
            # console), so a failure here is still an outage for those — but no longer for
            # the LMS.
            if inst.address != address:
                role = ROLES.get(address, "a published service")
                out.findings.append(
                    Finding(
                        "address_moved",
                        "fail",
                        f"{host} {name}: at {inst.address}, expected {address} — "
                        f"{role} is dialled at {address}; anything binding it cannot start",
                    )
                )
            if not inst.pinned:
                out.findings.append(
                    Finding(
                        "not_pinned",
                        "warn",
                        f"{host} {name}: address comes from DHCP — a renumber is how this outage happens",
                    )
                )
            # Rule 2: what the stack publishes on must be an address the stack has.
            for var, bound in sorted(BINDS.get(host, {}).get(name, {}).items()):
                if bound != (inst.address or ""):
                    out.findings.append(
                        Finding(
                            "bind_mismatch",
                            "fail",
                            f"{host} {name}: {var}={bound} but the container is at "
                            f"{inst.address or '(none)'} — the service cannot bind and will not start",
                        )
                    )
            # Rule 4: an address-correct container can still be unusable. `proxy`
            # serves NPM out of a `/data` bind mount (proxy_host configs,
            # custom_ssl, letsencrypt-acme-challenge, database.sqlite, keys.json).
            # If that mount did not arrive — an incus raw.mount that lost a race
            # with nginx startup — the container is at the right address and still
            # cannot route: it looks like a dead secondary to NPM while every other
            # rule passes. Report it separately for that reason.
            #
            # `data_mounted` is None when nobody observed it (see `Instance`), and
            # None is deliberately silent: this decision function must not invent a
            # failure out of a missing observation.
            if inst.data_mounted is False:
                out.findings.append(
                    Finding(
                        "data_mount_missing",
                        "fail",
                        f"{host} {name}: {DATA_MOUNTS[host][name]} is not a mount point — "
                        "the stack reads its state from there and will serve nothing; "
                        "restore the incus bind mount (type=bind,source=/usr/src/proxy/data,target=/data)",
                    )
                )

        for name, inst in sorted(seen.items()):
            if inst.state == "RUNNING":
                if inst.kind == "virtual-machine":
                    # A VM that answers to no address is not the table being stale; the
                    # first Windows build VM in the estate (2026-10-26) warned on every
                    # run for exactly this.
                    out.findings.append(
                        Finding(
                            "vm_unlisted",
                            "note",
                            f"{host} {name}: running virtual machine, not in the table — "
                            "add it only if the estate dials its address",
                        )
                    )
                    continue
                out.findings.append(
                    Finding("unexpected", "warn", f"{host} {name}: running and not in the table — update the table")
                )

    return out


# --------------------------------------------------------------------------------------
# The signal, so a renumber reaches someone
# --------------------------------------------------------------------------------------
#
# The textfile this check publishes is written by `estate_check.write_prom`, so every
# host-level check shares one metric family — `innotel_estate_check`, one series per check
# via the `check` label — and one set of alert rules
# (`extensions/monitoring/prometheus/rules/estate-checks.yml`). The contract (the metric
# names, and why a check that cannot reach a host publishes 0 rather than nothing) is
# described in `estate_check`. This check contributes only its `CHECK` name.


# --------------------------------------------------------------------------------------
# The estate, as it is
# --------------------------------------------------------------------------------------


#: Reaching a host is shared with the other estate checks (`estate_check.ssh`), so the
#: key/password behaviour — and why `BatchMode=yes` is dropped when SSHPASS is set — is
#: described in one place.
_ssh = ssh


def _first_lan_address(text: str) -> str | None:
    """The first LAN address in an `incus list -c ns4` address field.

    The field is a CSV-quoted, newline-separated list like
    `"192.168.1.56 (eth0)\n172.20.0.1 (br-…)"`, so it is split on comma, quote,
    whitespace and `/` (a CIDR suffix is cut) before the prefix test. A container whose
    only addresses are bridges (docker0, br-…) has no LAN address and returns None.
    """
    for token in re.split(r"[\s,\"/]+", text):
        if token.startswith("192.168.1."):
            return token
    return None


def gather(hosts: dict[str, str], runner: Callable[[str, str], str] = _ssh) -> dict[str, list[Instance]]:
    """Read each host's containers, their addresses and whether they are pinned.

    `pinned` is answered from the container's own configuration, read from whichever
    manager holds it: a static declaration in netplan, systemd-networkd or ifupdown is
    what survives a recreation, and it is what the fix for the 2026-10-01 outage put in
    place (see rule 3).
    """
    observed: dict[str, list[Instance]] = {}
    for host, target in hosts.items():
        listing = read_host(host, target, "incus list --format csv -c nts4", runner)
        instances: list[Instance] = []
        for line in listing.splitlines():
            if not line.strip():
                continue
            name, _, rest = line.partition(",")
            kind, _, rest = rest.partition(",")
            state, _, addresses = rest.partition(",")
            # `incus list -c t` prints the type upper-case: CONTAINER, VIRTUAL-MACHINE.
            kind = kind.strip().lower()
            address = _first_lan_address(addresses)
            pinned = True
            mount = DATA_MOUNTS.get(host, {}).get(name.strip())
            data_mounted: bool | None = None
            if mount and state.strip() == "RUNNING" and kind != "virtual-machine":
                try:
                    # Field 5 of /proc/self/mountinfo is the mount point. A mount
                    # that is absent falls through to the root filesystem, which is
                    # exactly the state this rule exists to catch.
                    probe = runner(
                        target,
                        "incus exec %s -- bash -c "
                        "'grep -q \" %s \" /proc/self/mountinfo "
                        "&& echo mounted || echo absent' </dev/null" % (name.strip(), mount),
                    )
                    data_mounted = probe.strip().endswith("mounted")
                except Exception:  # not observed is not the same as not mounted
                    data_mounted = None
            if state == "RUNNING" and kind != "virtual-machine":
                try:
                    # One shell probe, because it runs inside the container and the
                    # three managers are told apart only there. `s` starts as dhcp and
                    # is set to static by the first manager that declares the address.
                    probe = runner(
                        target,
                        "incus exec %s -- bash -c '"
                        "s=dhcp; "
                        "grep -sq \"dhcp4: false\" /etc/netplan/*.yaml 2>/dev/null && s=static; "
                        "if [ \"$s\" = dhcp ]; then "
                        "grep -sqE \"^[[:space:]]*Address[[:space:]]*=\" /etc/systemd/network/*.network 2>/dev/null && "
                        "! grep -sqE \"^[[:space:]]*DHCP[[:space:]]*=[[:space:]]*(ipv4|yes|true)\" /etc/systemd/network/*.network 2>/dev/null && s=static; "
                        "fi; "
                        "if [ \"$s\" = dhcp ]; then "
                        "grep -sqE \"iface[[:space:]]+eth0[[:space:]]+inet[[:space:]]+static\" /etc/network/interfaces /etc/network/interfaces.d/* 2>/dev/null && s=static; "
                        "fi; "
                        "echo $s' </dev/null" % name,
                    )
                    pinned = "static" in probe
                except Exception:  # a container we cannot exec into is not pinned *silently*
                    pinned = False
            instances.append(
                Instance(
                    name=name.strip(),
                    state=state.strip(),
                    address=address,
                    pinned=pinned,
                    kind=kind or "container",
                    data_mounted=data_mounted,
                )
            )
        observed[host] = instances
    return observed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hosts", help="name=target pairs, comma separated (default: the table's)")
    parser.add_argument("--json", action="store_true", help="machine-readable findings")
    parser.add_argument(
        "--prom",
        metavar="PATH",
        help="also write a Prometheus textfile here, for node-exporter's textfile collector",
    )
    args = parser.parse_args(argv)

    hosts = dict(HOSTS)
    if args.hosts:
        hosts = {}
        for pair in args.hosts.split(","):
            name, _, target = pair.partition("=")
            hosts[name.strip()] = target.strip()

    def emit(result: Audit | None, ran: bool) -> None:
        if args.prom:
            try:
                write_prom(args.prom, CHECK, result, ran)
            except OSError as error:
                print(f"check-container-addresses: could not write {args.prom}: {error}", file=sys.stderr)

    missing = [t for t in (shutil.which("ssh"),) if t is None]
    if missing:
        print("check-container-addresses: no ssh on PATH", file=sys.stderr)
        emit(None, ran=False)
        return 2

    try:
        observed = gather(hosts)
    except Exception as error:  # unreachable host is not a pass — see the module docstring
        print(f"check-container-addresses: could not read a host: {error}", file=sys.stderr)
        if not (os.environ.get("SSHPASS") and shutil.which("sshpass")):
            print(
                "check-container-addresses: reads hosts with key-based `ssh`; where the "
                "estate uses passwords instead, set SSHPASS and install sshpass",
                file=sys.stderr,
            )
        emit(None, ran=False)
        return 2

    result = audit(observed)
    emit(result, ran=True)
    if args.json:
        print(json.dumps([f.__dict__ for f in result.findings], indent=2))
    else:
        for level in ("fail", "warn", "note"):
            for finding in [f for f in result.findings if f.level == level]:
                print(f"{level.upper():4} {finding.message}")
        print(
            f"\ncheck-container-addresses: {len(result.failures)} failure(s), "
            f"{len([f for f in result.findings if f.level == 'warn'])} warning(s)"
        )
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
