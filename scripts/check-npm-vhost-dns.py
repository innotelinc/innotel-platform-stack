#!/usr/bin/env python3
"""Fail when NPM publishes a name the estate's DNS cannot answer.

WHY THIS EXISTS
---------------
`app.monarch.innotel.us` was a complete vhost on 2026-11-29: a certificate, a live target,
nginx answering 200 when asked by name — and no DNS record at all. The wildcard
(`*.monarch.innotel.us`) covered its siblings only, so the name worked for anyone who typed
it and existed for nobody who looked it up. One record later it was a door.

Nothing in the suite could see that. `check-edge-vhost-targets.py` reads `set $server` in
the generated files, `check-edge-vhost-pins.py` compares the pinned rows, and
`check-edge-front-door.py` asks who answers a name it was handed — but a name that is *not
in DNS* is on none of those lists, and a vhost nobody can reach is invisible to a check
that starts from the name.

The audit behind this check found the second one the same afternoon: row 185
`grafana.pbx.it.com`, enabled since 2026-09-18, forwarding to a live Grafana, with no
record in `pbx.it.com` either. Two of ~300 names, both found by hand.

WHAT IT CHECKS
--------------
For every **enabled** proxy host and redirection host in NPM, every `domain_names` entry:

  1. RESOLVES — the name has at least one address, IPv4 or IPv6, from the resolver the
     edge uses. A name with no answer in either family is a `dead_name` failure: the row,
     the generated file and the target can all be right while a browser gets NXDOMAIN.

  2. THE RESOLVER ANSWERS — the control name (`innotel.us`) is resolved first. If it does
     not answer, the run is exit 2 and says nothing about the other names: a resolver that
     is down is not three hundred dead doors, and a check that reports them as such is one
     nobody keeps.

A wildcard name (`*.example`) is a note rather than a question: it is not a name a resolver
can answer, it is the pattern that answers other names. A row with no `domain_names` at all
is a warning — an enabled vhost that names nothing serves nothing. Disabled rows are
skipped: a name the estate has switched off is not promised to anyone.

READ-ONLY
---------
It resolves names and prints findings. It changes no record and no row: what a missing name
should point at is a DNS decision (in this estate, the zone's apex), so the repair is a
record somebody writes, not an `--apply`.

Run it on the edge, where NPM's API and the estate resolver are reachable:

    ./scripts/check-npm-vhost-dns.py
    ./scripts/check-npm-vhost-dns.py --api http://192.168.1.71:81
    NPM_ADMIN_EMAIL=… NPM_ADMIN_PASSWORD=… ./scripts/check-npm-vhost-dns.py \\
        --prom /var/lib/node_exporter/textfile/estate-check-npm-vhost-dns.prom

Exit codes: 0 = every enabled name resolves, 1 = at least one does not, 2 = the rows or the
resolver could not be read.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
try:  # the estate's shared telemetry contract, beside this file when it is installed
    from estate_check import Audit, Finding, write_prom  # noqa: E402
    HAVE_TELEMETRY = True
except ImportError:  # a bare copy still has to run: --prom is then simply unavailable
    Audit = Finding = write_prom = None  # type: ignore[assignment]
    HAVE_TELEMETRY = False

#: The `check` label this check publishes under (`estate-checks.yml` alerts on it).
CHECK = "npm_vhost_dns"
DEFAULT_API = "http://192.168.1.71:81"
#: The row kinds whose names a browser has to look up. A stream is a TCP forward on a
#: port, not a name a browser asks for, so it is deliberately not in this list.
KINDS = {
    "proxy_host": "/api/nginx/proxy-hosts",
    "redirection_host": "/api/nginx/redirection-hosts",
}
#: A name that has to answer for the run to mean anything at all. If this does not resolve,
#: the resolver is the finding, not the ~300 names behind it.
CONTROL = "innotel.us"
WILDCARD = "*."


@dataclass(frozen=True)
class Row:
    """One NPM host, reduced to the names it publishes and whether it is on."""

    kind: str
    id: int
    domains: tuple[str, ...]
    enabled: bool = True


class Unreadable(RuntimeError):
    """NPM answered something other than a host list — a check that cannot see rows."""


def _call(url: str, payload: dict | None = None, token: str | None = None,
          timeout: float = 20.0):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode()
        return json.loads(body) if body else None


def token_for(api: str, email: str, secret: str) -> str:
    """An NPM API token, or Unreadable if the credential is missing or refused."""
    if not email or not secret:
        raise Unreadable("NPM_ADMIN_EMAIL/NPM_ADMIN_PASSWORD are not set")
    try:
        reply = _call(api.rstrip("/") + "/api/tokens", {"identity": email, "secret": secret})
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise Unreadable(f"NPM did not issue a token: {error}") from error
    if not isinstance(reply, dict) or not reply.get("token"):
        raise Unreadable("NPM refused the credential")
    return reply["token"]


def rows_from(hosts: list[dict], kind: str) -> list[Row]:
    """The rows of one kind, in the shape the check needs."""
    rows = []
    for host in hosts:
        rows.append(Row(
            kind=kind,
            id=int(host["id"]),
            domains=tuple(host.get("domain_names") or ()),
            enabled=bool(host.get("enabled", True)),
        ))
    return rows


def fetch_rows(api: str, token: str) -> list[Row]:
    """Every proxy host and redirection host, enabled or not (the caller filters)."""
    rows: list[Row] = []
    for kind, path in KINDS.items():
        try:
            hosts = _call(api.rstrip("/") + path, token=token)
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise Unreadable(f"NPM did not list {kind}: {error}") from error
        if not isinstance(hosts, list):
            raise Unreadable(f"NPM returned no {kind} list")
        rows.extend(rows_from(hosts, kind))
    return rows


def normalize(name: str) -> str:
    """A row's name as a resolver sees it: no case, no trailing root dot."""
    return name.strip().rstrip(".").lower()


