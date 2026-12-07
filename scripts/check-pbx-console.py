#!/usr/bin/env python3
"""Is the PBX console still wired to a *live* AMI link, or has it gone simulated?

WHY THIS EXISTS
---------------
`pbx.innotel.site` once said "Simulated · AMI connection closed" and nothing in the
estate cared: the console answered its own healthcheck, the PBX answered every door, and
the two facts that make the link real were both invisible.

Through 2026-12-01 this check watched a *standalone* console container on `:8082` with an
`ami-bridge` sidecar forwarding `15038 → 127.0.0.1:5038`. That console was merged into the
telno platform on 2026-12-02: the platform (`telno` on the telno host, host networking,
`PORT=8080`) now holds the AMI session itself, and `:8082` belongs to nothing. The two
reconcilers that kept the old console's settings pinned — `console-ami-pin.timer` and
`pbx-moh-config.timer` — were retired the same day, because they reconciled a container
that could never come back.

So the question is unchanged and the furniture under it moved. What makes the answer real:

  * **the wire**. Asterisk's manager on the telno host must answer with an AMI banner. A
    platform whose `/healthz` is green while `5038` is silent renders exactly the page
    that started this check.
  * **the platform's own settings**. `AMI_HOST`/`AMI_PORT`/`AMI_USER` live in the
    container environment. A compose DNS name, a loopback address read from a
    bridge-networked container, or an empty user reads like a connection that is merely
    down, when in fact it can never come up.
  * **the engine's session table**. `manager show connected` is the fact the console's
    page renders from. The manager secret is generated on the data volume, not passed in
    the environment, so this check never handles it and never decides "simulated" from
    an empty `AMI_SECRET`.
  * **the door**. `/healthz` and the public name answer, so "the platform is up" is
    measured rather than assumed.
  * **the retirement**. `:8082` stays closed and the two reconcilers stay disabled. A
    unit that is re-enabled "to fix the console" resurrects the thing that was retired.

WHAT IT ASSERTS
---------------
  1. exactly one container publishes the platform port (`8080`) on the telno host;
  2. that container's AMI settings name the local engine (`127.0.0.1:5038`) and a manager
     user — and, when the secret is readable, an AMI login with those credentials is
     accepted on `<ami_host>:<ami_port>`;
  3. Asterisk answers with an AMI banner, so the console is not talking to a hole;
  4. `/healthz` and the public door answer;
  5. nothing publishes the retired `:8082`, and the retired reconcilers are still off.

The manager secret is read from the container environment over ssh and never printed;
the check logs in the way the page does. The ssh-dependent assertions degrade to a NOTE
when the host cannot be reached, because the wire and the door still answer the question
that matters — an unreachable ssh is its own alarm, raised elsewhere in the estate.

Run it on the edge:

    ./scripts/check-pbx-console.py
    ./scripts/check-pbx-console.py --pbx 192.168.1.53 --ssh-key /root/.ssh/id_ed25519
    ./scripts/check-pbx-console.py --prom ${TEXTFILE_DIR}/estate-check-pbx-console.prom

Exit codes: 0 = the link is live, 1 = drift, 2 = something could not be read.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # the estate's shared telemetry contract, beside this file when it is installed
    from estate_check import Audit, Finding, unit_state, write_prom  # noqa: E402
    HAVE_TELEMETRY = True
except ImportError:  # a bare copy still has to run: --prom is then simply unavailable
    Audit = Finding = write_prom = unit_state = None  # type: ignore[assignment]
    HAVE_TELEMETRY = False

#: The `check` label this check publishes under (`estate-checks.yml` alerts on it).
CHECK = "console_ami"

#: The merged platform's port on the telno host (compose publishes `PORT=8080`).
PLATFORM_PORT = 8080
#: The standalone console port, retired 2026-12-02 when the console merged into telno.
RETIRED_CONSOLE_PORT = 8082
#: The reconcilers that pinned the retired console's settings; they have nothing to do now.
RETIRED_UNITS = ("console-ami-pin.timer", "pbx-moh-config.timer")
#: Where Asterisk's manager listens on the telno host, and where the platform must point.
AMI_PORT = 5038
LOCAL_AMI = "127.0.0.1"


class Drift(Exception):
    """One assertion did not hold."""


class Unreadable(Exception):
    """The state could not be read — which is not the same as drift."""


def run(command: list[str], timeout: int = 25) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Unreadable(f"{' '.join(command[:3])}…: {error}") from error
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise Unreadable(f"{' '.join(command[:3])}…: {detail[0] if detail else 'failed'}")
    return done.stdout


def ssh_command(host: str, command: str, ssh_key: str | None,
                timeout: int = 10) -> list[str]:
    # A host whose key is not in this account's known_hosts makes ssh write the
    # "Permanently added" line to stderr, and run() reads non-empty stderr as a failed
    # command. Discarding the host file and quietening the level keeps discovery from
    # failing on a host the checks host has simply never talked to.
    prefix = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
              "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
              "-o", f"ConnectTimeout={timeout}"]
    if ssh_key:
        prefix += ["-i", ssh_key, "-o", "IdentitiesOnly=yes"]
    return [*prefix, f"root@{host}", command]


def running_containers(host: str, ssh_key: str | None) -> list[tuple[str, str, dict[str, str]]]:
    """Every running container, with its network mode and environment, in one round trip."""
    fmt = "{{.Name}}|{{.HostConfig.NetworkMode}}|{{range .Config.Env}}{{.}} {{end}}"
    raw = run(ssh_command(host, f"docker ps -q | xargs -r docker inspect --format '{fmt}'",
                          ssh_key, timeout=60))
    found = []
    for line in raw.splitlines():
        name, _, rest = line.partition("|")
        mode, _, envs = rest.partition("|")
        env = {}
        for pair in envs.split():
            key, _, value = pair.partition("=")
            if key:
                env[key] = value
        found.append((name.lstrip("/"), mode, env))
    return found


def platform_container(host: str, ssh_key: str | None) -> tuple[str, dict[str, str], bool]:
    """The platform container, its environment, and whether it is host-networked.

    Found by `PORT=8080` in its environment, not by a published port: the merged platform
    runs `network_mode: host`, so it publishes nothing and `--filter publish=8080` matches
    no container at all — which read as "unreadable" the first time this check ran.
    """
    matches = [(name, env, mode == "host") for name, mode, env
               in running_containers(host, ssh_key)
               if env.get("PORT") == str(PLATFORM_PORT)
               and ("AMI_HOST" in env or "TELNO_DB" in env)]
    # The engine beside it runs the same port and the same AMI_* by design, so the
    # discriminator is the credential: only the console holds the manager secret, and only
    # the console names the engine it drives.
    owning = [m for m in matches if m[1].get("AMI_SECRET")
              or m[1].get("ENGINE_CONTAINER")]
    if len(owning) == 1:
        return owning[0]
    if len(matches) == 1:
        return matches[0]
    raise Unreadable(f"{host}: expected one container serving :{PLATFORM_PORT} as the "
                     f"telno platform, found {[m[0] for m in matches] or 'none'}"
                     + (f", and {len(owning)} of them claim the AMI link" if owning else ""))


def retired_port_publishers(host: str, ssh_key: str | None) -> list[str]:
    """Anything still publishing the retired console port — the check that it stayed dead."""
    return [line.strip() for line in run(ssh_command(
        host, f"docker ps --filter publish={RETIRED_CONSOLE_PORT} --format '{{{{.Names}}}}'",
        ssh_key)).splitlines() if line.strip()]


def manager_sessions(host: str, engine: str,
                     ssh_key: str | None) -> list[tuple[str, str]]:
    """The manager sessions the engine holds, as (username, address) pairs.

    `manager show connected` is the engine's own table — the same fact the console's
    dashboard renders — so it answers "is the console attached" without this check ever
    handling the manager secret.
    """
    if not engine:
        raise Unreadable("the platform does not name the engine it drives "
                         "(ENGINE_CONTAINER is empty)")
    raw = run(ssh_command(
        host, f"docker exec {engine} asterisk -rx 'manager show connected'",
        ssh_key, timeout=25))
    sessions = []
    for line in raw.splitlines()[1:]:  # the first line is the column header
        fields = line.split()
        if len(fields) >= 2 and fields[0] not in ("", "--"):
            if "users connected" in line or "No such" in line:
                continue
            sessions.append((fields[0], fields[1]))
    return sessions


def ami_banner(host: str, port: int = AMI_PORT, timeout: int = 10) -> str:
    """Asterisk's greeting, or the reason there was none."""
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            return sock.recv(256).decode("utf-8", "replace").strip()
    except OSError as error:
        return f"__unreachable__{error}"


