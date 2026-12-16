#!/usr/bin/env python3
"""Self-healing watchdog for the estate's healer, timers and remediator.

The healer cannot heal itself when its own script, rules, timer or service is
what broke. This runs from its own systemd timer every five minutes (and from
a cron fallback on the edge) and does four things:

  1. Restores any healer/remediator file that is missing or no longer valid
     from the last known-good copy or from origin/main in the checkout.
  2. Enables and starts the check, autoheal and watchdog timers if they are
     stopped, disabled or failed.
  3. Kills hung oneshot services whose start timestamp is past a generous cap
     and schedules the next run again.
  4. Checks the remediator on i1 over its health endpoint and restarts its
     container if it is not healthy.
  5. Ensures the i5 Incus containers are running and Docker is active inside
     them, so a reboot cannot leave the Coolify stack stopped.

Exit codes: 0 = everything checked healthy or was repaired; 1 = something
could not be repaired (logged for the next tick / a person).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_LOG = "/var/log/estate-watchdog.log"
DEFAULT_STATE_DIR = "/var/lib/estate-watchdog"
DEFAULT_REPO = "/usr/src/projects/complete/ips"
DEFAULT_REMEDIATOR_HOST = "192.168.1.51"
DEFAULT_I5_HOST = "192.168.1.55"
REMEDIATOR_URL = "http://127.0.0.1:9099/healthz"
I5_INCUS_CONTAINERS = ("atlas", "coolify", "monarch", "signara", "telno-turn")

FILE_SPECS = [
    ("/opt/innotel/estate-autoheal.py", "scripts/estate-autoheal.py", "python", 0o755),
    ("/etc/innotel/estate-autoheal-rules.json", "scripts/estate-autoheal-rules.json", "json", 0o644),
    ("/opt/innotel/estate-repair.py", "scripts/estate-repair.py", "python", 0o755),
    ("/opt/innotel/estate-watchdog.py", "scripts/estate-watchdog.py", "python", 0o755),
]
UNIT_SPECS = [
    ("estate-checks.service", "systemd/estate-checks.service"),
    ("estate-checks.timer", "systemd/estate-checks.timer"),
    ("estate-autoheal.service", "systemd/estate-autoheal.service"),
    ("estate-autoheal.timer", "systemd/estate-autoheal.timer"),
    ("estate-watchdog.service", "systemd/estate-watchdog.service"),
    ("estate-watchdog.timer", "systemd/estate-watchdog.timer"),
]
TIMERS = ("estate-checks.timer", "estate-autoheal.timer", "estate-watchdog.timer")
HUNG_CAPS = {
    "estate-checks.service": 1800,
    "estate-autoheal.service": 1200,
    "estate-watchdog.service": 600,
}
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
       "-o", "ConnectTimeout=8"]


def log(line: str, path: str | None = None) -> None:
    stamped = time.strftime("%Y-%m-%dT%H:%M:%S%z") + " " + line
    print(stamped, flush=True)
    if path:
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(stamped + "\n")
        except OSError:
            pass


def run(argv: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, str(exc)
    return done.returncode, ((done.stdout or "") + (done.stderr or "")).strip()


def valid(kind: str, content: bytes) -> bool:
    if not content:
        return False
    if kind == "python":
        try:
            compile(content.decode("utf-8"), "<estate-watchdog>", "exec")
        except (UnicodeDecodeError, SyntaxError, ValueError):
            return False
        return True
    if kind == "json":
        try:
            parsed = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False
        return isinstance(parsed, dict) and isinstance(parsed.get("rules"), list)
    return True


def atomic_write(path: Path, content: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.watchdog-{os.getpid()}")
    temp.write_bytes(content)
    temp.chmod(mode)
    os.replace(temp, path)


def repo_bytes(repo: Path, repo_path: str) -> bytes | None:
    for rev in ("origin/main", "HEAD"):
        done = subprocess.run(
            ["git", "-C", str(repo), "show", f"{rev}:{repo_path}"],
            capture_output=True, timeout=30, check=False,
        )
        if done.returncode == 0 and done.stdout:
            return done.stdout
    path = repo / repo_path
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def snapshot_good(good_dir: Path, specs: list[tuple[str, str, str, int]]) -> None:
    for installed, _, kind, mode in specs:
        path = Path(installed)
        try:
            content = path.read_bytes()
        except OSError:
            continue
        if not valid(kind, content):
            continue
        backup = good_dir / path.name
        try:
            if backup.is_file() and backup.read_bytes() == content:
                continue
            atomic_write(backup, content, mode)
        except OSError:
            continue


def restore_if_broken(path: Path, repo_path: str, kind: str, mode: int,
                      repo: Path, good_dir: Path, log_path: str) -> bool:
    """Return True when the file had to be restored (or tried to be)."""
    try:
        content = path.read_bytes()
    except OSError:
        content = b""
    if valid(kind, content):
        return False
    candidates: list[bytes | None] = []
    backup = good_dir / path.name
    try:
        candidates.append(backup.read_bytes() if backup.is_file() else None)
    except OSError:
        candidates.append(None)
    candidates.append(repo_bytes(repo, repo_path))
    chosen = next((item for item in candidates if item and valid(kind, item)), None)
    if chosen is None:
        log(f"watchdog: {path} is broken and no valid copy was found", log_path)
        return True
    try:
        atomic_write(path, chosen, mode)
        log(f"watchdog: restored {path} from a valid copy", log_path)
        return False
    except OSError as exc:
        log(f"watchdog: could not restore {path}: {exc}", log_path)
        return True


def ensure_timers(log_path: str) -> int:
    failures = 0
    for unit in TIMERS:
        enabled, _ = run(["systemctl", "is-enabled", unit], 15)
        if enabled != 0:
            run(["systemctl", "enable", unit], 30)
            log(f"watchdog: enabled {unit}", log_path)
        active, _ = run(["systemctl", "is-active", unit], 15)
        if active != 0:
            run(["systemctl", "reset-failed", unit], 15)
            code, text = run(["systemctl", "start", unit], 30)
            log(f"watchdog: started {unit} -> {code}" + (f" ({text[:160]})" if text else ""), log_path)
            if code != 0:
                failures += 1
    return failures


def kill_hung(log_path: str) -> None:
    for unit, cap in HUNG_CAPS.items():
        active = run(["systemctl", "show", "-p", "ActiveState", "--value", unit], 15)[1].strip()
        if active not in ("active", "activating"):
            continue
        started_raw = run(["systemctl", "show", "-p", "ExecMainStartTimestamp",
                           "--value", unit], 15)[1].strip()
        if not started_raw or started_raw.startswith("n/a"):
            continue
        epoch = run(["date", "-d", started_raw, "+%s"], 15)[1].strip()
        if not epoch.isdigit():
            continue
        age = time.time() - int(epoch)
        if age <= cap:
            continue
        run(["systemctl", "kill", "-s", "SIGKILL", unit], 15)
        run(["systemctl", "reset-failed", unit], 15)
        log(f"watchdog: killed {unit} after {int(age)}s in {active}", log_path)
        if unit == "estate-checks.service":
            run(["systemctl", "start", "--no-block", "estate-checks.service"], 15)
        elif unit == "estate-autoheal.service":
            run(["systemctl", "start", "--no-block", "estate-autoheal.service"], 15)


def heal_last_run(log_path: str) -> None:
    """If the autoheal timer's log has gone quiet, kick the healer once."""
    log_file = Path("/var/log/estate-autoheal.log")
    try:
        age = time.time() - log_file.stat().st_mtime
    except OSError:
        age = 10**9
    if age < 1200:
        return
    state = run(["systemctl", "show", "-p", "ActiveState", "--value",
                 "estate-autoheal.service"], 15)[1].strip()
    if state in ("active", "activating"):
        return
    code, text = run(["systemctl", "start", "--no-block", "estate-autoheal.service"], 20)
    log(f"watchdog: autoheal log is {int(age)}s old; start --no-block -> {code}"
        + (f" ({text[:160]})" if text else ""), log_path)


