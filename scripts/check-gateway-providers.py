#!/usr/bin/env python3
"""Warn when a gateway provider connection's credential has expired.

WHY THIS EXISTS
---------------
The gateway keeps every provider credential in one table, and the estate had no
check that read it. On 2026-12-05, and again on 2026-12-07, Google rejected both
Antigravity refresh tokens (`invalid_grant`, `unrecoverable_refresh_error`); the
SSO door answered, `sso_ping` passed, and the only symptom was a model route
failing for whichever caller happened to use it. Nothing said the credential was
dead, so nothing could page.

`omniroute-selfheal` closes half of this: it disables a connection after two
terminal probes and publishes `innotel_omniroute_connection_quarantined`. But it
only acts on its own quarantines, a connection a person disabled is silent, and a
connection that failed between runs is silent too. The state was readable only in
the dashboard.

WHAT IT READS
-------------
`provider_connections` in the gateway's own SQLite database, **read-only**, through
a one-line node script inside the gateway container — the same table the dashboard
renders. Credentials are never selected, printed or compared: the query returns
status and error fields only, so this check cannot leak a token.

THE RULES
---------
1. An **expired connection that is still in the pool** is a failure: the router may
   pick it and the request cannot succeed. The message names the provider and the
   terminal error, and the remedy is to reconnect or disable it.
2. An **expired connection that is already out of the pool** is a warning. The
   estate is not broken — `omniroute-selfheal` or a person took it out — but a
   credential that needs reconnecting is worth seeing, and the guard against it
   silently returning to the pool is a person. Warning level is deliberate: it is
   published in `innotel_estate_check_warnings` and alerted by
   `EstateCheckWarnings`, without paging for a provider that is already excluded.
3. **Healthy connections are counted, not named**, as a note, so "ok" says how
   many were looked at and an empty pool cannot read as a clean one.
4. **A gateway that cannot be read is exit 2**, never a pass: no docker, a
   container that is not running, an unreadable database, or an empty result.

Usage:
    ./scripts/check-gateway-providers.py
    ./scripts/check-gateway-providers.py --container omniroute
    ./scripts/check-gateway-providers.py --prom ${TEXTFILE_DIR}/estate-check-gateway-providers.prom

Exit codes: 0 = no expired connection is in the pool, 1 = at least one is, 2 = could not run.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # the estate's shared telemetry contract, beside this file when it is installed
    from estate_check import Audit, Finding, write_prom  # noqa: E402
    HAVE_TELEMETRY = True
except ImportError:  # a bare copy still has to run: --prom is then simply unavailable
    Audit = Finding = write_prom = None  # type: ignore[assignment]
    HAVE_TELEMETRY = False

#: The `check` label this check publishes under (`estate-checks.yml` alerts on it).
CHECK = "gateway_providers"

#: The gateway container and the database it keeps its provider state in.
CONTAINER = "omniroute"
DATABASE = "/app/data/storage.sqlite"
MODULE = "/app/node_modules/better-sqlite3"

#: Statuses and error fields that mean the credential itself is gone, not that a
#: request happened to fail. A transient 429 or a provider outage is not this check.
EXPIRED_STATUSES = {"expired", "invalid"}
TERMINAL_CODES = {"invalid_grant", "invalid_client", "unauthorized_client", "access_denied"}
TERMINAL_TYPES = {"unrecoverable_refresh_error"}

#: Status and error columns only; no token, secret or API key is selected.
SQL = (
    "SELECT provider, name, is_active, test_status, error_code, last_error_type "
    "FROM provider_connections ORDER BY provider, name"
)


class Unreadable(Exception):
    """The gateway's provider state could not be read — which is not a clean result."""


