#!/usr/bin/env python3
"""Is the desk phone still a working line, and is its dial plan still the default?

WHY THIS EXISTS
---------------
The T54W at reception has three ways to stop working that nothing in the estate would
notice, and every one of them leaves the handset looking fine:

  * its line stops registering. The phone still shows the account and the desks still
    ring each other in the browser, while a caller hears nothing at all;
  * the file it fetches by MAC (`/provision/<mac>.cfg` on the terminals console)
    carries an empty SIP server or password. The handset ignores a key it cannot use
    and keeps the config it already has, so the console reports success and the next
    factory reset leaves a phone that cannot register;
  * a dial-plan rewrite (`dialplan.`/`digitmap`) is put back on the handset, so the
    number a person types is not the number the switch receives.

The handset is the authority for the file it is served and for its own dial plan; the
switch is the authority for whether the registration is real. Both are read here, and
a disagreement names the side that has it wrong.

WHAT IT ASSERTS
 1. the served `.cfg` for this MAC has a SIP server, a password and the estate's time
    zone (`--time-zone`, default -5);
 2. the handset reports its line registered (the vendor's own status codes, not a
    truthy value — `3` is "register failed" and reads as true);
 3. the switch lists a contact for that line at the handset's own address, so the
    registration the phone believes in is one the switch can use;
 4. the handset's exported configuration has no dial-plan rewrite.

Exit codes are the estate's: 0 clean, 1 at least one failure, 2 the check could not run.

The handset's web login comes from the terminals console's own environment file
(`/opt/telno-terminals/.env` beside the PBX), read over ssh. There is no default
credential here and this file must never carry one.
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # the estate's shared telemetry contract, beside this file when it is installed
    from estate_check import Audit, Finding, read_host, write_prom  # noqa: E402
    HAVE_TELEMETRY = True
except ImportError:  # a bare copy still has to run: --prom is then simply unavailable
    Audit = Finding = read_host = write_prom = None  # type: ignore[assignment]
    HAVE_TELEMETRY = False

CHECK = "desk_phone"
DEFAULT_PHONE = "192.168.1.10"
DEFAULT_PBX = "192.168.1.53"
DEFAULT_ENGINE = "telno-engine"
DEFAULT_CONSOLE = "http://192.168.1.53:8787"
DEFAULT_CRED_FILE = "/opt/telno-terminals/.env"

#: The vendor's own account-status vocabulary, taken from the console's `view.mjs`,
#: which took it from the phone's bundle (`transAccountStatus`).
REGISTERED = {"2", "5", "11"}
REGISTERING = {"-1", "1", "4", "7", "8", "9", "10"}
FAILED = {"3"}


# ---------------------------------------------------------------- pure helpers (tested)

def parse_env(text: str) -> dict[str, str]:
    """The `KEY=value` pairs of an environment file, quotes and comments stripped."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def account_status(code: str) -> str:
    """`registered` / `registering` / `failed` / `disabled` / `inexistence` / `unknown`."""
    code = str(code if code is not None else "0").strip()
    if code in REGISTERED:
        return "registered"
    if code in FAILED:
        return "failed"
    if code in REGISTERING:
        return "registering"
    if code == "0":
        return "disabled"
    if code == "6":
        return "inexistence"
    return "unknown"


