#!/usr/bin/env python3
"""Shared support for the estate's host-level checks.

The Python counterpart of `stack-lib.sh`: the pieces every scheduled check needs —
reaching an incus host over ssh, the findings shape, and the Prometheus textfile the
alerts read. It is here so a new check is a check, rather than a fourth copy of the
same telemetry contract.

**Every check publishes the same metric family**, one series per check, with the
`check` label naming it. That is what lets one alert rule cover all of them and still
say which check fired:

    innotel_estate_check_last_status{check="…"}              1 ran and found nothing, 0 otherwise
    innotel_estate_check_last_run_timestamp{check="…"}       unix seconds, every run
    innotel_estate_check_last_success_timestamp{check="…"}   advanced only on a clean run
    innotel_estate_check_failures{check="…"}                 things that do not hold
    innotel_estate_check_warnings{check="…"}                 things worth a look
    innotel_estate_check_notes{check="…"}                    stated, not failures (see below)
    innotel_estate_check_note{check="…",code="…",detail="…"}   one series per note, so it can be read

A **note** is a finding the check makes and does not fail on — an address that is parked
on purpose, a mail alias that is a CNAME instead of a mail domain, a vhost target the
estate declares is asleep. They were the one part of a run that reached the terminal and
nowhere else, so the dashboard could say "0 failures" without saying *what was noticed*,
and the `DEV-OFF`/`alias`/`parked` cases read as silence. Each note is published as its
own series with its code and its message, because a count alone is not something anybody
can act on; `detail` carries the message with quotes and backslashes escaped for the
textfile format. Cardinality is bounded by the notes a check actually writes (single
digits), which is why a label is a fair place for the text.

`last_status` is 1 only when the check ran AND found nothing, so a check that could
not reach a host reads as a failure rather than as silence — the 2026-10-01 outage
stayed invisible because nothing reported.

Exit codes are the estate's: 0 = clean, 1 = at least one failure, 2 = the check could
not run (an unreachable host is never silently a pass).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field

METRIC = "innotel_estate_check"


@dataclass
class Finding:
    code: str
    level: str  # "fail" | "warn" | "note"
    message: str


@dataclass
class Audit:
    findings: list[Finding] = field(default_factory=list)

    @property
    def failures(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "fail"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "warn"]

    @property
    def notes(self) -> list[Finding]:
        """Stated findings: true, worth reading, not a failure."""
        return [f for f in self.findings if f.level == "note"]

    @property
    def ok(self) -> bool:
        return not self.failures


# --------------------------------------------------------------------------------------
# Reaching a host
# --------------------------------------------------------------------------------------


def ssh_prefix() -> list[str]:
    """How to reach a host here.

    Key-based SSH is the clean case and the default (`BatchMode=yes`, so an unreachable
    host fails instead of hanging on a prompt). Where the estate reaches a host with a
    password, `sshpass` is used with `SSHPASS` from the environment — the same way every
    other script here talks to a host. `BatchMode=yes` is dropped in that case because it
    disables password auth outright, which would make a check exit 2 forever.
    """
    if os.environ.get("SSHPASS") and shutil.which("sshpass"):
        return ["sshpass", "-e", "ssh", "-o", "StrictHostKeyChecking=no"]
    return ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no"]


def ssh(host: str, command: str, timeout: int = 25) -> str:
    return subprocess.run(
        [*ssh_prefix(), "-o", f"ConnectTimeout={timeout}", host, command],
        capture_output=True,
        text=True,
        timeout=timeout + 15,
        check=True,
    ).stdout


class HostUnreadable(RuntimeError):
    """A host a check reads could not be reached over ssh — and which one, and why.

    The checks run on the Cerulean edge and reach every host with **key-only** ssh. A
    host is readable only when *both* host-side things are true: the check's public key
    is in that host's `authorized_keys`, and the host is named in the edge's
    `/root/.ssh/config`. When `i4` joined the estate on 2026-10-02 it had neither, and
    the only symptom was a check that could not run — which reads as an estate outage
    rather than as a missing key, and took a hand-run to tell apart from a powered-off
    host. Carrying the host name and the two files here is what turns that into a
    one-line fix: the exit-2 alert (`EstateCheckCouldNotRun`) already fires, and this is
    what it says when somebody looks.

    Neither file is in this repo, so the two things that make key-only ssh work are
    written down and made reproducible: `scripts/trust-estate-hosts.py` puts this key in
    every estate host's `authorized_keys` and names every host in the edge's
    `/root/.ssh/config`, and its `--check` mode answers whether the trust is still in
    place. `docs/container-placement.md` §*The i4 host* keeps the same list.
    """

    def __init__(self, host: str, target: str, detail: str) -> None:
        super().__init__(detail)
        self.host = host
        self.target = target
        self.detail = detail

    def __str__(self) -> str:
        return (
            f"{self.host} ({self.target}) could not be read: {self.detail.strip() or 'ssh failed'}\n"
            "  key-only ssh needs the check key in that host's authorized_keys AND the host\n"
            "  named in the edge's /root/.ssh/config (docs/container-placement.md)"
        )


def read_host(host: str, target: str, command: str, runner=ssh) -> str:
    """Run `command` on `target`, naming the host if ssh fails.

    Every check reads its hosts through here so an unreachable host is reported as
    *which* host, not as a bare ssh exit code. `runner` is injectable for the tests.
    """
    try:
        return runner(target, command)
    except Exception as error:  # noqa: BLE001 — any ssh failure is the same finding here
        raise HostUnreadable(host, target, str(error)) from error


# --------------------------------------------------------------------------------------
# The signal — a textfile the alert rules read
# --------------------------------------------------------------------------------------


def _prior_metric(path: str, name: str) -> float | None:
    """The value of `name` in an existing textfile, so a bad run does not erase a good run."""
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, _, value = line.partition(" ")
                if key == name:
                    return float(value)
    except (OSError, ValueError):
        return None
    return None


def _label(value: str) -> str:
    """Escape a label value the way the textfile format requires (\\, ", newline)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus_text(
    check: str,
    result: Audit | None,
    ran_ok: bool,
    now: float,
    prior_success: float | None = None,
    extra: str | None = None,
) -> str:
    """The textfile body for one check's run. Pure, so the contract is the thing under test.

    `extra` carries a check's own series on top of the shared contract — `check-address-latency`
    publishes the round-trip it measured, so the number is diagnosable and not only the
    verdict. It is appended verbatim, so a check that publishes one must still write its
    `last_status`/`failures`/`warnings` here for every rule in `estate-checks.yml` to key on.
    """
    ok = bool(ran_ok and result is not None and result.ok)
    failures = len(result.failures) if result is not None else None
    warnings = len(result.warnings) if result is not None else None
    notes = len(result.notes) if result is not None else None
    success = now if ok else prior_success
    selector = f'{{check="{check}"}}'

    lines = [
        f"# HELP {METRIC}_last_status 1 when the check ran and found nothing",
        f"# TYPE {METRIC}_last_status gauge",
        f"{METRIC}_last_status{selector} {1 if ok else 0}",
        f"# HELP {METRIC}_last_run_timestamp When the check last ran, whatever it found",
        f"# TYPE {METRIC}_last_run_timestamp gauge",
        f"{METRIC}_last_run_timestamp{selector} {now:.0f}",
    ]
    if failures is not None:
        lines += [
            f"# HELP {METRIC}_failures Things the check found that do not hold",
            f"# TYPE {METRIC}_failures gauge",
            f"{METRIC}_failures{selector} {failures}",
            f"# HELP {METRIC}_warnings Things the check found worth a look",
            f"# TYPE {METRIC}_warnings gauge",
            f"{METRIC}_warnings{selector} {warnings}",
            f"# HELP {METRIC}_notes Things the check stated and did not fail on",
            f"# TYPE {METRIC}_notes gauge",
            f"{METRIC}_notes{selector} {notes}",
        ]
        if result is not None and result.notes:
            lines += [
                f"# HELP {METRIC}_note One series per note, with the reason in `detail`",
                f"# TYPE {METRIC}_note gauge",
            ]
            lines += [
                f'{METRIC}_note{{check="{check}",code="{_label(note.code)}",'
                f'detail="{_label(note.message)}"}} 1'
                for note in result.notes
            ]
    if success is not None:
        lines += [
            f"# HELP {METRIC}_last_success_timestamp When the check last ran and found nothing wrong",
            f"# TYPE {METRIC}_last_success_timestamp gauge",
            f"{METRIC}_last_success_timestamp{selector} {success:.0f}",
        ]
    body = "\n".join(lines) + "\n"
    if extra:
        body += extra.rstrip("\n") + "\n"
    return body


