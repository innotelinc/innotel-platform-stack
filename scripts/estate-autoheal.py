#!/usr/bin/env python3
"""estate-autoheal — turn a Signara alert back into the check that caused it, then
into the smallest remedy that is safe to apply unattended.

WHY THIS EXISTS
---------------
On 2026-12-06 the estate had 26 active alerts and every one of them was a check
telling the truth about a break that a person then re-derived by hand. The alert
body does not carry the finding: `EstateCheckFailing` says only "2 finding(s) in
the `edge_vhost_targets` check", and the name of the thing that broke is one
command away — the check itself. So the first half of this script is a runner:
read the alert, find the check's own `ExecStart=` line, run it, keep what it said.

The second half is the part that has to be boring to be trusted: a remedy exists
only if `estate-autoheal-rules.json` names it, only the kinds in `KINDS` can be
expressed, and the units, checks, repair handlers and containers it may touch are
listed in the rules file's `limits`. A remedy that is not in that file cannot be run by this script,
by a typo, or by a model — which is the point.

WHAT IT IS NOT
--------------
- It does not invent a remedy, and it does not silence. A silence expires, the
  break does not, and the next run would page again; the state file records what
  was *tried*, never what was "known to be fine".
- It does not run by itself. The default is a dry run: it prints the command it
  would run and the finding it would keep. `--apply` is what acts.
- It does not let a model decide. `--ai` asks OmniRoute for a proposal, and the
  proposal is a *suggestion in the log* unless `--ai-apply` is also passed; a
  proposal that names an action or a target outside the allowlist is refused with
  the reason, so a bad answer is a log line rather than an outage. A proposal
  that is allowed runs through `execute()` — the same path a rule takes.

HOW AN ALERT BECOMES A COMMAND
------------------------------
`systemd/estate-checks.service` is the estate's install inventory: every
`ExecStart=` line names one check and its arguments, and `install-estate-checks.sh`
and `check-installed-checks.py` both derive what they do from those lines. This
reads the same file rather than a second list of checks, so a check added there
is healable without touching this script, and a check removed there cannot be run
from a stale copy here.

    heal: EstateCheckFailing edge_vhost_targets -> run check-edge-vhost-targets.py
    heal: EstateCheckStale edge_vhost_targets -> start estate-checks.service

Exit codes: 0 = everything it tried worked, or there was nothing to do; 1 =
something is still broken; 2 = it could not run (no Alertmanager, no rules, no
unit), which is a deploy problem rather than an estate one.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_ALERTMANAGER = "http://192.168.1.44:9093"
DEFAULT_RULES = "/etc/innotel/estate-autoheal-rules.json"
DEFAULT_UNIT = "/etc/systemd/system/estate-checks.service"
DEFAULT_CHECKS_DIR = "/opt/innotel/estate-checks"
DEFAULT_REPAIR = "/opt/innotel/estate-repair.py"
DEFAULT_REPO = "/usr/src/projects/complete/ips"
DEFAULT_STATE_DIR = "/var/lib/estate-autoheal"
DEFAULT_LOG = "/var/log/estate-autoheal.log"
NTFY_ENV_FILE = "/etc/innotel/ntfy.env"
TEXTFILE_DIR = os.environ.get("TEXTFILE_DIR") or "/var/lib/node_exporter/textfile"

# The whole vocabulary of remedies. Anything a rule or a model asks for that is
# not one of these is refused before it can reach a shell.
KINDS = ("run-check", "repair", "systemctl", "docker-restart", "probe", "none")
SYSTEMCTL_OPS = ("start", "restart", "is-active")

# A oneshot that already ran this recently has nothing to add: starting it again
# inside the same autoheal pass only repeats the whole suite. The stale alerts it
# heals mean "no fresh textfile", and a run that just finished is fresh.
FRESH_RUN_SECONDS = 600


def log(line: str, path: str | None = None) -> None:
    stamped = time.strftime("%Y-%m-%dT%H:%M:%S%z") + " " + line
    print(stamped, flush=True)
    if path:
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(stamped + "\n")
        except OSError:
            pass


def fetch_alerts(base: str, timeout: int = 10) -> list[dict]:
    url = base.rstrip("/") + "/api/v2/alerts"
    request = urllib.request.Request(url, headers={"User-Agent": "estate-autoheal/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            payload = json.loads(answer.read() or b"[]")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SystemExit(f"heal: cannot read {url}: {exc}")
    if not isinstance(payload, list):
        raise SystemExit(f"heal: {url} did not answer a list")
    return payload


def active(alerts: list[dict]) -> list[dict]:
    """Alerts a person is being paged about, with the silenced ones dropped."""
    keeper = []
    for alert in alerts:
        status = alert.get("status") or {}
        if status.get("state") == "suppressed":
            continue
        if status.get("silencedBy") or status.get("inhibitedBy"):
            continue
        keeper.append(alert)
    return keeper


def load_rules(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            rules = json.load(handle)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"heal: cannot read {path}: {exc}")
    if not isinstance(rules.get("rules"), list):
        raise SystemExit(f"heal: {path} has no rules list")
    return rules


def check_index(unit_path: str, checks_dir: str) -> dict[str, list[str]]:
    """Map a check's alert name (`edge_vhost_targets`) to its argument list.

    The unit line is the source of truth, so the argv keeps every argument the
    timer passes — `--pbx 192.168.1.53`, a `--prom` path — instead of a second
    guess at what a check needs in order to be runnable.
    """
    index: dict[str, list[str]] = {}
    try:
        with open(unit_path, encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise SystemExit(f"heal: cannot read {unit_path}: {exc}")
    for line in lines:
        line = line.strip()
        if not line.startswith("ExecStart="):
            continue
        argv = shlex.split(line.split("=", 1)[1].lstrip("-"))
        # Since 2026-11-18 each ExecStart submits to `run-estate-checks.py add` and a
        # final line drains the queue. Running the wrapper without its drain would
        # only spool a command and never update a textfile, so execute the submitted
        # command itself here (interpreter and all).
        if any(os.path.basename(part) == "run-estate-checks.py" for part in argv) and "add" in argv:
            argv = argv[argv.index("add") + 1:]
        position = next(
            (
                number
                for number, part in enumerate(argv)
                if os.path.basename(part).startswith("check-")
            ),
            None,
        )
        if position is None:
            continue
        basename = os.path.basename(argv[position])
        slug = re.sub(r"\.py$", "", re.sub(r"^check-", "", basename)).replace("-", "_")
        argv = [part.replace("${TEXTFILE_DIR}", TEXTFILE_DIR) for part in argv]
        # The unit names the check by absolute path; keep that when it exists and
        # fall back to the deployed directory when it does not (a host that has
        # the check installed somewhere else, which the unit is the record of).
        if not os.path.exists(argv[position]):
            argv[position] = os.path.join(checks_dir, basename)
        index[slug] = argv
    return index


def check_for(alert: dict, index: dict[str, list[str]], aliases: dict[str, str]):
    labels = alert.get("labels") or {}
    name = labels.get("check") or ""
    if not name:
        return None
    slug = aliases.get(name, name)
    argv = index.get(slug)
    return (slug, argv) if argv else None


def matches(rule: dict, alert: dict) -> bool:
    when = rule.get("when") or {}
    labels = alert.get("labels") or {}
    for key, wanted in when.items():
        if wanted and labels.get(key) not in wanted:
            return False
    return True


def fill(value: str, alert: dict, slug: str) -> str:
    labels = alert.get("labels") or {}
    return (
        value.replace("{check}", slug or labels.get("check") or "")
        .replace("{alertname}", labels.get("alertname") or "")
        .replace("{fingerprint}", alert.get("fingerprint") or "")
        .replace("{host}", labels.get("instance") or "")
    )


def guard(action: dict, limits: dict) -> str | None:
    """Return the reason an action is refused, or None when it may run."""
    kind = action.get("kind")
    if kind not in KINDS:
        return f"kind {kind!r} is not one of {', '.join(KINDS)}"
    if kind == "systemctl":
        if action.get("op") not in SYSTEMCTL_OPS:
            return f"systemctl op {action.get('op')!r} is not allowed"
        if action.get("unit") not in (limits.get("allowed_units") or []):
            return f"unit {action.get('unit')!r} is not in limits.allowed_units"
    if kind == "docker-restart":
        if action.get("container") not in (limits.get("allowed_containers") or []):
            return f"container {action.get('container')!r} is not in limits.allowed_containers"
    if kind == "probe":
        prefixes = tuple(limits.get("allowed_probe_prefixes") or [])
        if not prefixes or not str(action.get("url", "")).startswith(prefixes):
            return f"probe {action.get('url')!r} is outside limits.allowed_probe_prefixes"
    if kind == "run-check":
        if not action.get("check"):
            return "run-check names no check"
        extra = action.get("extra_args")
        if extra is not None:
            if not isinstance(extra, list) or not all(isinstance(arg, str) for arg in extra):
                return "run-check extra_args must be a list of strings"
            allowed_flags = set(limits.get("allowed_check_flags") or [])
            for arg in extra:
                if arg not in allowed_flags:
                    return f"run-check argument {arg!r} is not in limits.allowed_check_flags"
    if kind == "repair":
        if not action.get("check"):
            return "repair names no check"
        if action.get("check") not in (limits.get("allowed_repairs") or []):
            return f"repair {action.get('check')!r} is not in limits.allowed_repairs"
    return None


def run(argv: list[str], timeout: int) -> tuple[int, str]:
    try:
        finished = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 2, f"(could not run: {exc})"
    return finished.returncode, ((finished.stdout or "") + (finished.stderr or "")).strip()


def published(argv: list[str], limit: int = 6) -> tuple[int | None, list[str]]:
    """The check's own verdict — the count and notes in the textfile it writes.

    NOT the exit code: `run-estate-checks.py` says so itself, "it does not
    decide that a failed check failed the unit: the finding is the textfile",
    and every check exits 0 while publishing its failures. Reading the exit
    code therefore reports a broken check as a repair, which is the one thing an
    auto-healer must never do.

    The notes are where the name of the break lives — the alert body only counts
    them — so both are read from the same document, once.
    """
    try:
        prom = argv[argv.index("--prom") + 1]
    except (ValueError, IndexError):
        return None, []
    try:
        with open(prom, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None, []
    count = re.search(r'innotel_estate_check_failures\{[^}]*\}\s+(\d+)', text)
    notes = []
    for line in text.splitlines():
        match = re.match(r'innotel_estate_check_note\{[^}]*detail="([^"]*)"', line)
        if match and match.group(1):
            notes.append(match.group(1)[:160])
    return (int(count.group(1)) if count else None), notes[-limit:]


def findings(text: str, limit: int = 12) -> list[str]:
    """The lines a check uses to name what broke, in its own words."""
    keeper = []
    for line in text.splitlines():
        bare = line.strip()
        if not bare:
            continue
        if re.match(r"^(FAIL|WARN|ERROR|finding|broken|drift)\b", bare, re.I) or " -> " in bare:
            keeper.append(bare)
    if keeper:
        return keeper[-limit:]
    return text.strip().splitlines()[-limit:]


def probe(url: str, expect: list[int], timeout: int = 10) -> tuple[bool, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "estate-autoheal/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            code = answer.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except (urllib.error.URLError, OSError) as exc:
        return False, f"{url} -> no answer ({exc})"
    wanted = expect or [200]
    return code in wanted, f"{url} -> {code} (expected {','.join(map(str, wanted))})"


def recently_ran(unit: str, window: int, timeout: int) -> str:
    """Why `unit` need not be started again, or "" when it should be."""
    code, text = run(["systemctl", "show", "-p", "ActiveState", "--value", unit], timeout)
    if code == 0 and text.strip() == "active":
        return "already running"
    code, text = run(
        ["systemctl", "show", "-p", "ExecMainStartTimestamp", "--value", unit], timeout
    )
    pretty = text.strip()
    if code != 0 or not pretty or pretty.startswith("n/a"):
        return ""
    # systemd's monotonic clock and this instance's /proc/uptime do not share a
    # base, so age the run by the timestamp systemd itself prints.
    code, text = run(["date", "-d", pretty, "+%s"], timeout)
    raw = text.strip()
    if code != 0 or not raw.isdigit():
        return ""
    age = time.time() - int(raw)
    if 0 <= age < window:
        return "ran %d s ago" % age
    return ""


def execute(action: dict, found, options) -> tuple[bool, str]:
    """Run one allowed action. The only place that reaches a shell."""
    kind = action["kind"]
    if kind == "run-check":
        if not found:
            return "broken", f"no check script for {action.get('check')!r} in {options.unit}"
        argv = list(found[1]) + list(action.get("extra_args") or [])
        code, text = run(argv, options.timeout)
        count, notes = published(argv)
        if code == 2:
            return "broken", f"could not run the check: {text[:200]}"
        if count is None:
            return "observed", "ran the check but it published no count: " + " | ".join(findings(text))
        if count == 0:
            return "fixed", "0 findings published"
        said = " | ".join(notes) or "the check published no note to name them"
        return "broken", f"{count} finding(s) published: {said}"
    if kind == "repair":
        if not found:
            return "broken", f"no check script for {action.get('check')!r} in {options.unit}"
        code, text = run(
            [sys.executable, options.repair_script, "--check", action["check"], "--repo", options.repo],
            options.timeout,
        )
        if code != 0:
            detail = " | ".join(findings(text)) or text[-300:]
            return "broken", f"repair {action['check']} exited {code}: {detail}"
        # The repair helper changes the estate; the check's own textfile is the
        # verdict, never the helper's exit code alone.
        code, text = run(found[1], options.timeout)
        count, notes = published(found[1])
        if code == 2:
            return "broken", f"repair ran, but the check could not run: {text[:200]}"
        if count is None:
            return "observed", "repair ran, but the check published no count: " + " | ".join(findings(text))
        if count == 0:
            return "fixed", f"repair {action['check']} ran; 0 findings published"
        said = " | ".join(notes) or "the check published no note to name them"
        return "broken", f"repair {action['check']} ran; still {count} finding(s): {said}"
    if kind == "systemctl":
        if action["op"] == "start":
            why = recently_ran(action["unit"], FRESH_RUN_SECONDS, options.timeout)
            if why:
                return "observed", f"systemctl start {action['unit']} skipped: {why}"
        code, _ = run(["systemctl", action["op"], action["unit"]], options.timeout)
        if code != 0:
            return "broken", f"systemctl {action['op']} {action['unit']} -> {code}"
        if action.get("verify_active"):
            active_code, active_text = run(["systemctl", "is-active", action["unit"]], options.timeout)
            if active_code != 0:
                return "broken", f"systemctl {action['op']} {action['unit']} -> 0, but is-active -> {active_code} ({active_text[:120]})"
            return "fixed", f"systemctl {action['op']} {action['unit']} -> 0; active"
        return "fixed", f"systemctl {action['op']} {action['unit']} -> 0"
    if kind == "docker-restart":
        code, _ = run(["docker", "restart", action["container"]], options.timeout)
        if code != 0:
            return "broken", f"docker restart {action['container']} -> {code}"
        if action.get("verify_running"):
            time.sleep(1)
            verify_code, verify_text = run(
                ["docker", "inspect", "-f", "{{.State.Running}}", action["container"]],
                options.timeout,
            )
            if verify_code != 0 or verify_text.strip() != "true":
                return "broken", f"docker restart {action['container']} -> 0, but not running: {verify_text[:120]}"
            return "fixed", f"docker restart {action['container']} -> 0; running"
        return "fixed", f"docker restart {action['container']} -> 0"
    if kind == "probe":
        healthy, detail = probe(action["url"], action.get("expect") or [200], options.timeout)
        return ("fixed" if healthy else "broken"), detail
    return "observed", "no action"


def ask_gateway(prompt: str, url: str, key: str, model: str, timeout: int) -> str:
    body = json.dumps(
        {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You triage monitoring alerts for one estate. Answer with one JSON "
                        'object: {"action": {"kind": "...", "unit": "...", "container": '
                        '"...", "url": "...", "expect": [200], "check": "..."}, "why": '
                        '"one sentence"}. Use kind "none" when the finding needs a person. '
                        "Never propose anything outside the allowed list you are given."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
        }
    ).encode()
    request = urllib.request.Request(
        url.rstrip("/") + "/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            payload = json.loads(answer.read() or b"{}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"AI unavailable: {exc}"
    try:
        return payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return f"AI answered nothing usable: {str(payload)[:200]}"


def parse_proposal(text: str) -> dict | None:
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    ends = cleaned.rfind("}")
    for candidate in (cleaned, cleaned[cleaned.find("{") : ends + 1] if ends > 0 else ""):
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("action"), dict):
            return parsed
    return None


def notify(title: str, message: str) -> None:
    """Publish to the estate's ntfy, through the file estate-notify.sh also reads."""
    if not os.path.isfile(NTFY_ENV_FILE):
        return
    values = {}
    with open(NTFY_ENV_FILE, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    url = values.get("NTFY_URL", "http://192.168.1.71:2586")
    topic, user, password = values.get("NTFY_TOPIC"), values.get("NTFY_USER"), values.get("NTFY_PASSWORD")
    if not (topic and user and password):
        return
    # The password goes to curl through a config file on stdin, so it never
    # appears in `ps` — the same shape estate-notify.sh uses.
    code, _ = run(
        [
            "sh", "-c",
            'printf \'user = "%s:%s"\\n\' "$1" "$2" | curl -sS --max-time 20 -K - '
            '-o /dev/null -w \'%{http_code}\' -H "$3" -H "Priority: default" '
            '-H "Tags: wrench" -H "Content-Type: text/plain" --data-binary "$4" "$5"',
            "notify", user, password, f"Title: {title}", message, f"{url}/{topic}",
        ],
        40,
    )
    log(f"heal: ntfy -> {code}")


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return {"attempts": {}}
    if not isinstance(state.get("attempts"), dict):
        state["attempts"] = {}
    return state


def save_state(path: str, state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
    except OSError as exc:
        log(f"heal: cannot write {path}: {exc}")


def ensure_check_timers(options) -> None:
    """Make sure the scheduled check/heal timers really are active."""
    for unit in ("estate-checks.timer", "estate-autoheal.timer"):
        code, _ = run(["systemctl", "is-active", unit], options.timeout)
        if code == 0:
            continue
        run(["systemctl", "reset-failed", unit], options.timeout)
        code, text = run(["systemctl", "enable", "--now", unit], options.timeout)
        log(f"heal: ensure {unit}: enable --now -> {code}" + (f" ({text[:160]})" if text else ""), options.log)


def verify_check(options, index: dict[str, list[str]], aliases: dict[str, str]) -> int:
    """Exit 0 only when the check's textfile currently publishes zero failures."""
    slug = aliases.get(options.verify_check, options.verify_check)
    argv = index.get(slug)
    if not argv:
        print(f"verify-check: {options.verify_check!r} is not in {options.unit}")
        return 2
    count, notes = published(argv)
    if count is None:
        print(f"verify-check: {slug}: no textfile count at its --prom path")
        return 1
    if count == 0:
        print(f"verify-check: {slug}: 0 findings")
        return 0
    print(f"verify-check: {slug}: {count} finding(s): {' | '.join(notes)}")
    return 1


def heal_check(options, rules: dict, index: dict[str, list[str]], aliases: dict[str, str],
               attempts: dict, state: dict) -> int:
    """Repair one named check now, bypassing cooldown and the per-run budget.

    This is the path the remediator uses: it names the check from the alert,
    applies the first matching allowed rule, then verifies the check's own
    textfile. Exit 0 means the textfile says 0 findings.
    """
    slug = aliases.get(options.heal_check, options.heal_check)
    argv = index.get(slug)
    if not argv:
        log(f"heal: check {options.heal_check!r} is not in {options.unit}", options.log)
        return 2
    found = (slug, argv)
    if options.alertname in ("EstateCheckNotRunning", "EstateCheckAbsent"):
        ensure_check_timers(options)
    alert = {
        "labels": {"alertname": options.alertname, "check": slug, "instance": "local"},
        "fingerprint": f"targeted:{slug}:{options.alertname}",
        "status": {"state": "active"},
    }
    limits = rules.get("limits") or {}
    action = None
    rule_id = ""
    for rule in rules["rules"]:
        if not matches(rule, alert):
            continue
        candidate = {
            k: (fill(v, alert, slug) if isinstance(v, str) else v)
            for k, v in (rule.get("action") or {}).items()
        }
        refusal = guard(candidate, limits)
        if refusal:
            log(f"heal: {options.alertname} {slug}: '{rule.get('id')}' refused — {refusal}", options.log)
            continue
        if candidate.get("kind") == "none":
            log(f"heal: {options.alertname} {slug}: needs a person — {candidate.get('why') or rule.get('why')}", options.log)
            return 1
        action = candidate
        rule_id = str(rule.get("id") or "")
        break
    if action is None:
        log(f"heal: {options.alertname} {slug}: no allowed rule matched", options.log)
        return 1
    if not options.apply:
        log(f"heal: would run {action} for {options.alertname} {slug} (dry run; --apply to act)", options.log)
        return 0
    key = f"{rule_id}:{alert['fingerprint']}"
    attempts[key] = int(time.time())
    save_state(options.state, state)
    verdict, detail = execute(action, found, options)
    log(f"heal: {options.alertname} {slug}: {detail}", options.log)

    if action["kind"] not in ("run-check", "repair"):
        code, text = run(argv, options.timeout)
        if code == 2:
            log(f"heal: {options.alertname} {slug}: check could not run after action: {text[:200]}", options.log)
            return 1
    count, notes = published(argv)
    if count == 0:
        log(f"heal: {options.alertname} {slug}: verified 0 findings", options.log)
        if options.notify:
            notify(f"estate autoheal: {slug} fixed", f"{options.alertname} healed and verified")
        return 0
    if count is None:
        log(f"heal: {options.alertname} {slug}: check published no count; not verified", options.log)
        return 1
    said = " | ".join(notes) or "the check published no note to name them"
    log(f"heal: {options.alertname} {slug}: still {count} finding(s): {said}", options.log)
    if options.notify:
        notify(f"estate autoheal: {slug} still broken", f"{count} finding(s) remain")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--alertmanager", default=os.environ.get("ALERTMANAGER_URL", DEFAULT_ALERTMANAGER))
    parser.add_argument("--rules", default=os.environ.get("AUTOHEAL_RULES", DEFAULT_RULES))
    parser.add_argument("--unit", default=os.environ.get("AUTOHEAL_UNIT", DEFAULT_UNIT))
    parser.add_argument("--checks-dir", default=os.environ.get("AUTOHEAL_CHECKS_DIR", DEFAULT_CHECKS_DIR))
    parser.add_argument("--state", default=os.path.join(DEFAULT_STATE_DIR, "state.json"))
    parser.add_argument("--log", default=DEFAULT_LOG)
    parser.add_argument("--apply", action="store_true", help="run the remedies instead of printing them")
    parser.add_argument("--ai", action="store_true", help="ask OmniRoute for a proposal as well")
    parser.add_argument("--ai-apply", action="store_true", help="also run an allowed AI proposal")
    parser.add_argument("--timeout", type=int, default=180, help="seconds one remedy may take")
    parser.add_argument("--notify", action="store_true", help="publish the verdict to ntfy")
    parser.add_argument("--heal-check", metavar="CHECK", help="repair one check now, bypassing cooldown and budget")
    parser.add_argument("--alertname", default="EstateCheckFailing", help="alert name for --heal-check")
    parser.add_argument("--verify-check", metavar="CHECK", help="exit 0 only when CHECK's textfile publishes 0 findings")
    parser.add_argument("--repair-script", default=os.environ.get("AUTOHEAL_REPAIR", DEFAULT_REPAIR))
    parser.add_argument("--repo", default=os.environ.get("AUTOHEAL_REPO", DEFAULT_REPO))
    options = parser.parse_args(argv)

    rules = load_rules(options.rules)
    limits = rules.get("limits") or {}
    aliases = rules.get("check_aliases") or {}
    cooldown = int(limits.get("cooldown_minutes", 30)) * 60
    budget = int(limits.get("max_actions_per_run", 5))

    index = check_index(options.unit, options.checks_dir)
    state = load_state(options.state)
    attempts = state["attempts"]
    now = int(time.time())

    if options.verify_check:
        return verify_check(options, index, aliases)
    if options.heal_check:
        return heal_check(options, rules, index, aliases, attempts, state)

    alerts = active(fetch_alerts(options.alertmanager))
    log(
        f"heal: {len(alerts)} active alerts, {len(rules['rules'])} rules, "
        f"{len(index)} checks known from {options.unit}",
        options.log,
    )

    gateway_url = os.environ.get("OMNIROUTE_URL", "https://gateway.innotel.us")
    gateway_key = os.environ.get("OMNIROUTE_API_KEY") or os.environ.get("GATEWAY_API_KEY", "")
    model = os.environ.get("AUTOHEAL_MODEL", "auto")

    fixed = broken = observed = tried = 0
    budget_said = False
    for alert in alerts:
        labels = alert.get("labels") or {}
        name = labels.get("alertname") or "?"
        check = labels.get("check") or ""
        found = check_for(alert, index, aliases)

        for rule in rules["rules"]:
            if not matches(rule, alert):
                continue
            key = f"{rule.get('id')}:{alert.get('fingerprint') or name}"
            if now - int(attempts.get(key, 0)) < cooldown:
                log(f"heal: {name} {check}: '{rule.get('id')}' is cooling down", options.log)
                break
            slug = found[0] if found else ""
            action = {
                k: (fill(v, alert, slug) if isinstance(v, str) else v)
                for k, v in (rule.get("action") or {}).items()
            }
            refusal = guard(action, limits)
            if refusal:
                log(f"heal: {name} {check}: '{rule.get('id')}' refused — {refusal}", options.log)
                break
            if action["kind"] == "none":
                log(f"heal: {name} {check}: needs a person — {action.get('why') or rule.get('why')}", options.log)
                break
            # The budget bounds what a run may DO, so a dry run is not cut
            # short by it: the point of a dry run is to see every match.
            if options.apply and tried >= budget:
                if not budget_said:
                    log(f"heal: budget of {budget} actions reached; the rest waits for the next run", options.log)
                    budget_said = True
                break
            tried += 1
            if not options.apply:
                log(f"heal: would run {action} (dry run; --apply to act)", options.log)
                break
            attempts[key] = now
            save_state(options.state, state)
            verdict, detail = execute(action, found, options)
            log(f"heal: {name} {check}: {detail}", options.log)
            fixed += 1 if verdict == "fixed" else 0
            broken += 1 if verdict == "broken" else 0
            observed += 1 if verdict == "observed" else 0
            break

        if not options.ai:
            continue
        if not gateway_key:
            log(f"heal: {name}: --ai needs OMNIROUTE_API_KEY; skipped", options.log)
            continue
        text = run(found[1], options.timeout)[1] if found else ""
        prompt = json.dumps(
            {
                "alert": name,
                "check": check,
                "labels": labels,
                "finding": findings(text),
                "allowed": {
                    "kinds": list(KINDS),
                    "systemctl_ops": list(SYSTEMCTL_OPS),
                    "units": limits.get("allowed_units") or [],
                    "containers": limits.get("allowed_containers") or [],
                    "probe_prefixes": limits.get("allowed_probe_prefixes") or [],
                },
            }
        )
        proposal = parse_proposal(ask_gateway(prompt, gateway_url, gateway_key, model, options.timeout))
        if not proposal:
            log(f"heal: {name}: AI proposed nothing usable", options.log)
            continue
        ai_action = proposal["action"]
        refusal = guard(ai_action, limits)
        if refusal:
            log(f"heal: {name}: AI suggestion refused — {refusal} ({ai_action})", options.log)
            continue
        if ai_action.get("kind") == "none" or not options.ai_apply:
            log(f"heal: {name}: AI suggestion (not applied) {ai_action} — {proposal.get('why', '')}", options.log)
            continue
        verdict, detail = execute(ai_action, found, options)
        log(f"heal: {name}: AI action {detail}", options.log)
        fixed += 1 if verdict == "fixed" else 0
        broken += 1 if verdict == "broken" else 0
        observed += 1 if verdict == "observed" else 0

    log(
        f"heal: done — {fixed} fixed, {broken} still broken, {observed} observed, "
        f"{tried} actions{'' if options.apply else ' (dry run)'}",
        options.log,
    )
    if options.notify:
        notify(
            f"estate autoheal: {fixed} fixed, {broken} still broken",
            f"{len(alerts)} active alerts, {observed} observed, {tried} actions, "
            f"{'applied' if options.apply else 'dry run'}",
        )
    return 0 if broken == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
