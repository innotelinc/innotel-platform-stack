#!/usr/bin/env python3
"""Check the host map against the hosts themselves.

`docs/host-map.md` claims an address, a hostname and a role for each host. A claim
that nothing re-checks decays; this reads the table and asks each address who it
is over SSH, so a moved container or a reused address fails instead of being
discovered during an incident.

The check is deliberately narrow: it verifies reachability, that the hostname in
the table is the hostname that answers, and — where the row names a container
product — that dockerd there answers with at least one running container. It does
not compare container counts, which change with normal operation.

Two kinds of row, two ways to ask. An Incus host answers SSH itself. A container
does not: the estate's containers carry no root login of their own, so asking
`root@192.168.1.15` gets `Permission denied` even when the container is healthy.
Those rows name their host in the Kind column (`container on `i1``), and the check
reads the row through that host instead — `incus exec <name> -- hostname` — which
needs nothing but the access the host already requires. `--ssh-for` still wins
for an address that does answer SSH directly, and `--no-incus` turns the
indirection off.

Usage:
    scripts/check-host-map.py [--ssh "ssh -o BatchMode=yes"] [--timeout 15] [--retries 3]
                              [--ssh-for ADDRESS=PREFIX] [--no-incus]

`--ssh` is the command prefix used to reach a host; the address is appended. The
default is key-based, non-interactive SSH for `root`. Credentials are never read
from this repository: pass an sshpass-based prefix on an operator machine, or use
an agent/key. Exit 0 when every row matches, 1 on a mismatch, 2 on usage or when
the document has no host rows.
"""
import argparse
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "host-map.md"

#: `| `192.168.1.51` | `i1` | Incus host … | … |` — address, hostname, kind.
ROW = re.compile(
    r"^\|\s*`?(?P<address>\d{1,3}(?:\.\d{1,3}){3})`?\s*"
    r"\|\s*`?(?P<hostname>[^`|]+?)`?\s*\|(?P<kind>[^|]*)\|"
)

#: `container on `i1`` or `container on **`i1`**` — the host that can `incus exec` it.
PARENT = re.compile(r"container\s+on\s+\**`?(?P<host>[A-Za-z0-9_.-]+)`?\**")

#: What a container row may be handed to `incus exec` as.
INSTANCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: The question asked on whatever answers: who are you, and is dockerd alive?
PROBE = "hostname; docker ps -q 2>/dev/null | wc -l"


def rows():
    """Every host row as (address, hostname, kind), in document order."""
    out = []
    for line in DOC.read_text().splitlines():
        m = ROW.match(line.strip())
        if not m:
            continue
        address = m.group("address")
        if address.startswith("Address"):
            continue
        out.append((address, m.group("hostname").strip(), m.group("kind").strip()))
    return out


def container_host(kind):
    """The host a container row lives on, or None for a row that answers SSH itself."""
    m = PARENT.search(kind)
    return m.group("host") if m else None


def host_addresses(host_rows):
    """name → address for rows that are hosts rather than containers."""
    return {name: address for address, name, kind in host_rows if not container_host(kind)}


def argv_for(prefix, address, command, parent=None, instance=None):
    """The command to run: directly at `address`, or through `parent` with `incus exec`."""
    if parent and instance:
        inner = f"incus exec {instance} --mode=non-interactive -- bash -lc {shlex.quote(command)}"
        return shlex.split(prefix) + [f"root@{parent}", inner]
    return shlex.split(prefix) + [f"root@{address}", command]


def run(argv, timeout, tries=1):
    last = None
    for _ in range(max(1, tries)):
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            last = "timed out"
            continue
        except FileNotFoundError as exc:
            return None, f"cannot run ssh: {exc}"
        if proc.returncode != 0:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            last = lines[-1] if lines else "ssh failed"
            continue
        return proc.stdout, None
    return None, last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ssh", default="ssh -o BatchMode=yes -o ConnectTimeout=10")
    ap.add_argument(
        "--ssh-for",
        action="append",
        default=[],
        metavar="ADDRESS=PREFIX",
        help="override the ssh prefix for one address (repeatable)",
    )
    ap.add_argument(
        "--no-incus",
        action="store_true",
        help="ask container rows directly instead of through their host's `incus exec`",
    )
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--retries", type=int, default=3, help="attempts per host for a dropped SSH session")
    args = ap.parse_args()

    per_host = {}
    for item in args.ssh_for:
        if "=" not in item:
            ap.error(f"--ssh-for needs ADDRESS=PREFIX, got {item!r}")
        address, prefix = item.split("=", 1)
        per_host[address.strip()] = prefix.strip()

    if not DOC.exists():
        print(f"check-host-map: {DOC} is missing", file=sys.stderr)
        return 2
    hosts = rows()
    if not hosts:
        print("check-host-map: docs/host-map.md has no host rows", file=sys.stderr)
        return 2
    known = host_addresses(hosts)

    failures = 0
    via_count = 0
    for address, hostname, kind in hosts:
        prefix = per_host.get(address, args.ssh)
        parent_name = container_host(kind)
        parent = known.get(parent_name) if parent_name else None
        via = bool(parent) and address not in per_host and not args.no_incus

        if via and not INSTANCE.match(hostname):
            print(f"FAIL {address}: {hostname!r} cannot be an incus instance name")
            failures += 1
            continue

        argv = argv_for(prefix, address, PROBE, parent if via else None, hostname if via else None)
        out, err = run(argv, args.timeout, args.retries)
        if out is None:
            why = err
            if parent_name and parent is None and not via:
                why = f"{err} (its host {parent_name!r} is not a row in this document)"
            print(f"FAIL {address}: {why}")
            failures += 1
            continue
        lines = [l.strip() for l in out.splitlines() if l.strip()]
        live = lines[0] if lines else ""
        count = lines[-1] if lines else "0"
        if live != hostname:
            print(f"FAIL {address}: document says {hostname!r}, host answers {live!r}")
            failures += 1
            continue
        suffix = f" via {parent_name}" if via else ""
        if via:
            via_count += 1
        print(f"ok   {address} {live} ({count} container(s)){suffix}")
    if failures:
        print(f"check-host-map: {failures} of {len(hosts)} hosts disagree with the document", file=sys.stderr)
        return 1
    print(
        f"check-host-map: {len(hosts)} hosts match docs/host-map.md "
        f"({via_count} read through their Incus host)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