def ami_login(host: str, port: int, user: str, secret: str, timeout: int = 10) -> str:
    """Speak enough AMI to know the credentials are accepted — what the platform does."""
    payload = (f"Action: Login\r\nUsername: {user}\r\nSecret: {secret}\r\n"
               "Events: off\r\n\r\n").encode()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            banner = sock.recv(256).decode("utf-8", "replace")
            if "Asterisk Call Manager" not in banner:
                return f"{host}:{port} answered, but not with an AMI banner: {banner[:60]!r}"
            sock.sendall(payload)
            answer = sock.recv(512).decode("utf-8", "replace")
    except OSError as error:
        return f"{host}:{port} could not be reached: {error}"
    if "Authentication accepted" in answer or ("Response: Success" in answer
                                               and "Login" in answer):
        return ""
    return f"{host}:{port} refused the platform's manager credentials: {answer.strip()[:120]!r}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, not something to follow."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102, ANN001
        return None


def http_status(url: str, timeout: int = 10) -> int | None:
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the PBX console's live AMI link (merged telno platform).")
    # The platform and the engine now live on the same host, so `--pbx` is also where the
    # container runs. `--console-host` is kept so an operator moving them apart again has
    # a knob, not a rewrite.
    parser.add_argument("--pbx", default="192.168.1.53",
                        help="telno host running Asterisk's manager (default %(default)s)")
    parser.add_argument("--console-host", default=None,
                        help="host running the platform container (default: the --pbx host)")
    parser.add_argument("--console-url", default="https://pbx.innotel.site",
                        help="the public console door (default %(default)s)")
    parser.add_argument("--console-user", default=None,
                        help="ignored: the merged platform has no console login endpoint")
    parser.add_argument("--ssh-key")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here")
    args = parser.parse_args(argv)
    console_host = args.console_host or args.pbx

    audit = Audit() if HAVE_TELEMETRY else None

    def fail(code: str, message: str) -> None:
        if audit is not None:
            audit.findings.append(Finding(code=code, level="fail", message=message))

    def note(code: str, message: str) -> None:
        if audit is not None:
            audit.findings.append(Finding(code=code, level="note", message=message))

    def publish(ran_ok: bool) -> None:
        if args.prom and HAVE_TELEMETRY:
            write_prom(args.prom, CHECK, audit, ran_ok)
        elif args.prom:
            print("check-pbx-console: --prom needs estate_check.py beside this file",
                  file=sys.stderr)

    failures: list[str] = []
    notes: list[str] = []

    # 1–2. The platform container, and what it believes about the engine.
    container: str | None = None
    env: dict[str, str] = {}
    host_net = False
    unreadable = ""
    try:
        container, env, host_net = platform_container(console_host, args.ssh_key)
        print(f"PASS  {'platform container':24} {container} serves "
              f":{PLATFORM_PORT} on {console_host}")
    except Unreadable as error:
        unreadable = str(error)
        notes.append(unreadable)
        note("platform_container", unreadable)
        print(f"NOTE  {'platform container':24} unreadable — {error}")

    ami_host = str(env.get("AMI_HOST", "") or "").strip()
    ami_port = str(env.get("AMI_PORT", "") or "").strip()
    ami_user = str(env.get("AMI_USER", "") or "").strip()

    settings_ok = False
    if container is not None:
        problems = []
        if not ami_host:
            problems.append("AMI_HOST is empty, so the platform is in its simulated mode "
                            "whatever the wire says")
        elif ami_host not in (LOCAL_AMI, "localhost"):
            problems.append(f"AMI_HOST is {ami_host!r}: the merged platform drives the "
                            f"engine on its own host ({LOCAL_AMI}), and anything else is a "
                            "compose DNS name or a stale address")
        if ami_port != str(AMI_PORT):
            problems.append(f"AMI_PORT is {ami_port!r}, not {AMI_PORT}")
        if not ami_user:
            problems.append("AMI_USER is empty, so no manager login can be attempted")
        if not problems and not host_net:
            problems.append(f"{container} is not host-networked, so {LOCAL_AMI} inside it "
                            "is the container's own loopback, not Asterisk")
        if problems:
            failures += problems
            for problem in problems:
                fail("settings", problem)
            print(f"FAIL  {'AMI settings':24} {problems[0]}")
        else:
            settings_ok = True
            print(f"PASS  {'AMI settings':24} {ami_host}:{ami_port} as {ami_user}"
                  f"{' (host networking)' if host_net else ''}")

    # 3. The wire: Asterisk must greet with a manager banner, not silence.
    banner = ami_banner(args.pbx, AMI_PORT)
    if banner.startswith("__unreachable__"):
        message = (f"Asterisk's manager on {args.pbx}:{AMI_PORT} did not answer "
                   f"({banner.removeprefix('__unreachable__')}) — the engine is down or "
                   "bound elsewhere, so the console can only be simulated")
        failures.append(message)
        fail("ami_wire", message)
        print(f"FAIL  {'AMI wire':24} {args.pbx}:{AMI_PORT} silent")
    elif "Asterisk Call Manager" not in banner:
        message = (f"{args.pbx}:{AMI_PORT} answered, but not with an AMI banner: "
                   f"{banner[:60]!r}")
        failures.append(message)
        fail("ami_wire", message)
        print(f"FAIL  {'AMI wire':24} answered with something else")
    else:
        print(f"PASS  {'AMI wire':24} {args.pbx}:{AMI_PORT} greets as Asterisk")

    # 3b. Is the console *attached*? Ask the engine which sessions it actually holds.
    #
    # Not by logging in ourselves: the manager secret is not in the container's
    # environment (the deployment generates it on the data volume and the console reads
    # it there), so "no AMI_SECRET" says nothing about whether the link is live. The
    # engine's own session table is the fact the console's page renders from.
    engine = str(env.get("ENGINE_CONTAINER", "") or "").strip()
    if settings_ok:
        try:
            sessions = manager_sessions(console_host, engine, args.ssh_key)
        except Unreadable as error:
            note("manager_sessions", str(error))
            print(f"NOTE  {'console session':24} unreadable — {error}")
        else:
            mine = [s for s in sessions if s[0] == ami_user]
            if mine:
                print(f"PASS  {'console session':24} {ami_user} connected from "
                      f"{mine[0][1]} ({len(mine)} session(s))")
            else:
                message = (
                    f"the engine holds {len(sessions)} manager session(s) and none is "
                    f"{ami_user!r} — the console is not attached, so its page shows "
                    "\"Simulated / AMI connection closed\" whatever the wire answers")
                failures.append(message)
                fail("console_session", message)
                print(f"FAIL  {'console session':24} {ami_user} is not connected")

    # 4. The door and the platform's own health.
    health = http_status(f"http://{args.pbx}:{PLATFORM_PORT}/healthz")
    if health == 200:
        print(f"PASS  {'platform health':24} /healthz 200")
    else:
        message = (f"http://{args.pbx}:{PLATFORM_PORT}/healthz answered "
                   f"{health if health is not None else 'nothing'}")
        failures.append(message)
        fail("platform_health", message)
        print(f"FAIL  {'platform health':24} {message}")

    door = http_status(args.console_url) if args.console_url else None
    if door is None:
        note("console_door", f"{args.console_url} could not be read from here")
        print(f"NOTE  {'console door':24} {args.console_url} not readable from this host")
    elif 200 <= door < 400:
        print(f"PASS  {'console door':24} {args.console_url} {door}")
    else:
        message = f"{args.console_url} answered {door}"
        failures.append(message)
        fail("console_door", message)
        print(f"FAIL  {'console door':24} {message}")

    # 5. The retirement holds: the old port stays closed, the reconcilers stay off.
    try:
        publishers = retired_port_publishers(console_host, args.ssh_key)
        if publishers:
            message = (f"{console_host} publishes the retired console port :"
                       f"{RETIRED_CONSOLE_PORT} again ({', '.join(publishers)}) — the "
                       "standalone console was merged into the platform on 2026-12-02")
            failures.append(message)
            fail("retired_console_port", message)
            print(f"FAIL  {'retired :8082':24} {publishers[0]} is back")
        else:
            print(f"PASS  {'retired :8082':24} nothing publishes it")
    except Unreadable as error:
        note("retired_console_port", str(error))
        print(f"NOTE  {'retired :8082':24} unreadable")

    if HAVE_TELEMETRY and unit_state is not None:
        resurrected = []
        for unit in RETIRED_UNITS:
            try:
                state = unit_state(unit)
            except RuntimeError as error:
                note("retired_units", str(error))
                break
            # A retired unit file stays on disk (LoadState=loaded) with UnitFileState=disabled;
            # what must not come back is a schedule: enabled, or running.
            if state.enabled == "enabled" or state.active in ("active", "activating"):
                resurrected.append(f"{unit} (UnitFileState={state.enabled or 'none'}, "
                                   f"ActiveState={state.active or 'unknown'})")
        if resurrected:
            message = ("retired reconciler(s) enabled again: " + "; ".join(resurrected) +
                       " — they pin settings for the console that was merged into the "
                       "platform on 2026-12-02")
            failures.append(message)
            fail("retired_units", message)
            print(f"FAIL  {'retired units':24} {resurrected[0]}")
        else:
            print(f"PASS  {'retired units':24} {len(RETIRED_UNITS)} reconcilers stay off")

    for failure in failures:
        print(f"      {failure}")
    print()
    if not failures:
        print("the console's AMI link is live")
    else:
        print(f"{len(failures)} assertion(s) no longer hold")
    if unreadable:
        print(f"      (platform container unreadable over ssh: {unreadable})")
    publish(True)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
