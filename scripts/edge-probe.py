#!/usr/bin/env python3
"""Probe the public edge from `i3` and push the verdict to Alertmanager.

`proxy` (192.168.1.71) runs Prometheus, node-exporter and Grafana inside the
same 8 GiB cgroup as the edge, so when that cgroup stalls it takes the
monitoring with it: on 2026-11-30 Prometheus evaluated nothing for eight minutes
and zero alerts were firing while the edge was dead. No rule on that box can
report a box that is not running the rule.

This runs on `i3` (192.168.1.53), an ordinary estate host with no stake in the
edge, and pushes straight to the estate's Alertmanager at 192.168.1.44 —
the same delivery path every Prometheus alert uses, reached without Prometheus.

It is deliberately not a metric: there is no Prometheus on this host to scrape
it, and a metric nobody scrapes is the gap this closes.

The same script also runs the mint door probe (`mint-probe.timer`) with
`--expect-ok-json`, which requires the app's own `/api/health` contract rather
than just a non-5xx status: a door pointing at the wrong origin can answer 200
with an error page.

Exit code is 0 whenever the probe ran and the push succeeded (healthy or not);
non-zero means the probe itself could not be carried out.

Run by hand:
  ./edge-probe.py --dry-run
  ./edge-probe.py --dry-run --url https://127.0.0.1:1/
"""

import argparse
import datetime
import http.client
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "https://proxy.innotel.us/"
ALERTMANAGER = os.environ.get("ALERTMANAGER_URL", "http://192.168.1.44:9093/api/v2/alerts")
STATE_FILE = os.environ.get("EDGE_PROBE_STATE", "/var/lib/edge-probe/state.json")
LOG_FILE = os.environ.get("EDGE_PROBE_LOG", "/var/log/edge-probe.log")
PROBER = os.environ.get("EDGE_PROBE_PROBER", "i3")
ALERT_NAME = os.environ.get("EDGE_PROBE_ALERT", "EdgeUnreachable")
TAG = os.environ.get("EDGE_PROBE_TAG", "edge-probe")
# One script runs more than one door; the note says what a failure means for
# the target this instance watches.
NOTE = os.environ.get(
    "EDGE_PROBE_NOTE",
    "This probe is out-of-band on purpose: the Prometheus that would normally "
    "alert lives in the same 8 GiB cgroup as the edge and freezes with it "
    "(2026-11-30: twelve minutes of silence while ICMP still answered). A "
    "failing edge from a healthy host is the container, not the network — "
    "check load, blocked processes and the memory cgroup on the edge before "
    "restarting anything.",
)
# While the probe keeps failing the alert is re-sent with a fresh end, so a
# prober that dies mid-incident leaves a firing alert that expires on its own
# rather than one that never resolves.
FIRE_WINDOW = datetime.timedelta(minutes=15)


