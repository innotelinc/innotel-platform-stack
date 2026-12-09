#!/usr/bin/env python3
"""Will the edge hand a *learner* a session — and refuse everyone it should?

WHY THIS EXISTS
---------------
`docs/sign-in-posture.md` says identity lives in Cerulean's Authentik and the NPM edge is
a door, not a second user directory. The edge's half of that is one endpoint,
`POST /api/tokens/sso`: it believes the gateway's `X-Forwarded-Email/User/Groups` headers
only when the request arrives over the edge's own loopback *and* the edge's vhost has
stamped `X-NPM-Edge: yes` on it. Three ways that goes wrong, all of which look like the
same 403 in a browser:

  * the vhost's peer map stopped matching the gateway (`$remote_addr` rewritten by the
    realip module from `X-Real-IP` — 2026-10-29, every sign-in refused);
  * the identity is not in `AUTH_SSO_REQUIRED_GROUP`, so a perfectly good Authentik
    sign-in ends in a 403 the user reads as "bad password";
  * the request never passed the gateway, which must be refused even when it carries
    convincing headers — that is the whole control.

A real browser round trip cannot cover the first two cheaply (it needs a password, an
Authentik flow and a cookie), and it cannot cover the third at all. This drives the
endpoint directly from inside the edge container, where the gateway's hop looks like
loopback, and asserts all three verdicts. It is the edge's half of the flow; the
Authentik half is oauth2-proxy's `--allowed-group`, which the gateway logs when it
refuses.

WHAT IT ASSERTS
---------------
  1. a learner identity **in** the required group gets a token (200, non-empty);
  2. the same identity **without** the group is refused (403);
  3. headers forged from a non-edge peer are refused (403) — the gateway cannot be
     impersonated by anything that can reach the published admin port.

Run it where docker can reach the edge container. Since 2026-12-08 NPM runs as
`npm-edge` on the i4 host, so the edge's `proxy` container reaches it over ssh; that image
carries Node but no `curl`, so each hop is made with `fetch` on the same runtime that
serves the request:

    ./scripts/check-edge-sso-door.py --container npm-edge \
        --docker 'ssh -o BatchMode=yes root@192.168.1.54 docker'
    ./scripts/check-edge-sso-door.py --required-group cerulean-platform \
        --learner-email learner@example.org --learner-groups "AthenIQ LMS,learners"
    ./scripts/check-edge-sso-door.py --prom ${TEXTFILE_DIR}/estate-check-edge-sso-door.prom

Exit codes: 0 = every case behaved, 1 = one did not, 2 = nothing to test (no curl in the
container, or the endpoint does not exist).
"""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # the estate's shared telemetry contract, beside this file when it is installed
    from estate_check import Audit, Finding, write_prom  # noqa: E402
    HAVE_TELEMETRY = True
except ImportError:  # a bare copy still has to run: --prom is then simply unavailable
    Audit = Finding = write_prom = None  # type: ignore[assignment]
    HAVE_TELEMETRY = False

#: The `check` label this check publishes under (`estate-checks.yml` alerts on it).
CHECK = "edge_sso_door"

LOOPBACK_URL = "http://127.0.0.1:81/api/tokens/sso"
#: The port the vhost must NOT vouch for a request coming in on. The peer address is the
#: container's own bridge gateway, discovered per container: the old constant named
#: `172.31.42.20`, an address on `npm-gate`, a network that left with `cerulean-npm`.
PEER_PORT = 81
#: The request, made by the container's own Node runtime. `curl` is not in the `npm-edge`
#: image, and installing a package in the edge just to be probed is the wrong trade —
#: the app is a Node program, so the hop uses the runtime that serves it. The program is
#: written into the container once and then run by path: `--docker` may be an `ssh`
#: prefix, and ssh joins its arguments into one string that a far-side shell parses, so
#: nothing passed as an argument here may contain a space, a quote or a metacharacter.
PROBE_PATH = "/tmp/npm-sso-probe.js"
PROBE_PROGRAM = """
const url = process.argv[2];
const headers = {"Content-Type": "application/json"};
for (const pair of process.argv.slice(3)) {
  const at = pair.indexOf("=");
  if (at > 0) { headers[pair.slice(0, at)] = pair.slice(at + 1); }
}
fetch(url, {method: "POST", headers, body: "{}"})
  .then(async (r) => process.stdout.write(r.status + "\\n" + (await r.text())))
  .catch((e) => process.stdout.write("0\\n" + e.message));
"""


@dataclass(frozen=True)
class Case:
    """One request and the status it has to produce."""

    name: str
    url: str
    headers: tuple[str, ...]
    expect: int
    note: str


