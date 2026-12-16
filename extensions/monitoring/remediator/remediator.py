#!/usr/bin/env python3
"""Estate alert remediator.

Sits between Alertmanager and the human inbox: Alertmanager posts every page
here, this service tries the fix the alert names, and only what it could not
fix is escalated as mail. That order is the point — a page that repairs itself
should not cost somebody a look at their phone at 03:00.

Design notes, because the constraints are not obvious:

* **Stdlib only.** The host has Python and nothing else guaranteed. A
  dependency that has to be installed is a dependency that can be missing at
  the moment the estate is broken.
* **Acknowledge first, work second.** Alertmanager's webhook timeout is short
  (10 s) and it retries; a slow handler turns one escalation into three. The
  request is answered immediately and the batch is handed to a worker thread.
* **Silence on success.** A fix that works still leaves the metric wrong until
  the next evaluation, and Alertmanager would mail the group in between. A
  short silence covers that window; it does not hide the alert, it marks it
  silenced in the UI and lets it resolve on its own.
* **Escalate with the attempt attached.** The mail says which commands ran and
  what they answered, so the reader starts from evidence instead of rerunning
  the same guess.
* **Deduplicate.** Alertmanager repeats a firing alert every 4 h. The same
  fingerprint is escalated at most once per `repeat_after` seconds, which keeps
  an unfixable condition from becoming a mail loop.
"""

from __future__ import annotations

import json
import os
import re
import smtplib
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG_PATH = os.environ.get("REMEDIATOR_CONFIG", "/etc/remediator/actions.json")
ALERTMANAGER = os.environ.get("ALERTMANAGER_URL", "http://127.0.0.1:9093").rstrip("/")
ALERT_EMAIL_TO = os.environ.get("ALERT_EMAIL_TO", "admin@innotel.us")
SMTP_HOST = os.environ.get("SMTP_HOST", "mail.innotel.us")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "alertmanager@innotel.us")
SMTP_FROM = os.environ.get("SMTP_FROM", "Estate Alerts <alertmanager@innotel.us>")
SMTP_HELLO = os.environ.get("SMTP_HELLO", "innotel.us")
SMTP_TLS_SERVERNAME = os.environ.get("SMTP_TLS_SERVERNAME", "mail.innotel.us")
SMTP_PASS_FILE = os.environ.get("SMTP_PASS_FILE", "/run/secrets/smtp_password")
LISTEN_PORT = int(os.environ.get("REMEDIATOR_PORT", "9099"))

STATE_LOCK = threading.Lock()
LAST_ESCALATED: dict[str, float] = {}


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


def smtp_password() -> str:
    try:
        with open(SMTP_PASS_FILE, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return os.environ.get("SMTP_PASS", "")


def substitute(text: str, alert: dict) -> str:
    """Fill {label} placeholders from the alert's labels, plus {instance_host}."""
    labels = alert.get("labels") or {}
    instance = str(labels.get("instance", ""))
    values = dict(labels)
    values["instance_host"] = instance.split(":")[0]
    values.setdefault("check", labels.get("check", ""))
    values.setdefault("service", labels.get("service", ""))

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(values.get(key, ""))

    return re.sub(r"\{([a-z0-9_]+)\}", replace, text)


def run(command: str, timeout: int) -> tuple[bool, str]:
    started = time.time()
    try:
        finished = subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s: {command}"
    except OSError as error:
        return False, f"could not run ({error}): {command}"
    output = (finished.stdout + finished.stderr).strip()
    if len(output) > 1200:
        output = output[:1200] + "…"
    took = time.time() - started
    return finished.returncode == 0, f"exit {finished.returncode} in {took:.1f}s{': ' + output if output else ''}"


def silence(alert: dict, duration: str, note: str) -> bool:
    """Silence this alert (not the whole alertname) for a settling window."""
    labels = alert.get("labels") or {}
    matchers = [
        {"name": "alertname", "value": str(labels.get("alertname", "")), "isRegex": False, "isEqual": True}
    ]
    # Narrow where the alert names a target, so one repaired host does not hide
    # the same condition on its neighbour.
    for name in ("instance", "check"):
        if labels.get(name):
            matchers.append({"name": name, "value": str(labels[name]), "isRegex": False, "isEqual": True})
    payload = json.dumps(
        {
            "matchers": matchers,
            "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "endsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + parse_duration(duration))),
            "createdBy": "estate-remediator",
            "comment": note,
        }
    ).encode()
    request = urllib.request.Request(
        f"{ALERTMANAGER}/api/v2/silences",
        data=payload,
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return 200 <= answer.status < 300
    except (urllib.error.URLError, OSError):
        return False


def parse_duration(text: str) -> int:
    match = re.fullmatch(r"(\d+)([smhd])", str(text).strip())
    if not match:
        return 1200
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]