def log(message):
    line = "%s %s: %s" % (time.strftime("%Y-%m-%dT%H:%M:%S%z"), TAG, message)
    print(line, file=sys.stderr)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 262144:
            with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as handle:
                tail = handle.readlines()[-1000:]
            with open(LOG_FILE, "w", encoding="utf-8") as handle:
                handle.writelines(tail)
        with open(LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def probe(url, timeout, expect_ok_json=False):
    """GET the URL without following redirects. Returns (ok, detail)."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    started = time.monotonic()
    conn = None
    try:
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(
                host, port, timeout=timeout, context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", path, headers={"User-Agent": "innotel-edge-probe/1", "Cache-Control": "no-store"})
        response = conn.getresponse()
        body = response.read(65536)
        elapsed = (time.monotonic() - started) * 1000
        status = response.status
        if expect_ok_json:
            # The app's health contract, not just "something answered": a door
            # pointing at the wrong origin still returns a 200 error page.
            try:
                payload = json.loads(body.decode("utf-8", "replace"))
                healthy = status == 200 and payload.get("ok") is True
            except ValueError:
                healthy = False
            detail = "HTTP %d in %.0f ms" % (status, elapsed)
            if not healthy:
                detail += ' (body is not {"ok":true})'
            return healthy, detail
        # The edge fronts an SSO gate, so 302 is the healthy answer. Only a 5xx,
        # or a connection that never produced a status, is a failure.
        ok = status < 500
        return ok, "HTTP %d in %.0f ms" % (status, elapsed)
    except Exception as exc:  # connection refused, timeout, TLS, DNS
        elapsed = (time.monotonic() - started) * 1000
        return False, "%s after %.0f ms" % (type(exc).__name__, elapsed)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {}
    return {
        "fails": int(state.get("fails", 0)),
        "since": state.get("since"),
        "firing": bool(state.get("firing", False)),
    }


def save_state(state):
    directory = os.path.dirname(STATE_FILE)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(tmp, STATE_FILE)


def alert_payload(url, detail, state, firing, threshold):
    now = datetime.datetime.now(datetime.timezone.utc)
    starts = state.get("since") or now.isoformat().replace("+00:00", "Z")
    labels = {
        "alertname": ALERT_NAME,
        "instance": urllib.parse.urlsplit(url).hostname or url,
        "severity": "critical",
        "team": "platform",
        "source": "external-probe",
        "prober": PROBER,
    }
    annotations = {
        "summary": "The edge at %s does not answer from %s" % (labels["instance"], PROBER),
        "description": (
            "%s consecutive probes of %s from %s have failed; the last said: %s. %s"
            % (state["fails"], url, PROBER, detail, NOTE)
        ),
    }
    if firing:
        ends_at = (now + FIRE_WINDOW).isoformat().replace("+00:00", "Z")
    else:
        ends_at = now.isoformat().replace("+00:00", "Z")
    return {
        "labels": labels,
        "annotations": annotations,
        "startsAt": starts,
        "endsAt": ends_at,
        "generatorURL": "https://%s/" % labels["instance"],
    }


def push(payload, dry_run):
    body = json.dumps([payload]).encode("utf-8")
    if dry_run:
        print(json.dumps([payload], indent=2))
        return True
    request = urllib.request.Request(
        ALERTMANAGER,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        log("alertmanager refused the push: HTTP %d" % exc.code)
        return False
    except Exception as exc:
        log("alertmanager unreachable: %s" % exc)
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--fail-threshold", type=int, default=3)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--expect-ok-json",
        action="store_true",
        help="require HTTP 200 with a JSON body whose \"ok\" is true (app health contract)",
    )
    args = parser.parse_args()

    state = load_state()
    ok, detail = probe(args.url, args.timeout, args.expect_ok_json)

    if ok:
        if state["firing"]:
            payload = alert_payload(args.url, detail, state, firing=False, threshold=args.fail_threshold)
            pushed = push(payload, args.dry_run)
            log("recovered (%s); resolution %s" % (detail, "sent" if pushed else "FAILED"))
            if not pushed:
                return 1
            state = {"fails": 0, "since": None, "firing": False}
        else:
            log("ok (%s)" % detail)
            state = {"fails": 0, "since": None, "firing": False}
        save_state(state)
        return 0

    # Failure: count it, and only page once the threshold is reached so a single
    # dropped packet during a config reload is not an incident.
    state["fails"] += 1
    if state["fails"] == 1:
        state["since"] = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    if state["fails"] < args.fail_threshold:
        log("failed (%s), %d of %d before paging" % (detail, state["fails"], args.fail_threshold))
        save_state(state)
        return 0

    payload = alert_payload(args.url, detail, state, firing=True, threshold=args.fail_threshold)
    pushed = push(payload, args.dry_run)
    log("FAILED (%s) x%d; alert %s" % (detail, state["fails"], "sent" if pushed else "FAILED TO SEND"))
    if not pushed:
        return 1
    state["firing"] = True
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