def write_prom(
    path: str,
    check: str,
    result: Audit | None,
    ran_ok: bool,
    now: float | None = None,
    extra: str | None = None,
) -> None:
    """Write the textfile atomically, so a scrape never reads a half-written file."""
    now = time.time() if now is None else now
    # The key carries the label selector, because that is what the metric line reads:
    # `name{check="…"} value`. Matching on the bare name would miss every series.
    prior = _prior_metric(path, f'{METRIC}_last_success_timestamp{{check="{check}"}}')
    body = prometheus_text(check, result, ran_ok, now, prior_success=prior, extra=extra)
    directory = os.path.dirname(path) or "."
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False, prefix=".estate-check-")
    try:
        handle.write(body)
        handle.close()
        # World-readable: the textfile collector (node-exporter) reads this as an
        # unprivileged user, and `NamedTemporaryFile` creates it 0600 — which reads as
        # "no metrics" rather than as a permission problem. Measured, 2026-10-01.
        os.chmod(handle.name, 0o644)
        os.replace(handle.name, path)
    except BaseException:
        os.unlink(handle.name)
        raise


def count_cpus(spec: str) -> int:
    """How many CPUs a Linux cpuset spec names (`0-1` → 2, `3` → 1, `` → 0)."""
    total = 0
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            low, _, high = part.partition("-")
            total += int(high) - int(low) + 1
        else:
            total += 1
    return total