def cfg_values(body: str) -> dict[str, str]:
    """The *effective* value of every `key = value` line: the last one wins.

    The console emits its defaults first and the operator's own settings last, so a
    key can legitimately appear twice and only the second one is what the handset
    keeps.
    """
    values: dict[str, str] = {}
    for line in (body or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def served_problems(body: str, line: str, registrar: str, time_zone: str) -> list[tuple[str, str]]:
    """What is wrong with the file the console hands this MAC, as (code, message) pairs."""
    values = cfg_values(body)
    prefix = f"account.{line}." if f"account.{line}.user_name" in values else "account.1."
    problems: list[tuple[str, str]] = []
    if not values.get(f"{prefix}sip_server.1.address"):
        problems.append((
            "served_no_server",
            f"the served file has an empty {prefix}sip_server.1.address, so the line "
            "registers to nothing; the handset keeps its last config and looks fine",
        ))
    if not values.get(f"{prefix}password"):
        problems.append((
            "served_no_password",
            f"the served file has an empty {prefix}password, so the next fetch or "
            "factory reset leaves a line that cannot register",
        ))
    served_registrar = values.get(f"{prefix}sip_server.1.address", "")
    if registrar and served_registrar and served_registrar != registrar:
        problems.append((
            "served_wrong_server",
            f"the served file points the line at {served_registrar}, not {registrar}",
        ))
    zone = values.get("local_time.time_zone", "")
    if time_zone and zone != time_zone:
        problems.append((
            "served_time_zone",
            f"the served file sets local_time.time_zone = {zone or '(absent)'}, not "
            f"{time_zone}: every call on the handset is stamped in the wrong offset",
        ))
    return problems


def dialplan_keys(body: str) -> list[str]:
    """The dial-plan keys in an exported configuration — any of them means not default."""
    found: list[str] = []
    for line in (body or "").splitlines():
        match = re.match(r"^\s*([A-Za-z0-9_.]*?(?:dialplan|digitmap)[A-Za-z0-9_.]*)\s*=", line, re.I)
        if match:
            found.append(match.group(1))
    return found


def contacts_for(text: str, aor: str) -> list[tuple[str, str]]:
    """`(aor, host)` for every contact in `pjsip show contacts`, in that order."""
    out: list[tuple[str, str]] = []
    for line in (text or "").splitlines():
        match = re.match(r"^\s*Contact:\s+(\S+?)/(?:sips?):[^@\s]+@([0-9.]+)(?::\d+)?\s", line)
        if match:
            out.append((match.group(1), match.group(2)))
    return out


# ------------------------------------------------------------------------ the handset

class PhoneError(RuntimeError):
    pass


class Phone:
    """The handset's JSON API, over its own self-signed certificate."""

    def __init__(self, host: str, user: str, password: str, timeout: int = 12) -> None:
        self.base = f"https://{host}"
        self.user = user
        self.password = password
        self.timeout = timeout
        # Self-signed by design: the handset ships its own certificate and this check
        # reads it from inside the LAN. The console can pin it (PHONE_FINGERPRINT);
        # a check that pinned one would start failing on a firmware update for a
        # reason that is not the estate's, which is the wrong trade here.
        context = ssl._create_unverified_context()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def _request(self, path: str, data: bytes | None = None, content_type: str = "") -> bytes:
        request = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET")
        if content_type:
            request.add_header("Content-Type", content_type)
        request.add_header("Accept", "application/json, text/plain, */*")
        with self.opener.open(request, timeout=self.timeout) as response:
            return response.read()

    def login(self) -> None:
        # The vendor's form calls the password field `pwd`; `password` is answered with
        # `error_username_or_password_is_wrong` and looks like a wrong credential.
        body = urllib.parse.urlencode({"username": self.user, "pwd": self.password}).encode()
        payload = json.loads(self._request("/api/auth/login", body, "application/x-www-form-urlencoded"))
        if payload.get("ret") != "ok":
            raise PhoneError(f"the handset refused the login: {payload.get('error') or payload.get('ret')}")

    def info(self, groups: list[str]) -> dict:
        body = json.dumps({"idlist": groups}).encode()
        payload = json.loads(self._request("/api/common/info", body, "application/json"))
        if payload.get("ret") != "ok":
            raise PhoneError(f"the handset refused /api/common/info: {payload.get('error') or payload.get('ret')}")
        return payload.get("data") or {}

    def export_config(self) -> str:
        # `action=export&type=all` answers with the file itself; the body only has to
        # carry the (empty) token the vendor's page sends.
        body = b"token="
        raw = self._request("/api/diagnosis/cfg/file?action=export&type=all", body,
                            "application/x-www-form-urlencoded")
        return raw.decode("utf-8", "replace")


# ----------------------------------------------------------------------------- the check

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check that the T54W desk phone is registered and on the default dial plan.")
    parser.add_argument("--phone", default=DEFAULT_PHONE, help="handset address (default %(default)s)")
    parser.add_argument("--pbx", default=DEFAULT_PBX, help="engine host, read over ssh (default %(default)s)")
    parser.add_argument("--engine", default=DEFAULT_ENGINE, help="engine container on that host")
    parser.add_argument("--console", default=DEFAULT_CONSOLE,
                        help="terminals console that serves the MAC file (default %(default)s)")
    parser.add_argument("--mac", default="805E0C9D6C8D",
                        help="the handset's MAC, as the console file name uses it (default %(default)s)")
    parser.add_argument("--line", default="101", help="the account slot the line is on (default %(default)s)")
    parser.add_argument("--registrar", default=DEFAULT_PBX, help="the SIP server the line belongs to")
    parser.add_argument("--time-zone", default="-5", help="the estate's local_time.time_zone (default %(default)s)")
    parser.add_argument("--cred-file", default=DEFAULT_CRED_FILE,
                        help="the console's environment file, read over ssh (default %(default)s)")
    parser.add_argument("--ssh-key")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here")
    args = parser.parse_args(argv)

    audit = Audit() if HAVE_TELEMETRY else None

    def add(code: str, level: str, message: str) -> None:
        if audit is not None:
            audit.findings.append(Finding(code=code, level=level, message=message))

    def publish(ran_ok: bool) -> None:
        if args.prom and HAVE_TELEMETRY:
            write_prom(args.prom, CHECK, audit, ran_ok)
        elif args.prom:
            print("check-t54w-phone: --prom needs estate_check.py beside this file", file=sys.stderr)

    def host(command: str) -> str:
        if not HAVE_TELEMETRY:
            raise RuntimeError("estate_check.py is not beside this check")
        return read_host(args.pbx, args.pbx, command)

    def could_not_run(code: str, message: str) -> int:
        print(f"FAIL  {'setup':24} {message}", file=sys.stderr)
        add(code, "fail", message)
        publish(False)
        return 2

    # 1. The file the console serves this handset.
    try:
        served = urllib.request.urlopen(
            f"{args.console.rstrip('/')}/provision/{args.mac.upper()}.cfg", timeout=15
        ).read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as error:
        return could_not_run("served_unreadable",
                             f"could not read the file {args.console} serves for {args.mac}: {error}")

    problems = served_problems(served, args.line, args.registrar, args.time_zone)
    for code, message in problems:
        print(f"FAIL  {'served':24} {message}")
        add(code, "fail", message)
    if not problems:
        print(f"PASS  {'served':24} a server, a password and time zone {args.time_zone}")

    # 2. Its credentials — the console's own, never a copy in this repository.
    try:
        env = parse_env(host(f"cat {args.cred_file}"))
    except Exception as error:  # noqa: BLE001
        return could_not_run("credential_unreadable",
                             f"could not read {args.cred_file} on {args.pbx}: {error}")
    user = env.get("PHONE_USER", "")
    password = env.get("PHONE_PASS", "")
    if not user or not password:
        return could_not_run("credential_missing",
                             f"{args.cred_file} on {args.pbx} has no PHONE_USER/PHONE_PASS")

    # 3. What the handset says about its line.
    phone = Phone(args.phone, user, password)
    try:
        phone.login()
        info = phone.info(["account"])
    except (PhoneError, urllib.error.URLError, OSError, ValueError) as error:
        return could_not_run("phone_unreachable", f"{args.phone} did not answer its API: {error}")

    slots = info.get("account.info") if isinstance(info.get("account.info"), list) else []

    def is_our_line(row: dict) -> bool:
        # The slot's `id` is the account number (1..16); the extension is what the line
        # is known by. Either may be what the operator passed as `--line`.
        names = {str(row.get(key, "")).strip() for key in ("id", "userName", "authName", "label")}
        return str(args.line) in names

    slot = next((row for row in slots if is_our_line(row)), None)
    if slot is None:
        add("line_absent", "fail", f"{args.phone} has no account in slot {args.line}")
        print(f"FAIL  {'line':24} no account in slot {args.line}")
    else:
        state = account_status(slot.get("status"))
        extension = str(slot.get("userName") or "").strip()
        if state == "registered":
            print(f"PASS  {'line':24} slot {args.line} ({extension}) reported registered")
        else:
            add("line_not_registered", "fail",
                f"slot {args.line} ({extension or 'no extension'}) is {state} "
                f"(status {slot.get('status')}), so calls to and from this handset do not work")
            print(f"FAIL  {'line':24} slot {args.line} is {state} (status {slot.get('status')})")

    # 4. What the switch says about the same line. The phone believing it is registered
    #    is not the same thing: a contact that expired on the switch reads exactly so.
    try:
        contacts = contacts_for(host(f"docker exec {args.engine} asterisk -rx 'pjsip show contacts'"),
                                args.line)
    except Exception as error:  # noqa: BLE001
        return could_not_run("contacts_unreadable", f"could not list contacts on {args.pbx}: {error}")
    mine = [entry for entry in contacts if entry[0] == str(args.line)]
    at_phone = [entry for entry in mine if entry[1] == args.phone]
    if at_phone:
        print(f"PASS  {'contact':24} the switch holds {args.line} at {args.phone}")
    elif mine:
        add("contact_elsewhere", "warn",
            f"{args.line} is held by {mine[0][1]}, not {args.phone}: the handset is not the "
            "device answering that line")
        print(f"WARN  {'contact':24} {args.line} is held by {mine[0][1]}, not {args.phone}")
    else:
        add("contact_missing", "fail",
            f"the switch lists no contact for {args.line}: the registration the handset "
            "reports did not reach it, or it expired")
        print(f"FAIL  {'contact':24} no contact for {args.line} on {args.pbx}")

    # 5. The handset's own dial plan. The export is the only place the phone will say.
    try:
        exported = phone.export_config()
    except (PhoneError, urllib.error.URLError, OSError, ValueError) as error:
        return could_not_run("config_unreadable", f"{args.phone} would not export its config: {error}")
    rewrites = dialplan_keys(exported)
    if rewrites:
        add("dialplan_override", "fail",
            f"the handset carries a dial-plan rewrite ({', '.join(sorted(set(rewrites)))}): "
            "numbers are not dialled as typed")
        print(f"FAIL  {'dial plan':24} {', '.join(sorted(set(rewrites)))}")
    else:
        print(f"PASS  {'dial plan':24} default — no dialplan/digitmap keys in the export")

    print()
    if audit is not None:
        print(f"check-t54w-phone: {len(audit.failures)} failure(s), "
              f"{len(audit.warnings)} warning(s)")
    publish(True)
    return 0 if audit is None or audit.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
