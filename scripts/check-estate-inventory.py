#!/usr/bin/env python3
"""Fail when the estate has an incus host or storage pool the docs do not know about.

WHY THIS EXISTS
---------------
The placement page said "three Incus hosts" and listed none of i2's storage beyond
`tank`. Both were wrong: a fourth host, `i4` (`.54`), was reachable and trusted by the
other three, and i2 had grown a second, 465 GiB pool (`main-pool`) that its `default`
and `docker` profiles point at — onto which the containers were spread across two
pools, half on each. That split has since been reconciled and then rebuilt again: on
2026-10-28 i2 carries `default` (a `dir` pool on the 47 G root filesystem, empty) and
`fast` (one 298 G zpool, which holds every container), and `main-pool`, `tank` and
`docker` are all gone. Neither the host nor the
pool had been hidden — `incus remote
list` and `incus storage list` name them on any host — but nothing compared them
against what the estate believes it has, so a host or a pool could appear and the docs
would keep describing the estate that used to exist.

This is that comparison. The inventory below is the estate as it should be; anything
on a host that is not in it is reported, and so is a known pool that has gone missing.

THE RULES
---------
1. **A host the estate trusts is a host the estate should know.** Every `incus`
   remote configured on any host, resolved to its address, must be in the inventory.
   An address with no entry is a failure — that is what an unaccounted fourth host
   looks like from the inside.
2. **A storage pool is estate structure, not a detail.** Any pool on a known host
   that the inventory does not name is a failure; a pool it names that is gone is a
   warning (a pool can be retired on purpose, and the page then says so).
3. **Every host the inventory names is required.** `i4` was the test bench whose
   absence was only a warning; on 2026-10-02 it took the edge and three other
   containers off i1 (see `docs/container-placement.md`), so it is an estate host now
   and a host that does not answer is exit 2 like any other.

Usage:
    ./scripts/check-estate-inventory.py
    ./scripts/check-estate-inventory.py --prom /path/to/textfile
    SSHPASS='…' ./scripts/check-estate-inventory.py

Exit codes: 0 = the estate is the one the inventory describes, 1 = something is not
in it (or has gone), 2 = a required host could not be read (never silently a pass).
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from estate_check import Audit, Finding, HostUnreadable, read_host, ssh, write_prom  # noqa: E402

CHECK = "estate_inventory"

#: The estate as it should be: name → address, and the storage pools each host may have.
#: Cross-checked against docs/container-placement.md — a change here is a change there.
#: `i3` was retired on 2026-11-02 and **returned on 2026-11-15** (rebuilt, Ubuntu 26.04.1,
#: Incus 6.0.5), so it is a host this check asserts against again. The 2026-11-02 lesson
#: still holds in both directions: a host left here after it is gone makes the whole run
#: exit 2, because a host that does not answer is never silence.
#: `i2` is **up and running** at `192.168.1.52` — the owner confirmed it on 2026-11-16 after
#: this table had been edited to drop it. The 2026-11-15 rebalance moved six of its
#: containers to `i3`; it did not retire the host, and leaving it out is what made `i1` and
#: `i4` report a trusted address the inventory did not name. A host is a row here, in
#: `POOLS` and in `ROLE` at the same time, or this check fails closed.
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

#: address → name, derived from HOSTS, so the two cannot drift.
ADDRESS_OF: dict[str, str] = {name: target.split("@", 1)[-1] for name, target in HOSTS.items()}
NAME_OF_ADDRESS: dict[str, str] = {address: name for name, address in ADDRESS_OF.items()}

#: name → the storage pools that host is allowed to have. A pool not listed is a failure.
POOLS: dict[str, set[str]] = {
    # `tank` arrived on 2026-11-17: a dataset of i1's own root zpool (`source=incus/tank`,
    # the same construction as i3's), created for the `onyx-data` volume as `onyx` moved
    # here. A pool that exists and is unnamed is exactly what this check is for — it caught
    # the move mid-flight, which is why the row is recorded rather than the pool hidden.
    "i1": {"incus", "tank"},
    # `i2` was rebuilt on 2026-11-28, and the two pools the old row recorded went
    # with it: `fast` and `incus` no longer exist there. The only pool
    # `incus storage list` names is `tank` (dir, on the 455 G root, 9 users — the five
    # containers plus the profiles). Measured 2026-11-29.
    "i2": {"tank"},
    # `incus` (zfs, 362 G) holds the container rootfs; `tank` was created on 2026-11-15
    # because `onyx` mounts a custom volume named `tank/onyx-data` and a container's device
    # is validated against the pool's name, not its size. It is a dataset of the same
    # zpool (`source=incus/tank`), not a second disk.
    "i3": {"incus", "tank"},
    # The same rebuild, the same result: `default` is gone, and `tank` (dir, 7 users —
    # four containers plus the profiles) is the only pool on this host. Measured
    # 2026-11-29.
    "i4": {"tank"},
    # `incus` (zfs) is the only pool `incus storage list` names on `.55`.
    "i5": {"incus"},
}

#: Hosts whose absence is a warning rather than an exit 2. Empty: when `i4` was the
#: bench this held it; it became a real host on 2026-10-02, so every host named above
#: must answer. The mechanism stays because a bench-style host may return.
OPTIONAL: set[str] = set()

#: What each host is for. Reported, so a finding says what the host is.
ROLE: dict[str, str] = {
    "i1": "estate (mail, ontrak, onyx, vault, workloads)",
    "i2": "estate (auth, genie-preview, helper-sudo, nas, regcache, subscribe)",
    "i3": "estate (apps, blueprint, distro, genesis, haproxy, magnate)",
    "i4": "estate (atheniq, copilotkit, dns, proxy, rizzaura, sage, terminal, vpn)",
    "i5": "estate (atlas, coolify, monarch, signara, telno-turn)",
}


@dataclass
class HostView:
    """One host as it is: the addresses it trusts, the pools it has, and whether it answered."""

    name: str
    remotes: list[str] = field(default_factory=list)  # addresses of protocol=incus remotes
    pools: list[str] = field(default_factory=list)
    reachable: bool = True


def _remote_address(url: str) -> str | None:
    """The address an incus remote URL names, or None for a non-incus-API endpoint."""
    parsed = urlparse(url)
    return parsed.hostname or None


def audit(views: list[HostView]) -> Audit:
    """Compare what the hosts report against HOSTS / POOLS."""
    out = Audit()
    known_addresses = set(NAME_OF_ADDRESS)
    for view in views:
        if not view.reachable:
            if view.name in OPTIONAL:
                out.findings.append(
                    Finding("bench_unreachable", "warn", f"{view.name}: bench not reachable — {ROLE.get(view.name, '')}")
                )
            continue

        for address in sorted(set(view.remotes)):
            if address not in known_addresses:
                out.findings.append(
                    Finding(
                        "unknown_host",
                        "fail",
                        f"{view.name} trusts an incus host at {address} that the inventory does not name — "
                        f"a host or pool the estate has but the docs do not describe",
                    )
                )

        known = POOLS.get(view.name, set())
        for pool in sorted(set(view.pools) - known):
            out.findings.append(
                Finding(
                    "unknown_pool",
                    "fail",
                    f"{view.name} has storage pool '{pool}' the inventory does not name "
                    f"(known: {', '.join(sorted(known)) or 'none'}) — record it or retire it",
                )
            )
        for pool in sorted(known - set(view.pools)):
            out.findings.append(
                Finding(
                    "missing_pool",
                    "warn",
                    f"{view.name} no longer has the pool '{pool}' the inventory names",
                )
            )
    return out


# --------------------------------------------------------------------------------------
# The estate, as it is
# --------------------------------------------------------------------------------------


def gather(hosts: dict[str, str], optional: set[str], runner=ssh) -> list[HostView]:
    """Read each host's trusted incus remotes and its storage pools."""
    views: list[HostView] = []
    for name, target in hosts.items():
        try:
            remotes_csv = read_host(name, target, "incus remote list --format csv", runner)
            pools_csv = read_host(name, target, "incus storage list --format csv -c n", runner)
        except HostUnreadable:
            if name in optional:
                views.append(HostView(name=name, reachable=False))
                continue
            raise
        remotes = []
        for line in remotes_csv.splitlines():
            columns = line.split(",")
            if len(columns) < 3 or columns[2].strip() != "incus":
                continue
            address = _remote_address(columns[1].strip())
            if address:
                remotes.append(address)
        pools = [line.split(",")[0].strip() for line in pools_csv.splitlines() if line.strip()]
        views.append(HostView(name=name, remotes=remotes, pools=pools))
    return views


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hosts", help="name=target pairs, comma separated (default: the estate's)")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here for the alerts")
    args = parser.parse_args(argv)

    hosts = dict(HOSTS)
    optional = set(OPTIONAL)
    if args.hosts:
        hosts = {}
        for pair in args.hosts.split(","):
            name, _, target = pair.partition("=")
            hosts[name.strip()] = target.strip()
        optional = set()

    def emit(result: Audit | None, ran: bool) -> None:
        if args.prom:
            try:
                write_prom(args.prom, CHECK, result, ran)
            except OSError as error:
                print(f"check-estate-inventory: could not write {args.prom}: {error}", file=sys.stderr)

    if shutil.which("ssh") is None:
        print("check-estate-inventory: no ssh on PATH", file=sys.stderr)
        emit(None, ran=False)
        return 2

    try:
        views = gather(hosts, optional)
    except Exception as error:
        print(f"check-estate-inventory: could not read a host: {error}", file=sys.stderr)
        if not (os.environ.get("SSHPASS") and shutil.which("sshpass")):
            print(
                "check-estate-inventory: reads hosts with key-based `ssh`; where the estate uses "
                "passwords instead, set SSHPASS and install sshpass",
                file=sys.stderr,
            )
        emit(None, ran=False)
        return 2

    result = audit(views)
    emit(result, ran=True)
    for level in ("fail", "warn", "note"):
        for finding in [f for f in result.findings if f.level == level]:
            print(f"{level.upper():4} {finding.message}")
    described = ", ".join(f"{v.name} ({ROLE.get(v.name, '?')})" for v in views if v.reachable)
    print(f"\ncheck-estate-inventory: {len(result.failures)} failure(s), {len(result.warnings)} warning(s)")
    print(f"  read: {described}")
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
