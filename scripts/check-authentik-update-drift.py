#!/usr/bin/env python3
"""Fail when the authentik rollback files on i2 are not the repository's copies.

WHY THIS EXISTS
---------------
`scripts/authentik-update.sh` is the updater that runs on i2 as
`/usr/local/sbin/authentik-update`, and `scripts/ROLLBACK.md` is the runbook that sits beside
the dumps it writes. Both were put under version control on 2026-12-12; before that they lived
only on the host, and the host was the source. Version control alone fixes nothing — the copy
that runs is still the one on the host, so the next hand edit there (a fix during a failed
upgrade, a path changed over ssh, a comment added while reading the log) leaves the repository
describing a file that is not the one in use, and nothing says so.

The estate already compares its own material both ways: `check-installed-checks.py` for the
checks installed on the edge, `check-unit-drift.py` for the units in `systemd/` that a host
carries. The authentik rollback files are the one piece outside both — not a unit, and not
installed on the edge — so they get the same comparison here.

WHAT IT COMPARES
----------------
Every pair in `INSTALLED`, the host's path against the file in this repository that should be
its source, by sha256 in one ssh per host:

    /usr/local/sbin/authentik-update              <- scripts/authentik-update.sh
    /var/lib/authentik-update/backups/ROLLBACK.md <- scripts/ROLLBACK.md

A file whose bytes differ is a failure, and the finding carries both short digests, so the
person reading the journal can tell an installed copy from an edited one without logging in.
A file the host does not carry is a failure too, and not a note: the rollback material is
what an upgrade that half-succeeded is undone with, so its absence on i2 is exactly the
moment nobody wants to discover it. `*.bak*` copies beside these files are left out on
purpose — the host keeps the copy it replaced, and that is a record, not drift.

A revision that carries neither file is exit 2 rather than a pass: with nothing to compare
against, a green run would be the silence this check exists to remove. The ref is fetched
first, best effort, because `origin/main` in a checkout is only as fresh as its last fetch and
a ref one commit behind reports the file that just landed as drift. A fetch that fails (no
network) is not an error here.

WHY IT REACHES ANOTHER HOST
---------------------------
Only the edge's node_exporter is scraped, so a textfile written on i2 would be read by
nobody: the comparison runs where the series is published and reads i2 over `ssh`, key-only
and `BatchMode=yes`, so an unreachable host fails instead of hanging on a prompt. A host that
cannot be read is a finding of its own — never a pass.

Usage:
    ./scripts/check-authentik-update-drift.py
    ./scripts/check-authentik-update-drift.py --host i2=192.168.1.52
    ./scripts/check-authentik-update-drift.py --ref HEAD
    ./scripts/check-authentik-update-drift.py --prom /var/lib/node_exporter/textfile/estate-check-authentik-update-drift.prom

Exit codes: 0 = every installed file is the revision's copy, 1 = a difference or a missing
file, 2 = could not compare at all: never a pass.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from estate_check import Audit, Finding, write_prom  # noqa: E402

    HAVE_TELEMETRY = True
except ImportError:  # the check still runs without the textfile beside it
    HAVE_TELEMETRY = False

CHECK = "authentik_update_drift"

#: Host path -> the file in this repository that should be its source.
INSTALLED: tuple[tuple[str, str], ...] = (
    ("/usr/local/sbin/authentik-update", "scripts/authentik-update.sh"),
    ("/var/lib/authentik-update/backups/ROLLBACK.md", "scripts/ROLLBACK.md"),
)
#: The host the rollback material lives on. `auth` runs authentik, and its backups are here.
DEFAULT_HOSTS: tuple[tuple[str, str], ...] = (("i2", "192.168.1.52"),)
#: A checkout of this repository. Sparse is fine: `git show` reads the object, not the disk.
DEFAULT_REPO = Path("/usr/src/projects/complete/ips")
DEFAULT_REF = "origin/main"
#: How long to wait for a host to answer, and for the whole of its listing.
SSH_TIMEOUT = 8
LIST_TIMEOUT = 60


class Unreadable(RuntimeError):
    """The comparison could not be made, which is not the same thing as it passing."""


@dataclass
class Mismatch:
    """One installed file that is not the revision's copy, or is not on the host at all."""

    path: str
    revision_digest: str
    installed_digest: str = ""
    #: Empty for the default host, the `--host` name otherwise.
    host: str = ""
    #: "drifted" (both sides exist and differ) or "missing" (the host has no such file).
    kind: str = "drifted"

    @property
    def label(self) -> str:
        return f"{self.host}:{self.path}" if self.host else self.path


