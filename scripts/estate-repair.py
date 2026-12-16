#!/usr/bin/env python3
"""Apply the concrete repair for one estate check, then let the check verify it.

`estate-autoheal.py` decides *which* repair a rule names; this helper performs the
side effects that a bare check cannot do on its own:

  installed_checks        sync the deployment checkout to origin/main and reinstall
  unit_drift              rewrite drifted units from origin/main and reload systemd
  group_compose_freshness regenerate groups/ from the member repos, commit and push
  edge_vhost_targets      run the check's own --apply to rewrite generated vhost files

It exits 0 when the repair commands ran. The caller must still run the check and
read its Prometheus textfile for the verdict.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_REPO = "/usr/src/projects/complete/ips"
DEFAULT_CHECKS_DIR = "/opt/innotel/estate-checks"
DEFAULT_UNIT = "/etc/systemd/system/estate-checks.service"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
       "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5"]


def log(line: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} repair: {line}", flush=True)


def run(argv: list[str], timeout: int = 120, cwd: str | None = None,
        input_text: str | None = None) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              check=False, cwd=cwd, input=input_text)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, f"(could not run: {exc})"
    return done.returncode, ((done.stdout or "") + (done.stderr or "")).strip()


def check_argv(unit_path: str, checks_dir: str, slug: str) -> list[str] | None:
    """Find the ExecStart argv for one check in the installed unit."""
    target = "check-" + slug.replace("_", "-") + ".py"
    try:
        lines = Path(unit_path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line.startswith("ExecStart="):
            continue
        argv = shlex.split(line.split("=", 1)[1].lstrip("-"))
        position = next((i for i, part in enumerate(argv)
                         if os.path.basename(part).startswith("check-")), None)
        if position is None or os.path.basename(argv[position]) != target:
            continue
        if not os.path.exists(argv[position]):
            argv[position] = os.path.join(checks_dir, target)
        return argv
    return None


def strip_optional(argv: list[str], names: tuple[str, ...]) -> list[str]:
    kept: list[str] = []
    skip = False
    for part in argv:
        if skip:
            skip = False
            continue
        if part in names:
            skip = True
            continue
        kept.append(part)
    return kept


def ensure_repo(repo: Path, timeout: int = 120) -> str | None:
    """Bring the deployment checkout to origin/main, preserving any local edit in a stash."""
    if (repo / ".git").exists() is False:
        return f"{repo} is not a git checkout"
    code, text = run(["git", "-C", str(repo), "fetch", "--prune", "origin"], timeout)
    if code != 0:
        return f"git fetch failed: {text[:300]}"
    code, text = run(["git", "-C", str(repo), "status", "--porcelain"], timeout)
    if code == 0 and text.strip():
        run(["git", "-C", str(repo), "stash", "push", "-u", "-m",
             f"estate-repair {time.strftime('%Y%m%dT%H%M%S')}"], timeout)
        log("saved local changes in a git stash before syncing origin/main")
    branch = run(["git", "-C", str(repo), "branch", "--show-current"], timeout)[1].strip()
    if branch != "main":
        code, text = run(["git", "-C", str(repo), "checkout", "main"], timeout)
        if code != 0:
            return f"git checkout main failed: {text[:300]}"
    code, text = run(["git", "-C", str(repo), "reset", "--hard", "origin/main"], timeout)
    if code != 0:
        return f"git reset --hard origin/main failed: {text[:300]}"
    return None


def parse_hosts(argv: list[str]) -> dict[str, str]:
    hosts: dict[str, str] = {}
    for index, part in enumerate(argv):
        if part == "--host" and index + 1 < len(argv):
            spec = argv[index + 1]
            name, _, address = spec.partition("=")
            hosts[name] = address or name
        elif part.startswith("--host="):
            spec = part.split("=", 1)[1]
            name, _, address = spec.partition("=")
            hosts[name] = address or name
    return hosts


def repair_edge_vhost_targets(repo: Path, unit: str, checks_dir: str) -> int:
    argv = check_argv(unit, checks_dir, "edge_vhost_targets")
    if not argv:
        log("could not find edge_vhost_targets in the installed unit")
        return 1
    argv = strip_optional(argv, ("--prom",))
    if "--apply" not in argv:
        argv.append("--apply")
    code, text = run(argv, 120)
    tail = " | ".join(text.splitlines()[-6:]) if text else ""
    log(f"edge_vhost_targets --apply -> {code}: {tail[:700]}")
    return 0 if code in (0, 1) else 1


def repair_installed_checks(repo: Path) -> int:
    problem = ensure_repo(repo)
    if problem:
        log(problem)
        return 1
    installer = repo / "scripts" / "install-estate-checks.sh"
    code, text = run(["bash", str(installer)], 180)
    tail = " | ".join(text.splitlines()[-10:]) if text else ""
    log(f"install-estate-checks -> {code}: {tail[:900]}")
    return 0 if code == 0 else 1


def repair_unit_drift(repo: Path, unit: str, checks_dir: str) -> int:
    problem = ensure_repo(repo)
    if problem:
        log(problem)
        return 1
    argv = check_argv(unit, checks_dir, "unit_drift")
    if not argv:
        log("could not find unit_drift in the installed unit")
        return 1
    hosts = parse_hosts(argv)
    argv = strip_optional(argv, ("--prom",))
    for extra in ("--json",):
        if extra not in argv:
            argv.append(extra)
    # Make sure the check compares against the checkout we just synced.
    if "--repo" not in argv:
        argv += ["--repo", str(repo)]
    code, text = run(argv, 120)
    if code not in (0, 1):
        log(f"unit_drift --json -> {code}: {text[:500]}")
        return 1
    try:
        payload = json.loads(text[text.find("{"):])
    except (ValueError, TypeError) as exc:
        log(f"unit_drift returned no JSON: {exc}: {text[:500]}")
        return 1
    mismatches = payload.get("mismatches") or []
    if not mismatches:
        log("unit_drift reported no mismatch")
        return 0
    changed_hosts: set[str] = set()
    failures = 0
    for mismatch in mismatches:
        name = str(mismatch.get("name") or "")
        host = str(mismatch.get("host") or "")
        if not name or "/" in name and ".." in name:
            log(f"refusing unsafe unit name {name!r}")
            failures += 1
            continue
        candidates = []
        if host:
            candidates.append(f"hosts/{host}/systemd/{name}")
        candidates.append(f"systemd/{name}")
        content: bytes | None = None
        for repo_path in candidates:
            done = subprocess.run(
                ["git", "-C", str(repo), "show", f"origin/main:{repo_path}"],
                capture_output=True, timeout=30, check=False,
            )
            if done.returncode == 0:
                content = done.stdout
                break
        dest = f"/etc/systemd/system/{name}"
        if host:
            address = hosts.get(host, host)
            if content is None:
                remote = (f"set -e; rm -f {shlex.quote(dest)}; "
                          f"systemctl daemon-reload")
            else:
                encoded = base64.b64encode(content).decode()
                remote = (
                    "set -e; mkdir -p \"$(dirname " + shlex.quote(dest) + ")\"; "
                    "tmp=$(mktemp); trap 'rm -f \"$tmp\"' EXIT; "
                    f"printf '%s' {shlex.quote(encoded)} | base64 -d > \"$tmp\"; "
                    f"install -m 0644 \"$tmp\" {shlex.quote(dest)}; "
                    "systemctl daemon-reload"
                )
            mod, out = run(SSH + [f"root@{address}", remote], 60)
            log(f"unit {host}:{name} -> {mod}" + (f" ({out[:200]})" if out else ""))
            if mod != 0:
                failures += 1
            else:
                changed_hosts.add(host)
            continue
        try:
            if content is None:
                Path(dest).unlink(missing_ok=True)
            else:
                target = Path(dest)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                target.chmod(0o644)
            log(f"unit {name} -> local write ({'removed' if content is None else 'restored'})")
            changed_hosts.add("")
        except OSError as exc:
            log(f"could not write {dest}: {exc}")
            failures += 1
    if "" in changed_hosts:
        code, text = run(["systemctl", "daemon-reload"], 60)
        if code != 0:
            log(f"systemctl daemon-reload -> {code}: {text[:200]}")
            failures += 1
    return 0 if failures == 0 else 1


def repair_group_compose(repo: Path) -> int:
    for attempt in (1, 2):
        problem = ensure_repo(repo)
        if problem:
            log(problem)
            return 1
        scratch = tempfile.mkdtemp(prefix="estate-repair-members-", dir="/tmp")
        try:
            code, text = run([sys.executable, str(repo / "scripts" / "fetch-group-members.py"),
                              scratch], 150)
            if code != 0:
                log(f"fetch-group-members -> {code}: {text[-400:]}")
                return 1
            code, text = run([sys.executable, str(repo / "scripts" / "gen-group-compose.py"),
                              "--root", scratch], 120, cwd=str(repo))
            if code != 0:
                log(f"gen-group-compose -> {code}: {text[-400:]}")
                return 1
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        changed = run(["git", "-C", str(repo), "status", "--porcelain", "--", "groups"], 30)[1]
        if not changed.strip():
            log("group composes already match the member repos")
            return 0
        code, text = run(["git", "-C", str(repo), "add", "--", "groups"], 30)
        if code != 0:
            log(f"git add groups -> {code}: {text[:300]}")
            return 1
        message = "chore(groups): regenerate group composes from member repos\n\nGenerated by estate-repair.py for group_compose_freshness."
        code, text = run(["git", "-C", str(repo), "commit", "-m", message], 60)
        if code != 0:
            log(f"git commit -> {code}: {text[:500]}")
            return 1
        code, text = run(["git", "-C", str(repo), "push", "origin", "HEAD:main"], 120)
        if code == 0:
            log("group composes committed and pushed to origin/main")
            return 0
        log(f"git push attempt {attempt} -> {code}: {text[:500]}")
        if attempt == 2:
            return 1
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", required=True,
                        choices=["edge_vhost_targets", "installed_checks",
                                 "unit_drift", "group_compose_freshness"])
    parser.add_argument("--repo", default=os.environ.get("ESTATE_REPO", DEFAULT_REPO))
    parser.add_argument("--unit", default=os.environ.get("ESTATE_CHECKS_UNIT", DEFAULT_UNIT))
    parser.add_argument("--checks-dir", default=os.environ.get("ESTATE_CHECKS_DIR", DEFAULT_CHECKS_DIR))
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    if args.check == "edge_vhost_targets":
        return repair_edge_vhost_targets(repo, args.unit, args.checks_dir)
    if args.check == "installed_checks":
        return repair_installed_checks(repo)
    if args.check == "unit_drift":
        return repair_unit_drift(repo, args.unit, args.checks_dir)
    if args.check == "group_compose_freshness":
        return repair_group_compose(repo)
    return 2


if __name__ == "__main__":
    sys.exit(main())