def container_gateway(prefix: list[str], container: str) -> str:
    """The bridge gateway the container reaches the published admin port through."""
    # `--docker` may be an `ssh` prefix, and ssh joins its arguments into one string that
    # a shell on the far side parses: a space or a `;` in the template would split it.
    # Quoting it for that shell keeps the template one word (a local prefix needs no
    # quoting, and would otherwise pass the quotes to docker itself).
    fmt = "{{range .NetworkSettings.Networks}}{{.Gateway}};{{end}}"
    if prefix and prefix[0].rsplit("/", 1)[-1] == "ssh":
        fmt = "'" + fmt + "'"
    try:
        done = subprocess.run([*prefix, "inspect", "-f", fmt, container],
                              capture_output=True, text=True, timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    gateways = [g for g in done.stdout.strip().split(";") if g.strip()]
    return gateways[0].strip() if gateways else ""


def cases(url: str, peer_url: str, email: str, groups: str,
          required_group: str) -> list[Case]:
    """The three verdicts, as requests. `groups` is the learner's Authentik group list."""
    identity = [f"X-Forwarded-Email: {email}", "X-Forwarded-User: learner"]
    return [
        Case(
            name="learner in the required group",
            url=url,
            headers=(*identity, f"X-Forwarded-Groups: {groups}"),
            expect=200,
            note="a learner's sign-in has to end somewhere other than a 403",
        ),
        Case(
            name="learner outside the required group",
            url=url,
            headers=(*identity, "X-Forwarded-Groups: learners"),
            expect=403,
            note=f"only `{required_group}` may hold the admin UI",
        ),
        Case(
            name="forged identity from the admin port",
            url=peer_url,
            headers=("X-Forwarded-Email: attacker@example.org",
                     "X-Forwarded-Groups: cerulean-platform"),
            expect=403,
            note="no gateway, no session — the published port must not mint one",
        ),
    ]


def install_probe(prefix: list[str], container: str) -> bool:
    """Write the probe into the container. Its text travels on stdin, never in argv."""
    try:
        done = subprocess.run([*prefix, "exec", "-i", container, "tee", PROBE_PATH],
                              input=PROBE_PROGRAM, capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def run_case(case: Case, container: str, docker: list[str] | None = None) -> tuple[int, str]:
    """Send one case from *inside* the edge container; return (status, body)."""
    prefix = list(docker or ["docker"])
    remote = bool(prefix) and prefix[0].rsplit("/", 1)[-1] == "ssh"
    if not install_probe(prefix, container):
        return 0, f"could not write {PROBE_PATH} into {container}"
    pairs: list[str] = []
    for header in case.headers:
        key, _, value = header.partition(":")
        pair = f"{key.strip()}={value.strip()}"
        # Quoted for the far-side shell only: a local `docker` would pass the quotes on.
        pairs.append(f"'{pair}'" if remote else pair)
    command = [*prefix, "exec", container, "node", PROBE_PATH, case.url, *pairs]
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False,
                              timeout=30)
    except subprocess.TimeoutExpired:
        return 0, "the probe did not answer within 30 s"
    if done.returncode != 0:
        return 0, (done.stderr or done.stdout).strip()
    status, _, body = done.stdout.partition("\n")
    try:
        return int(status.strip() or 0), body.strip()
    except ValueError:
        return 0, done.stdout.strip()


def verdict(case: Case, status: int, body: str) -> bool:
    """A 200 has to carry a token; anything else has to be the endpoint's own refusal."""
    if status != case.expect:
        return False
    if case.expect == 200:
        try:
            return bool(json.loads(body).get("token"))
        except ValueError:
            return False
    return "Permission Denied" in body or body == ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drive the edge's half of the SSO flow.")
    parser.add_argument("--container", default="npm-edge")
    parser.add_argument("--peer-url", default="",
                        help="endpoint as a non-edge peer reaches it (default: discovered "
                             "from the container's bridge gateway)")
    parser.add_argument("--docker", default="docker",
                        help="command prefix that reaches the docker CLI, e.g. "
                             "'incus exec proxy -- docker' when the edge is reached through Incus")
    parser.add_argument("--url", default=LOOPBACK_URL,
                        help="endpoint as the gateway's hop sees it (loopback by default)")
    parser.add_argument("--learner-email", default="learner@innotel.us")
    parser.add_argument("--learner-groups", default="cerulean-platform,AthenIQ LMS",
                        help="the groups claim that identity carries in Authentik")
    parser.add_argument("--required-group", default="cerulean-platform")
    parser.add_argument("--prom", metavar="PATH", help="write a Prometheus textfile here")
    args = parser.parse_args(argv)

    prefix = shlex.split(args.docker)
    peer_url = args.peer_url
    if not peer_url:
        gateway = container_gateway(prefix, args.container)
        if not gateway:
            print(f"FAIL  {'peer address':38} could not discover the bridge gateway of "
                  f"{args.container} — pass --peer-url", file=sys.stderr)
            return 2
        peer_url = f"http://{gateway}:{PEER_PORT}/api/tokens/sso"
    failed = 0
    audit = Audit() if HAVE_TELEMETRY else None
    for case in cases(args.url, peer_url, args.learner_email, args.learner_groups,
                      args.required_group):
        status, body = run_case(case, args.container, prefix)
        ok = verdict(case, status, body)
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL':4}  {case.name:38} "
              f"HTTP {status or '---'} (wanted {case.expect})")
        if not ok:
            print(f"      {case.note}")
            print(f"      body: {body[:200]}")
            if audit is not None:
                audit.findings.append(Finding(
                    code="door_verdict", level="fail",
                    message=f"{case.name}: HTTP {status or '---'}, wanted {case.expect}"))
    print()
    print("all three verdicts hold" if failed == 0 else f"{failed} case(s) failed")
    if args.prom:
        if not HAVE_TELEMETRY:
            print("check-edge-sso-door: --prom needs estate_check.py beside this file",
                  file=sys.stderr)
        else:
            write_prom(args.prom, CHECK, audit, audit is not None)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
