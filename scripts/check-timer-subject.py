#!/usr/bin/env python3
"""Fail when a timer is installed where the thing it acts on no longer lives.

WHY THIS EXISTS
---------------
A timer is the quietest thing the estate installs. It has no door to probe and no
address to answer, so when the thing it acts on moves, the timer stays and every
other check keeps passing: the schedule still fires, systemd records a failed
oneshot, and the only witness is a journal line the next run overwrites.

That is not hypothetical. `media-db-backup.timer` was left on `i2` after `monarch`
moved to `i5`, so every night it ran `incus exec monarch` against a host that no
longer had the instance. `totp-guard.timer` was left on `i3` after `auth` moved to
`i2`: its script was still on `i3`, so nothing about the installed files looked
wrong, while the instance the guard is about was two hosts away. Both were found by
hand; neither could page.

WHAT IT READS
-------------
On every host it lists the **enabled** timers whose unit file lives under
`/etc/systemd/system` — that is, the timers the estate installed, not the vendor's
(`apt-daily`, `fstrim`, `ua-timer`) — and then reads each timer's service through
`systemctl cat`, which merges the vendor unit with every drop-in, so the command
inspected is the one systemd will actually run.

For every service it checks the subject:

* the program `ExecStart` runs must exist on that host (`test -x`). A shell is a
  wrapper, not a subject, so `/bin/sh -c '…'` is read through instead.
* an `incus exec|start|stop|restart|info <instance>` in the command must name an
  instance present on that host. A remote name (`i4:proxy`) must be reachable from
  there, which is the same thing the timer needs.
* an `http(s)://host:port` in the command must answer at that port from that host, and
  a URL with no port takes its scheme's default. An endpoint is a subject like any
  other: a warm-up that posts to a listener whose container has moved fails every
  night against a socket nothing is holding.
* `WorkingDirectory=` must be a directory on that host.
* a service unit that is not installed at all is a finding in its own right: the
  timer fires and fails every time.

DECLARED SUBJECTS
-----------------
Some timers act on something their command line does not name. `totp-guard` reads
Authentik through the check's state on another host, and its subject is the `auth`
instance; the script it runs lives on every host, so a program check alone cannot
see that the timer was left behind. `DECLARED` carries those cases, keyed by timer
and checked wherever that timer is enabled. It is additive — the command line is
still read — and it is deliberately small: a fact that a unit already states does
not belong here.

WHAT IT DOES NOT SEE
--------------------
A subject the unit never mentions. A URL in `ExecStart` is read, but an address, port
or instance that lives inside the script is not — the unit says nothing about it, so
the timer that probes `192.168.1.53:8443` or runs `incus exec coolify` carries that
fact only in the shell file it starts. `DECLARED` is where those go, and an undeclared
one stays invisible here: the check can only see what a unit, or a declaration, says.

HOSTS
-----
`i1`–`i5`, read over ssh with the checks' key. A host that cannot be read is exit 2,
never a pass: a powered-off host is exactly where a stale timer survives.

Usage:
    ./scripts/check-timer-subject.py
    ./scripts/check-timer-subject.py --hosts i1=root@192.168.1.51 --prom /tmp/x.prom
    SSHPASS='…' ./scripts/check-timer-subject.py

Exit codes: 0 = every enabled estate timer has its subject on its host, 1 = one does
not, 2 = a host could not be read (never silently a pass).
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from estate_check import Audit, Finding, read_host, ssh, write_prom  # noqa: E402

CHECK = "timer_subject"

HOSTS: dict[str, str] = {
    "i1": "root@192.168.1.51",
    "i2": "root@192.168.1.52",
    "i3": "root@192.168.1.53",
    "i4": "root@192.168.1.54",
    "i5": "root@192.168.1.55",
}

#: timer -> subjects its unit does not name. Keep this short: a fact the unit states
#: is read from the unit, and a copy here would go stale beside it.
DECLARED: dict[str, tuple[tuple[str, str], ...]] = {
    # The guard asks Authentik — the `auth` instance — whether a person has TOTP
    # enrolled; the script is installed on both watchers, so only the instance says
    # which host can run it.
    "totp-guard.timer": (("instance", "auth"),),
    # The dead-man switch for i3. Its own script carries `I3_HOST`/`I3_PORT`, and the
    # unit carries neither: ICMP plus a TCP connect to the host's Incus API.
    "i3-alive.timer": (("net", "192.168.1.53:8443"),),
    # `coolify-watch` polls the control plane's health endpoint, whose URL is a default
    # inside the script. Nothing in the unit says the panel is what it watches.
    "coolify-watch.timer": (("net", "deploy.innotel.us:443"),),
    # `telno-watch` opens 7443/tcp itself before it asks the healthz endpoint, and a
    # proxy that is not listening there is the failure it exists to report.
    "telno-watch.timer": (("net", "127.0.0.1:7443"),),
    # Both health checks read a database inside an instance through `incus exec`; the
    # unit names the script, and the instance is only in the script's first line.
    "coolify-server-health.timer": (("instance", "coolify"),),
    "signara-schema-health.timer": (("instance", "signara"),),
    # The panel's nginx auth fix is provisioning for `coolify`: on a host without that
    # instance this timer ran every ten minutes and returned in silence.
    "coolify-authfix-provision.timer": (("instance", "coolify"),),
}

#: Executables that are wrappers rather than subjects; their payload is read instead.
SHELLS = {
    "/bin/sh",
    "/usr/bin/sh",
    "/bin/bash",
    "/usr/bin/bash",
    "/bin/dash",
    "/usr/bin/dash",
}

#: One `systemctl` read per host. Only timers the estate installed under
#: `/etc/systemd/system` are reported; `FragmentPath` is what tells them from a vendor
#: timer, because an enabled vendor timer is symlinked from `/usr/lib/systemd/system`.
PROBE = r"""
set -u
systemctl list-unit-files --type=timer --state=enabled --no-legend 2>/dev/null |
while read -r timer _; do
  [ -n "$timer" ] || continue
  fragment=$(systemctl show "$timer" -p FragmentPath --value 2>/dev/null)
  case "$fragment" in /etc/systemd/system/*) ;; *) continue ;; esac
  unit=$(systemctl show "$timer" -p Unit --value 2>/dev/null)
  [ -n "$unit" ] || unit="${timer%.timer}.service"
  printf 'TIMER\t%s\t%s\n' "$timer" "$unit"
  if ! systemctl cat "$unit" >/dev/null 2>&1; then
    printf 'UNIT-MISSING\t%s\n' "$unit"
    continue
  fi
  systemctl cat "$unit" 2>/dev/null |
    sed -n 's/^\(ExecStart\|WorkingDirectory\)=\(.*\)$/\1\t\2/p'
done
"""

#: `incus exec proxy --mode=non-interactive -- bash`, `incus info i4:proxy`,
#: `incus start auth`. The instance is the first token after the verb that is not a
#: flag, so a bare `--` is skipped and a remote name keeps its `remote:` prefix.
INCUS = re.compile(
    r"\bincus\s+(?:exec|start|stop|restart|info|delete)\s+"
    r"(?:--?\S*\s+)*([A-Za-z0-9][\w.-]*(?::[\w.-]+)?)"
)

#: An endpoint the command calls: `https://deploy.innotel.us/api/v1/health`,
#: `http://127.0.0.1:4123/v1/audio/speech`. The scheme decides the default port when
#: none is written.
URL = re.compile(r"\b(https?)://([A-Za-z0-9][\w.-]*)(?::(\d+))?", re.IGNORECASE)


@dataclass
class TimerUnit:
    """One enabled timer and the service it fires, as its host reports them."""

    host: str
    timer: str
    service: str
    #: Every `ExecStart=` the merged unit carries.
    execs: list[str] = field(default_factory=list)
    working_dir: str = ""
    #: The service unit is not installed on this host at all.
    missing_service: bool = False


def parse_probe(host: str, text: str) -> list[TimerUnit]:
    """Turn `PROBE`'s tab-separated lines into timers. Pure, so the format is tested."""
    units: list[TimerUnit] = []
    current: TimerUnit | None = None
    for raw in text.splitlines():
        field_name, separator, rest = raw.partition("\t")
        if not separator:
            continue
        if field_name == "TIMER":
            timer, _, service = rest.partition("\t")
            current = TimerUnit(host=host, timer=timer.strip(), service=service.strip())
            units.append(current)
        elif current is None:
            continue
        elif field_name == "UNIT-MISSING":
            current.missing_service = True
        elif field_name == "ExecStart":
            current.execs.append(rest.strip())
        elif field_name == "WorkingDirectory":
            current.working_dir = rest.strip()
    return units


def parse_presence(text: str) -> dict[tuple[str, str], bool]:
    """`SUBJECT <kind> <value> <exit code>` lines -> (kind, value) -> exists."""
    seen: dict[tuple[str, str], bool] = {}
    for raw in text.splitlines():
        field_name, separator, rest = raw.partition("\t")
        if not separator or field_name != "SUBJECT":
            continue
        kind, _, rest = rest.partition("\t")
        value, _, code = rest.rpartition("\t")
        if kind and value:
            seen[(kind, value)] = code.strip() == "0"
    return seen


def incus_instances(command: str) -> list[str]:
    """Every instance an `incus` verb in `command` names, in order."""
    return [match.group(1) for match in INCUS.finditer(command)]


def web_addresses(command: str) -> list[tuple[str, int]]:
    """Every `http(s)://host[:port]` in `command`, as (host, port) with the default.

    A port outside 1-65535 is not an address anything can answer on, so it is dropped
    rather than turned into a subject that can only fail.
    """
    found: list[tuple[str, int]] = []
    for match in URL.finditer(command):
        scheme, address, port = match.group(1).lower(), match.group(2), match.group(3)
        number = int(port) if port else (443 if scheme == "https" else 80)
        if 0 < number < 65536:
            found.append((address, number))
    return found


def subjects(unit: TimerUnit) -> list[tuple[str, str]]:
    """The things whose absence means this timer no longer belongs on its host."""
    found: list[tuple[str, str]] = []

    def add(kind: str, value: str) -> None:
        item = (kind, value)
        if value and item not in found:
            found.append(item)

    for kind, value in DECLARED.get(unit.timer, ()):
        add(kind, value)

    for command in unit.execs:
        line = command.strip()
        while line.startswith("-"):
            line = line[1:].lstrip()
        words = line.split()
        program = words[0] if words else ""
        if program.startswith("/") and program not in SHELLS:
            add("program", program)
        for instance in incus_instances(line):
            add("instance", instance)
        for address, port in web_addresses(line):
            add("net", f"{address}:{port}")

    if unit.working_dir.startswith("/"):
        add("workdir", unit.working_dir)

    return found


def presence_probe(wanted: list[tuple[str, str]]) -> str:
    """A script that answers, per subject, whether it is there on **this** host.

    It prints the exit status of the test rather than a word, so a missing `incus`
    binary (exit 127) is `absent` too — the timer could not reach its subject either.
    """
    lines = ["set -u"]
    for kind, value in wanted:
        quoted = shlex.quote(value)
        if kind == "program":
            test = f"test -x {quoted}"
        elif kind == "workdir":
            test = f"test -d {quoted}"
        elif kind == "net":
            # The connect the timer's own probe makes, with a bound so a filtered port
            # costs five seconds rather than the whole run.
            address, _, port = value.rpartition(":")
            connect = shlex.quote(f"exec 3<>/dev/tcp/{address}/{port}")
            test = f"timeout 5 bash -c {connect} 2>/dev/null"
        else:
            test = f"incus info {quoted} >/dev/null 2>&1"
        lines.append(
            f"{test}; printf 'SUBJECT\\t{kind}\\t%s\\t%s\\n' {quoted} \"$?\""
        )
    return "\n".join(lines) + "\n"


def audit(
    timers: list[TimerUnit],
    present: dict[tuple[str, str, str], bool],
) -> Audit:
    """The rules, over data the caller already has. Pure, so the rules are the test."""
    out = Audit()
    for unit in timers:
        where = f"{unit.host} {unit.timer}"
        if unit.missing_service:
            out.findings.append(
                Finding(
                    "timer_without_service",
                    "fail",
                    f"{where}: fires {unit.service}, which is not installed on this "
                    f"host — the timer can only fail, on a schedule",
                )
            )
            continue
        for kind, value in subjects(unit):
            known = present.get((unit.host, kind, value))
            if known is None:
                out.findings.append(
                    Finding(
                        "timer_subject_unreadable",
                        "fail",
                        f"{where}: could not test whether the {kind} {value} is on "
                        f"{unit.host}, so the timer is not known to be sound",
                    )
                )
                continue
            if known:
                continue
            if kind == "program":
                message = (
                    f"{where}: runs {value}, which is not on this host — the timer "
                    f"fires and fails every time"
                )
                code = "timer_program_missing"
            elif kind == "instance":
                message = (
                    f"{where}: acts on instance {value}, which is not on this host — "
                    f"the subject moved and the timer stayed"
                )
                code = "timer_instance_missing"
            elif kind == "net":
                message = (
                    f"{where}: calls {value}, which does not answer from this host — "
                    f"the endpoint moved and the timer stayed"
                )
                code = "timer_network_unreachable"
            else:
                message = (
                    f"{where}: runs in {value}, which is not a directory on this host"
                )
                code = "timer_working_dir_missing"
            out.findings.append(Finding(code, "fail", message))
    return out


def gather(
    hosts: dict[str, str], runner=ssh
) -> tuple[list[TimerUnit], dict[tuple[str, str, str], bool]]:
    """Read every host's timers, then test each subject where its timer lives."""
    timers: list[TimerUnit] = []
    present: dict[tuple[str, str, str], bool] = {}
    for host, target in hosts.items():
        host_timers = parse_probe(host, read_host(host, target, PROBE, runner))
        timers.extend(host_timers)
        wanted = sorted({item for unit in host_timers for item in subjects(unit)})
        if not wanted:
            continue
        answers = read_host(host, target, presence_probe(wanted), runner)
        for (kind, value), exists in parse_presence(answers).items():
            present[(host, kind, value)] = exists
    return timers, present


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--hosts", help="name=target pairs, comma separated (default: the estate's)")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here for the alerts")
    args = parser.parse_args(argv)

    hosts = dict(HOSTS)
    if args.hosts:
        hosts = {}
        for pair in args.hosts.split(","):
            name, _, target = pair.partition("=")
            if name.strip():
                hosts[name.strip()] = target.strip() or name.strip()

    def emit(result: Audit | None, ran: bool) -> None:
        if not args.prom:
            return
        try:
            write_prom(args.prom, CHECK, result, ran)
        except OSError as error:
            print(f"check-timer-subject: could not write {args.prom}: {error}", file=sys.stderr)

    if shutil.which("ssh") is None:
        print("check-timer-subject: no ssh on PATH", file=sys.stderr)
        emit(None, ran=False)
        return 2

    try:
        timers, present = gather(hosts)
    except Exception as error:  # noqa: BLE001 — any unreadable host is exit 2
        print(f"check-timer-subject: could not read a host: {error}", file=sys.stderr)
        if not (os.environ.get("SSHPASS") and shutil.which("sshpass")):
            print(
                "check-timer-subject: reads hosts with key-based `ssh`; where the estate "
                "uses passwords instead, set SSHPASS and install sshpass",
                file=sys.stderr,
            )
        emit(None, ran=False)
        return 2

    result = audit(timers, present)
    emit(result, ran=True)
    for level in ("fail", "warn", "note"):
        for finding in [f for f in result.findings if f.level == level]:
            print(f"{level.upper():4} {finding.message}")
    count = len({(unit.host, unit.timer) for unit in timers})
    print(
        f"\ncheck-timer-subject: {len(result.failures)} failure(s), "
        f"{len(result.warnings)} warning(s) — {count} enabled estate timer(s) on "
        f"{len(hosts)} host(s)"
    )
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
