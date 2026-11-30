#!/usr/bin/env python3
"""Publish the `proxy` LXC's cgroup memory state as node-exporter textfile metrics.

Prometheus scrapes node-exporter, which reports the *host's* 27 GiB of memory;
the 8 GiB memory cgroup this container lives in is invisible to it. On
2026-11-30 at 01:06 the container sat against that cap, spent 97.8 % of its
reclaim time in direct reclaim, throttled 42,291 sockets and froze userland for
twelve minutes — with no OOM kill, so nothing restarted and nothing paged.

This writes the few readings that would have named that state to
/var/lib/node_exporter/textfile, where node-exporter's textfile collector turns
them into series `prometheus/rules/container-memory.yml` alerts on. It runs from
container-metrics.timer every 30 s.

Run by hand:  TEXTFILE_DIR=/tmp/x ./cgroup-metrics.py
"""

import os
import sys
import tempfile
import time

CGROUP = os.environ.get("CGROUP_DIR", "/sys/fs/cgroup")
TEXTFILE_DIR = os.environ.get("TEXTFILE_DIR", "/var/lib/node_exporter/textfile")
CONTAINER = os.environ.get("CONTAINER_NAME", "proxy")
OUT_NAME = "container-proxy.prom"

# memory.events types worth carrying. `max` moves about once a second on a
# healthy box, so it is context rather than a trigger; `sock_throttled` was
# exactly zero in the quiet minutes before the stall and 42,291 across it.
EVENT_TYPES = ("low", "high", "max", "oom", "oom_kill", "sock_throttled")
PSI_RESOURCES = ("memory", "io", "cpu")


def read_text(name):
    try:
        with open(os.path.join(CGROUP, name), "r", encoding="ascii") as handle:
            return handle.read().strip()
    except OSError:
        return None


def read_number(name):
    """Return a float, or None for a missing file or the literal `max`."""
    raw = read_text(name)
    if raw is None or raw == "max":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def read_keyed(name):
    """Parse `key value` lines into a dict (memory.events)."""
    raw = read_text(name)
    if raw is None:
        return {}
    out = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                out[parts[0]] = float(parts[1])
            except ValueError:
                continue
    return out


def read_psi(name):
    """Parse PSI (`some avg10=... total=N` / `full ...`) into {agg: seconds}.

    The kernel reports `total` in microseconds; the series is named
    `_seconds_total`, so it is converted here. Getting this wrong is not subtle
    in the other direction — the first version published microseconds and
    `ContainerMemoryStalled` compared 59,748 against a 0.10 threshold.
    """
    raw = read_text(name)
    if raw is None:
        return {}
    out = {}
    for line in raw.splitlines():
        fields = line.split()
        if not fields:
            continue
        agg = fields[0]
        for field in fields[1:]:
            if field.startswith("total="):
                try:
                    out[agg] = float(field.split("=", 1)[1])
                except ValueError:
                    pass
    return out


def render():
    """Build the exposition text, or None when the cgroup files are unreadable."""
    current = read_number("memory.current")
    limit = read_number("memory.max")
    if current is None:
        return None

    labels = f'container="{CONTAINER}"'
    lines = []

    def metric(name, kind, help_text, samples):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        for sample_labels, value in samples:
            suffix = f"{{{sample_labels}}}" if sample_labels else ""
            lines.append(f"{name}{suffix} {value}")

    metric(
        "innotel_container_memory_current_bytes",
        "gauge",
        "Bytes charged to the container's memory cgroup (page cache included).",
        [(labels, current)],
    )
    if limit is not None:
        metric(
            "innotel_container_memory_limit_bytes",
            "gauge",
            "The container's memory.max. Absent when the cgroup has no limit.",
            [(labels, limit)],
        )
    peak = read_number("memory.peak")
    if peak is not None:
        metric(
            "innotel_container_memory_peak_bytes",
            "gauge",
            "Highest memory.current seen since the cgroup was created.",
            [(labels, peak)],
        )

    events = read_keyed("memory.events")
    if events:
        metric(
            "innotel_container_memory_events_total",
            "counter",
            "memory.events counters: times the cgroup met its limit (max), "
            "had sockets refused buffers (sock_throttled), or killed a process.",
            [
                (f'{labels},type="{kind}"', events[kind])
                for kind in EVENT_TYPES
                if kind in events
            ],
        )

    # One HELP/TYPE per metric family: the textfile format rejects a second
    # HELP line for the same name, and node-exporter reports that as a whole-file
    # failure — so the samples are gathered first and written once.
    psi_samples = []
    for resource in PSI_RESOURCES:
        psi = read_psi(f"{resource}.pressure")
        for agg in ("some", "full"):
            if agg in psi:
                psi_samples.append((f'{labels},resource="{resource}",agg="{agg}"', psi[agg] / 1e6))
    if psi_samples:
        metric(
            "innotel_container_psi_waiting_seconds_total",
            "counter",
            "PSI time this cgroup had tasks waiting on a resource "
            "(agg=some/full), from the cgroup's own pressure file.",
            psi_samples,
        )

    # The collector keeps serving the last file after this stops running, so the
    # file has to carry its own heartbeat for `ContainerMetricsStale` to see.
    metric(
        "innotel_container_textfile_timestamp_seconds",
        "gauge",
        "Unix time this textfile was last written.",
        [(labels, f"{time.time():.0f}")],
    )
    return "\n".join(lines) + "\n"


def validate(body):
    """Reject a duplicate HELP/TYPE: node-exporter drops the entire file for it."""
    seen = set()
    for line in body.splitlines():
        if line.startswith("# HELP ") or line.startswith("# TYPE "):
            parts = line.split()
            if len(parts) >= 3:
                key = (parts[1], parts[2])  # ("HELP"|"TYPE", metric name)
                if key in seen:
                    raise ValueError("duplicate %s for %s" % key)
                seen.add(key)


def main():
    body = render()
    if body is None:
        print("cgroup-metrics: cannot read memory.current under %s" % CGROUP, file=sys.stderr)
        return 1
    validate(body)

    os.makedirs(TEXTFILE_DIR, exist_ok=True)
    # Atomic: node-exporter may read at any moment, and a half-written file is a
    # scrape of garbage rather than a stale but valid one.
    handle, tmp_path = tempfile.mkstemp(dir=TEXTFILE_DIR, prefix=".container-proxy.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(body)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, os.path.join(TEXTFILE_DIR, OUT_NAME))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