def digest(data: bytes) -> str:
    """A short digest, for a finding a person has to be able to read."""
    return hashlib.sha256(data).hexdigest()[:12]


def parse_hosts(specs: list[str]) -> list[tuple[str, str]]:
    """`name=address` pairs; a bare address is its own name."""
    hosts: list[tuple[str, str]] = []
    for spec in specs:
        if not spec:
            raise Unreadable("--host needs name=address or an address")
        name, _, address = spec.partition("=")
        hosts.append((name, address or name))
    return hosts


def refresh(repo: Path, ref: str) -> None:
    """Bring `origin/<branch>` up to date, so a stale ref is not read as drift.

    Silent by design: this runs from a timer, and a fetch that fails must not turn a sound
    host into a failed check.
    """
    if not ref.startswith("origin/"):
        return  # a local revision is already whatever it is
    branch = ref.split("/", 1)[1]
    try:
        subprocess.run(["git", "-C", str(repo), "fetch", "--quiet", "--prune",
                        "origin", branch], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass


def git_reader(repo: Path, ref: str):
    """A function from a path in the repository to its bytes at `ref`, or None if absent."""

    def read(path: str) -> bytes | None:
        got = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{path}"],
                             capture_output=True)
        return got.stdout if got.returncode == 0 else None

    return read


def installed_digests(host: str, address: str, paths: list[str]) -> dict[str, str]:
    """The host's digests for the named files, in one ssh.

    One call per host rather than one per file: the listing is a shell loop and the answer is
    small enough to compare here. A file the host does not carry is simply absent from the
    answer, which is how "missing" is told apart from "different". The trailing `true` keeps a
    host that carries neither file from reading as a host that could not be read.
    """
    quoted = " ".join(shlex.quote(path) for path in paths)
    listing = f'for f in {quoted}; do [ -f "$f" ] && sha256sum "$f"; done; true'
    try:
        done = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={SSH_TIMEOUT}",
             f"root@{address}", listing],
            capture_output=True, text=True, timeout=LIST_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unreadable(f"{host} ({address}): {error}") from error
    if done.returncode != 0:
        raise Unreadable(f"{host} ({address}): "
                         f"{done.stderr.strip() or f'exit {done.returncode}'}")
    found: dict[str, str] = {}
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2 or len(parts[0]) != 64:
            continue  # not a `sha256sum` line
        found[parts[1].lstrip("*")] = parts[0][:12]
    return found


def compare(host: str, installed: dict[str, str], read) -> tuple[list[Mismatch], int]:
    """Which of the revision's files this host carries, and which of those differ.

    The second number is how many were compared, and it is published in the finding: a check
    that says `ok` after comparing nothing is the silence this exists to remove.
    """
    found: list[Mismatch] = []
    compared = 0
    for path, locus in INSTALLED:
        want = read(locus)
        if want is None:
            raise Unreadable(f"the revision carries no {locus}: nothing to compare {path} with")
        compared += 1
        revision = digest(want)
        have = installed.get(path)
        if have is None:
            found.append(Mismatch(path, revision, "", host, kind="missing"))
        elif have != revision:
            found.append(Mismatch(path, revision, have, host))
    return found, compared