def _is_address(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


#: The families a browser may reach the name over. Asking only `A` reads a name that
#: publishes only an AAAA as no name at all — a live door reported as a dead one.
FAMILIES = ("A", "AAAA")


def resolve_with_dig(name: str) -> list[str] | None:
    """Addresses of every family from `dig`, or None when it is not installed.

    Asking DNS rather than `getaddrinfo` keeps `/etc/hosts` out of the answer: inside the
    edge container the host's own file answers `proxy.innotel.us` with `127.0.1.1`, which
    would read as a resolved name for a reason no client shares.

    Both families are asked. A name that answers only in AAAA is a door to every IPv6
    client that asks for it, so silence to `A` alone is not yet a finding.
    """
    dig = shutil.which("dig")
    if dig is None:
        return None
    answers: list[str] = []
    for family in FAMILIES:
        try:
            result = subprocess.run(
                [dig, "+short", "+time=3", "+tries=1", family, name],
                capture_output=True, text=True, timeout=8, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        answers.extend(line.strip() for line in result.stdout.splitlines() if line.strip())
    # `+short` prints a CNAME chain's names beside its addresses; only addresses answer this.
    return sorted({answer for answer in answers if _is_address(answer)})


def resolve(name: str) -> list[str]:
    """Every address a browser could get for the name, in a stable order."""
    from_dig = resolve_with_dig(name)
    if from_dig is not None:
        return from_dig
    try:
        infos = socket.getaddrinfo(name, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return []
    return sorted({info[4][0] for info in infos})


def check(rows: list[Row], resolver=resolve, control: str = CONTROL) -> tuple[int, list[dict]]:
    """Resolve every enabled name. Returns (exit code, findings) so a test can read the verdict."""
    if not resolver(control):
        return 2, []

    findings: list[dict] = []
    seen: set[str] = set()
    pending: list[tuple[int, str]] = []
    for row in rows:
        if not row.enabled:
            continue
        if not row.domains:
            findings.append({"check": "nameless", "level": "warn", "kind": row.kind,
                             "id": row.id, "addresses": [], "ok": True})
            continue
        for raw in row.domains:
            name = normalize(raw)
            if not name or name in seen:
                continue
            seen.add(name)
            if name.startswith(WILDCARD):
                findings.append({"check": "wildcard", "level": "note", "kind": row.kind,
                                 "id": row.id, "domain": name, "addresses": [], "ok": True})
                continue
            findings.append({"check": "name", "level": "ok", "kind": row.kind,
                             "id": row.id, "domain": name, "addresses": [], "ok": True})
            pending.append((len(findings) - 1, name))

    if pending:
        # Hundreds of names resolved one after another made this check the slowest
        # one in the suite and eventually left the timer's oneshot hanging. Resolve
        # with a bounded pool while keeping findings in row order.
        from concurrent.futures import ThreadPoolExecutor
        workers = min(16, len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            resolved = list(pool.map(lambda item: resolver(item[1]), pending))
        for (index, _name), addresses in zip(pending, resolved):
            finding = findings[index]
            finding["addresses"] = addresses
            finding["ok"] = bool(addresses)
            finding["level"] = "ok" if addresses else "fail"

    failed = any(finding["level"] == "fail" for finding in findings)
    return (1 if failed else 0), findings


def to_audit(findings: list[dict]) -> "Audit":
    """The same verdict in the shape every scheduled check publishes."""
    audit = Audit()
    for finding in findings:
        if finding["check"] == "wildcard":
            audit.findings.append(Finding(
                code="wildcard", level="note",
                message=f"{finding['domain']} is a wildcard, not a name to resolve"))
        elif finding["check"] == "nameless":
            audit.findings.append(Finding(
                code="nameless", level="warn",
                message=(f"{finding['kind'].replace('_', ' ')} row {finding['id']} is enabled "
                         "and names no host")))
        elif not finding["ok"]:
            audit.findings.append(Finding(
                code="dead_name", level="fail",
                message=(f"{finding['domain']} is an enabled "
                         f"{finding['kind'].replace('_', ' ')} (row {finding['id']}) with no "
                         "address; nobody can look the door up")))
    return audit


def report(findings: list[dict]) -> str:
    lines = []
    for finding in findings:
        if finding["check"] == "name":
            shown = ", ".join(finding["addresses"]) or "no address"
            label = "ok" if finding["ok"] else "FAIL"
            lines.append(f"{label:8} {finding['kind']:16} {finding['id']:>4} "
                         f"{finding['domain']:48} -> {shown}")
        elif finding["check"] == "nameless":
            lines.append(f"{'NAMELESS':8} {finding['kind']:16} {finding['id']:>4} "
                         "enabled row with no domain_names")
        else:
            lines.append(f"{'WILDCARD':8} {finding['kind']:16} {finding['id']:>4} "
                         f"{finding['domain']}")
    names = [finding for finding in findings if finding["check"] == "name"]
    failed = [finding for finding in names if not finding["ok"]]
    lines.append("")
    lines.append(f"{len(names)} name(s): {len(names) - len(failed)} answer, {len(failed)} do not")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when an enabled NPM vhost name does not resolve.")
    parser.add_argument("--api", default=os.environ.get("NPM_API", DEFAULT_API),
                        help=f"NPM's API base (default {DEFAULT_API})")
    parser.add_argument("--control", default=CONTROL,
                        help=f"a name that must resolve before the others are judged "
                             f"(default {CONTROL})")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here")
    args = parser.parse_args(argv)

    try:
        token = token_for(args.api, os.environ.get("NPM_ADMIN_EMAIL", ""),
                          os.environ.get("NPM_ADMIN_PASSWORD", ""))
        rows = fetch_rows(args.api, token)
    except Unreadable as error:
        print(f"check-npm-vhost-dns: {error}", file=sys.stderr)
        return 2

    enabled = sum(1 for row in rows if row.enabled)
    code, findings = check(rows, control=args.control)
    if args.prom:
        if not HAVE_TELEMETRY:
            print("check-npm-vhost-dns: --prom needs estate_check.py beside this file",
                  file=sys.stderr)
        else:
            write_prom(args.prom, CHECK, to_audit(findings) if code != 2 else None, code != 2)

    if code == 2:
        print(f"check-npm-vhost-dns: {args.control} does not resolve, so nothing is known "
              f"about the {enabled} enabled vhost(s) behind it", file=sys.stderr)
        return 2

    print(json.dumps(findings, indent=2) if args.json else report(findings))
    return code


if __name__ == "__main__":
    sys.exit(main())