def escalate(alert: dict, attempts: list[str], reason: str) -> None:
    labels = alert.get("labels") or {}
    annotations = alert.get("annotations") or {}
    severity = str(labels.get("severity", "critical")).upper()
    alertname = str(labels.get("alertname", "Alert"))
    subject = f"[{severity}] [NOT AUTO-FIXED] {alertname}"
    lines = [
        f"{alertname} is firing and the automatic repair did not clear it.",
        "",
        reason,
        "",
        f"summary: {annotations.get('summary', '')}",
        f"description: {annotations.get('description', '')}",
        f"labels: {json.dumps(labels, sort_keys=True)}",
        f"started: {alert.get('startsAt', '')}",
        "",
        "What was tried:",
    ]
    lines += [f"  - {line}" for line in attempts] or ["  - (no automated action is defined for this alert)"]
    body = "\n".join(lines)

    password = smtp_password()
    message = EmailMessage()
    message["From"] = SMTP_FROM
    message["To"] = ALERT_EMAIL_TO
    message["Subject"] = subject
    message.set_content(body)
    try:
        context = ssl.create_default_context()
        # smtplib derives the TLS server name from the host it dialled; there is
        # no server_hostname argument (that is `wrap_socket`, not `starttls`).
        # SMTP_HOST is therefore the name the relay's certificate carries, not
        # its LAN address, or verification fails on a perfectly valid cert.
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20, local_hostname=SMTP_HELLO) as client:
            client.ehlo(SMTP_HELLO)
            client.starttls(context=context)
            if password:
                client.login(SMTP_USER, password)
            client.send_message(message)
        print(f"[escalated] {alertname} -> {ALERT_EMAIL_TO}", flush=True)
    except Exception as error:  # noqa: BLE001 - a failed escalation is logged, never lost silently
        print(f"[escalate-failed] {alertname}: {error}", flush=True)


def handle_alert(alert: dict, config: dict) -> None:
    labels = alert.get("labels") or {}
    alertname = str(labels.get("alertname", ""))
    fingerprint = str(alert.get("fingerprint", ""))
    spec = (config.get("alerts") or {}).get(alertname, {})
    defaults = config.get("defaults") or {}
    timeout = int(spec.get("timeout", defaults.get("timeout", 90)))

    attempts: list[str] = []
    fixed = False
    if spec:
        for template in spec.get("fix", []):
            command = substitute(template, alert)
            ok, detail = run(command, timeout)
            attempts.append(f"{command} → {detail}")
            if not ok:
                break
        else:
            verify = spec.get("verify")
            if verify:
                command = substitute(verify, alert)
                ok, detail = run(command, timeout)
                attempts.append(f"verify: {command} → {detail}")
                fixed = ok
            else:
                # A fix command exiting 0 is not proof the alert cleared. Without a
                # verification step the remediator never claims or silences a repair.
                attempts.append("verify: no verification command is defined — not treating the fix as confirmed")
                fixed = False

    if fixed:
        window = spec.get("silence", defaults.get("silence", "20m"))
        silenced = silence(alert, window, f"auto-remediated by estate-remediator ({alertname})")
        print(
            f"[fixed] {alertname} fingerprint={fingerprint} silenced={silenced} window={window}",
            flush=True,
        )
        return

    # Not fixed. Escalate, but not more often than the repeat window.
    repeat_after = int(defaults.get("repeat_after", 14400))
    now = time.time()
    with STATE_LOCK:
        if now - LAST_ESCALATED.get(fingerprint, 0) < repeat_after:
            print(f"[escalate-skipped] {alertname} fingerprint={fingerprint} (already sent)", flush=True)
            return
        LAST_ESCALATED[fingerprint] = now
        if len(LAST_ESCALATED) > 2000:
            LAST_ESCALATED.clear()
            LAST_ESCALATED[fingerprint] = now

    reason = (
        f"No automated repair is defined for {alertname}."
        if not spec
        else "The repair ran and the alert was not confirmed cleared."
    )
    escalate(alert, attempts, reason)


def process(batch: dict) -> None:
    try:
        config = load_config()
    except Exception as error:  # noqa: BLE001
        print(f"[config] {CONFIG_PATH}: {error}", flush=True)
        config = {}
    for alert in batch.get("alerts") or []:
        if str(alert.get("status", "")).lower() != "firing":
            continue
        try:
            handle_alert(alert, config)
        except Exception as error:  # noqa: BLE001
            print(f"[error] {alert.get('labels', {}).get('alertname')}: {error}", flush=True)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path.startswith("/healthz"):
            self._send(200, {"status": "ok", "alerts": len((load_config().get("alerts") or {}))})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        if not self.path.startswith("/webhook"):
            self._send(404, {"error": "not found"})
            return
        length = int(self.headers.get("content-length", "0") or 0)
        raw = self.rfile.read(min(length, 1_000_000))
        try:
            batch = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send(400, {"error": "invalid json"})
            return
        self._send(200, {"accepted": len(batch.get("alerts") or [])})
        threading.Thread(target=process, args=(batch,), daemon=True).start()

    def _send(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[http] {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"estate-remediator listening on :{LISTEN_PORT}, alertmanager={ALERTMANAGER}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler).serve_forever()