def heal_i5_docker(host: str, log_path: str) -> None:
    """Start stopped i5 Incus containers and Docker inside them."""
    names = " ".join(I5_INCUS_CONTAINERS)
    inner = (
        "command -v docker >/dev/null 2>&1 || exit 0; "
        "systemctl is-active --quiet docker || { systemctl start --no-block docker; echo STARTED; }"
    )
    remote = (
        f"for c in {names}; do "
        "state=$(incus list \"$c\" --format csv -c s 2>/dev/null | head -1); "
        "if [ \"$state\" != RUNNING ]; then "
        "timeout 25 incus start \"$c\" >/dev/null 2>&1 || true; "
        "echo \"$c container-started\"; continue; fi; "
        f"out=$(timeout 15 incus exec \"$c\" -- sh -c {shlex.quote(inner)} 2>/dev/null); "
        "case \"$out\" in *STARTED*) echo \"$c docker-started\";; esac; "
        "done"
    )
    code, text = run(SSH + [f"root@{host}", remote], 140)
    for line in text.splitlines():
        line = line.strip()
        if line.endswith(("container-started", "docker-started")):
            log(f"watchdog: on i5 {line}", log_path)
    if code != 0:
        log(f"watchdog: i5 container/docker check failed ({code})", log_path)


def remediator_healthy(host: str) -> bool:
    code, text = run(SSH + [f"root@{host}",
                            f"curl -fsS -m 5 {REMEDIATOR_URL}"], 25)
    return code == 0 and '"status"' in text