def read_connections(container: str = CONTAINER, runner=subprocess.run) -> list[dict]:
    """Every provider connection's status, read-only from the gateway's database.

    Run through `docker exec`, so the check needs no dashboard login and no credential
    of its own. `runner` is injectable for the tests.
    """
    script = (
        f"const D = require({json.dumps(MODULE)});"
        f"const db = new D({json.dumps(DATABASE)}, {{readonly: true}});"
        f"const rows = db.prepare({json.dumps(SQL)}).all();"
        "process.stdout.write(JSON.stringify(rows));"
        "db.close();"
    )
    command = ["docker", "exec", container, "node", "-e", script]
    try:
        done = runner(command, capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unreadable(f"docker exec {container} node: {error}") from error
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise Unreadable(
            f"docker exec {container} node: "
            f"{detail[0] if detail else 'exited ' + str(done.returncode)}")
    try:
        rows = json.loads(done.stdout or "[]")
    except json.JSONDecodeError as error:
        raise Unreadable(f"{container} returned provider state that is not JSON: {error}") from error
    if not isinstance(rows, list):
        raise Unreadable(f"{container} returned {type(rows).__name__}, not a list of connections")
    return rows


def expiry(row: dict) -> str:
    """Why this connection's credential is expired, or an empty string when it is not."""
    status = str(row.get("test_status") or "").strip().lower()
    code = str(row.get("error_code") or "").strip().lower()
    kind = str(row.get("last_error_type") or "").strip().lower()
    if status in EXPIRED_STATUSES or code in TERMINAL_CODES or kind in TERMINAL_TYPES:
        return (f"test_status={status or 'unknown'}, error_code={code or 'none'}, "
                f"last_error_type={kind or 'none'}")
    return ""


def label(row: dict) -> str:
    """The connection as a person names it, without an address repeated twice."""
    provider = str(row.get("provider") or "unknown")
    name = str(row.get("name") or "").strip()
    return f"{provider}/{name}" if name and name != provider else provider


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the gateway's provider connections for expired credentials.")
    parser.add_argument("--container", default=CONTAINER,
                        help="gateway container (default %(default)s)")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here")
    args = parser.parse_args(argv)

    audit = Audit() if HAVE_TELEMETRY else None

    def fail(code: str, message: str) -> None:
        if audit is not None:
            audit.findings.append(Finding(code=code, level="fail", message=message))

    def warn(code: str, message: str) -> None:
        if audit is not None:
            audit.findings.append(Finding(code=code, level="warn", message=message))

    def note(code: str, message: str) -> None:
        if audit is not None:
            audit.findings.append(Finding(code=code, level="note", message=message))

    def publish(ran_ok: bool) -> None:
        if args.prom and HAVE_TELEMETRY:
            write_prom(args.prom, CHECK, audit, ran_ok)
        elif args.prom:
            print("check-gateway-providers: --prom needs estate_check.py beside this file",
                  file=sys.stderr)

    try:
        rows = read_connections(args.container)
    except Unreadable as error:
        print(f"FAIL  {'provider state':24} {error}", file=sys.stderr)
        if audit is not None:
            audit.findings.append(Finding(code="unreadable", level="fail", message=str(error)))
        publish(False)
        return 2

    if not rows:
        message = (f"{args.container} returned no provider connections at all — a gateway "
                   "with an empty pool cannot route")
        print(f"FAIL  {'provider pool':24} {message}", file=sys.stderr)
        fail("empty_pool", message)
        publish(True)
        return 1

    failures: list[str] = []
    warnings: list[str] = []
    healthy = 0
    for row in rows:
        reason = expiry(row)
        if not reason:
            healthy += 1
            continue
        active = bool(row.get("is_active"))
        who = label(row)
        if active:
            message = (f"{who} is in the pool with an expired credential ({reason}); the "
                       "router may select it and the request cannot succeed — reconnect "
                       "it in the dashboard or disable the connection")
            failures.append(message)
            fail(f"expired_active:{who}", message)
            print(f"FAIL  {who:24} expired and still in the pool")
        else:
            message = (f"{who} has an expired credential ({reason}) and is already out of "
                       "the pool; reconnect it when the account is available")
            warnings.append(message)
            warn(f"expired_inactive:{who}", message)
            print(f"WARN  {who:24} expired, out of the pool")

    note("healthy", f"{healthy} of {len(rows)} provider connection(s) healthy")

    print(f"PASS  {'provider pool':24} {len(rows)} connection(s), {healthy} healthy, "
          f"{len(failures)} expired in the pool, {len(warnings)} expired outside it")

    for message in failures:
        print(f"      {message}")
    print()
    if failures:
        print(f"{len(failures)} expired connection(s) are still in the pool")
    elif warnings:
        print(f"no expired connection is in the pool ({len(warnings)} await reconnecting)")
    else:
        print("every provider connection's credential is usable")
    publish(True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