def audit(mismatches: list[Mismatch], compared: int, unreachable: list[str],
          where: str = "") -> "Audit":
    """The findings every scheduled check publishes."""
    out = Audit()
    for mismatch in mismatches:
        if mismatch.kind == "missing":
            out.findings.append(Finding(
                "missing", "fail",
                f"{mismatch.label} is not on the host, and {mismatch.revision_digest} is the "
                "revision's copy: the rollback material is not where an upgrade that went "
                "wrong would look for it"))
            continue
        out.findings.append(Finding(
            "drifted", "fail",
            f"{mismatch.label} is installed as {mismatch.installed_digest} and the revision's "
            f"copy is {mismatch.revision_digest}: what runs is not what main says"))
    for reason in unreachable:
        out.findings.append(Finding(
            "unreachable", "fail",
            f"{reason}: the rollback files there were not compared with anything"))
    if not mismatches and not unreachable:
        out.findings.append(Finding(
            "files_match", "note",
            f"all {compared} file(s) on {where or 'the host'} are the revision's own copies"))
    return out


def report(mismatches: list[Mismatch], compared: int, unreachable: list[str],
           ref: str, where: str = "") -> str:
    """The same verdict for a person reading the journal."""
    lines: list[str] = []
    for mismatch in mismatches:
        if mismatch.kind == "missing":
            lines.append(f"{'MISSING':8} {mismatch.label:52} no file on the host, "
                         f"revision {mismatch.revision_digest}")
            continue
        lines.append(f"{'DRIFT':8} {mismatch.label:52} installed {mismatch.installed_digest:12} "
                     f"revision {mismatch.revision_digest}")
    for reason in unreachable:
        lines.append(f"{'UNREAD':8} {reason}")
    if not mismatches and not unreachable:
        lines.append(f"{'OK':8} {compared} file(s) on {where or 'the host'} match {ref}")
    lines.append("")
    lines.append(f"{len(mismatches)} finding(s) of {compared} file(s) compared "
                 f"({where or 'the host'}) against {ref}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when the authentik rollback files on i2 are not the repository's "
                    "copies.")
    parser.add_argument("--host", action="append", default=[], metavar="NAME=ADDRESS",
                        help="a host to read (repeatable; default i2=192.168.1.52)")
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO,
                        help="a checkout to read the revision from (default %(default)s)")
    parser.add_argument("--ref", default=DEFAULT_REF,
                        help="the revision to hold the host to (default %(default)s)")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    refresh(args.repo, args.ref)
    try:
        hosts = parse_hosts(args.host) if args.host else list(DEFAULT_HOSTS)
    except Unreadable as error:
        print(f"check-authentik-update-drift: {error}", file=sys.stderr)
        if args.prom and HAVE_TELEMETRY:
            write_prom(args.prom, CHECK, None, False)
        return 2

    read = git_reader(args.repo, args.ref)
    for path, locus in INSTALLED:
        if read(locus) is None:
            print(f"check-authentik-update-drift: {args.repo} carries no {locus} at "
                  f"{args.ref}: nothing to compare {path} with", file=sys.stderr)
            if args.prom and HAVE_TELEMETRY:
                write_prom(args.prom, CHECK, None, False)
            return 2

    mismatches: list[Mismatch] = []
    unreachable: list[str] = []
    compared = 0
    for name, address in hosts:
        try:
            listing = installed_digests(name, address, [path for path, _ in INSTALLED])
            found, count = compare(name, listing, read)
        except Unreadable as error:
            unreachable.append(str(error))
            continue
        mismatches.extend(found)
        compared += count

    where = ", ".join(name for name, _ in hosts)
    result = audit(mismatches, compared, unreachable, where)
    if args.prom:
        if not HAVE_TELEMETRY:
            print("check-authentik-update-drift: --prom needs estate_check.py beside this file",
                  file=sys.stderr)
        else:
            write_prom(args.prom, CHECK, result, True)

    if args.json:
        print(json.dumps([{"code": f.code, "level": f.level, "message": f.message}
                          for f in result.findings], indent=2))
    else:
        print(report(mismatches, compared, unreachable, args.ref, where))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