# --------------------------------------------------------------------------------------
# The state of a scheduled job (a timer, and the oneshot it fires)
# --------------------------------------------------------------------------------------


@dataclass
class UnitState:
    """What `systemctl show` says about one unit, in the fields a check needs.

    Two of the estate's jobs are timers of their own rather than entries in
    `estate-checks.service`: the console's AMI reconciler (every ten minutes) and the
    break-glass drill (monthly). A timer that has stopped is the one failure with no
    symptom — the textfile it would have written is simply older, and a monthly drill is
    invisible for a month — so the checks that own those subjects read the schedule and
    the last verdict here.
    """

    name: str
    load: str = ""
    active: str = ""
    enabled: str = ""
    result: str = ""
    exit_status: str = ""
    #: When the unit last exited, as unix seconds; None if it has never run, or if the
    #: run in progress has not exited yet.
    exited_at: float | None = None
    #: When the unit last started, as unix seconds; None if it has never started. A unit
    #: caught mid-run has this and no `exited_at`, which is not the same as never running.
    started_at: float | None = None

    @property
    def enabled_and_active(self) -> bool:
        return self.load == "loaded" and self.enabled == "enabled" and self.active == "active"

    @property
    def last_run_ok(self) -> bool:
        return self.result == "success" and self.exit_status == "0"


def systemd_time(text: str) -> float | None:
    """A `systemctl show` timestamp (`Wed 2026-11-25 14:00:23 EST`) as unix seconds.

    systemd 249 (the edge) has no `--timestamp=unix`, so the human form is what is read.
    The zone abbreviation systemd appends is dropped rather than interpreted, and `mktime`
    reads the rest as the host's own local time — the host that produced the string.
    `n/a` is how systemd spells "never", and that has to be None rather than an age of zero.
    """
    text = text.strip()
    if not text or text in {"n/a", "0", "never"}:
        return None
    # systemd prints a zone abbreviation as the fifth token, but `%Z` in strptime only
    # accepts UTC/GMT and the names of *this* host's zone: a string captured in EST parsed
    # on the edge and returned None on a UTC CI runner, which reads exactly like a job that
    # never ran. mktime already reads the struct as this host's local time — what the
    # docstring promises — so the abbreviation is dropped rather than interpreted.
    parts = text.split()
    if len(parts) < 3:
        return None
    try:
        return time.mktime(time.strptime(" ".join(parts[:3]), "%a %Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def unit_state(name: str, runner=None, timeout: int = 15) -> UnitState:
    """Ask systemd about one unit on **this** host.

    Only a job installed here can be read this way, which is why the checks that use it
    run on the edge: that is where `console-ami-pin.timer`, `pbx-moh-config.timer` and
    `pbx-breakglass-drill.timer` are installed. `runner` is injectable for the tests.
    """
    command = ["systemctl", "show", name, "-p", "LoadState", "-p", "ActiveState",
               "-p", "UnitFileState", "-p", "Result", "-p", "ExecMainStatus",
               "-p", "ExecMainStartTimestamp", "-p", "ExecMainExitTimestamp"]
    call = runner or subprocess.run
    try:
        done = call(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"systemctl show {name}: {error}") from error
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise RuntimeError(f"systemctl show {name}: {detail[0] if detail else 'failed'}")
    values: dict[str, str] = {}
    for line in done.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip()] = value.strip()
    return UnitState(
        name=name,
        load=values.get("LoadState", ""),
        active=values.get("ActiveState", ""),
        enabled=values.get("UnitFileState", ""),
        result=values.get("Result", ""),
        exit_status=values.get("ExecMainStatus", ""),
        exited_at=systemd_time(values.get("ExecMainExitTimestamp", "")),
        started_at=systemd_time(values.get("ExecMainStartTimestamp", "")),
    )