def heal_remediator(host: str, log_path: str) -> int:
    if remediator_healthy(host):
        return 0
    log(f"watchdog: remediator on {host} is unhealthy; restarting", log_path)
    remote = (
        "if docker inspect estate-remediator >/dev/null 2>&1; then "
        "docker restart estate-remediator; "
        "else cd /opt/estate-remediator && (docker compose up -d || docker compose -f docker-compose.yml up -d); fi"
    )
    code, text = run(SSH + [f"root@{host}", remote], 60)
    log(f"watchdog: remediator restart -> {code}" + (f" ({text[-240:]})" if text else ""), log_path)
    time.sleep(3)
    if remediator_healthy(host):
        log(f"watchdog: remediator on {host} is healthy again", log_path)
        return 0
    # Second attempt: restart the container directly if it exists.
    code, text = run(SSH + [f"root@{host}",
                            "docker reset-failed estate-remediator >/dev/null 2>&1; "
                            "docker restart estate-remediator"], 40)
    time.sleep(4)
    if remediator_healthy(host):
        log(f"watchdog: remediator on {host} healthy after second restart", log_path)
        return 0
    log(f"watchdog: remediator on {host} still unhealthy after restart ({code})", log_path)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("ESTATE_REPO", DEFAULT_REPO))
    parser.add_argument("--log", default=DEFAULT_LOG)
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    parser.add_argument("--remediator-host", default=DEFAULT_REMEDIATOR_HOST)
    parser.add_argument("--i5-host", default=os.environ.get("ESTATE_I5_HOST", DEFAULT_I5_HOST))
    parser.add_argument("--skip-remediator", action="store_true")
    parser.add_argument("--skip-i5", action="store_true")
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    good_dir = Path(args.state_dir) / "good"
    good_dir.mkdir(parents=True, exist_ok=True)

    failures = 0
    file_specs = [(path, rpath, kind, mode) for path, rpath, kind, mode in FILE_SPECS]
    for path, rpath, kind, mode in file_specs:
        if restore_if_broken(Path(path), rpath, kind, mode, repo, good_dir, args.log):
            failures += 1
    snapshot_good(good_dir, file_specs)

    unit_changed = False
    for name, rpath in UNIT_SPECS:
        installed = Path("/etc/systemd/system") / name
        try:
            content = installed.read_bytes()
        except OSError:
            content = b""
        expected = repo_bytes(repo, rpath)
        if not content and expected:
            try:
                atomic_write(installed, expected, 0o644)
                unit_changed = True
                log(f"watchdog: restored missing unit {installed} from {rpath}", args.log)
            except OSError as exc:
                log(f"watchdog: could not restore {installed}: {exc}", args.log)
                failures += 1
        elif content and b"[Unit]" not in content and expected:
            try:
                atomic_write(installed, expected, 0o644)
                unit_changed = True
                log(f"watchdog: restored invalid unit {installed} from {rpath}", args.log)
            except OSError as exc:
                log(f"watchdog: could not restore {installed}: {exc}", args.log)
                failures += 1
    if unit_changed:
        run(["systemctl", "daemon-reload"], 30)

    failures += ensure_timers(args.log)
    kill_hung(args.log)
    heal_last_run(args.log)
    if not args.skip_i5:
        heal_i5_docker(args.i5_host, args.log)
    if not args.skip_remediator:
        failures += heal_remediator(args.remediator_host, args.log)

    healthy = remediator_healthy(args.remediator_host) if not args.skip_remediator else True
    if failures:
        log(f"watchdog: finished with {failures} unresolved issue(s)", args.log)
        return 1
    log("watchdog: healer, timers and remediator healthy"
        + ("" if healthy else " (remediator health check pending)"), args.log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
