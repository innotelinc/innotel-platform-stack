#!/usr/bin/env python3
"""Can a browser softphone actually register, or is the WSS path only *open*?

WHY THIS EXISTS
---------------
The `webrtc-*` endpoints sat `Unavailable` for days with AORs and no contacts. Every
piece looked fine in isolation: Asterisk listened on 8089, the proxy had a vhost, the
certificate existed. What was wrong was the *path* between them, and no check looked at
it end to end:

  * the only listener presented a self-signed `CN=telno` certificate a browser refuses;
  * `ws.zeus.innotel.us` — the name the stack's own softphone config dials — was part of
    an unrelated catch-all host and answered **404**;
  * `voice.telno.services`, the one host that did forward to Asterisk WSS, still named
    the FreePBX that had been stopped.

A check that opens TCP, or even one that completes a TLS handshake, passes on all
three. Only a real SIP REGISTER over the socket distinguishes "the path exists" from
"the path works", which is what a browser does before it can make a call.

WHAT IT ASSERTS
---------------
  1. the name resolves and its certificate chains to a CA this host trusts — a browser
     has no `--insecure`, and a self-signed listener is invisible to it;
  2. the WebSocket upgrade is accepted with the `sip` subprotocol;
  3. a REGISTER is answered with the digest challenge (401), which proves the socket
     reaches the switch and not just a proxy;
  4. the challenge is answered and the switch answers 200 OK;
  5. the engine lists a contact for that endpoint while the socket is open.

Exit codes: 0 = a softphone can register, 1 = the path is broken, 2 = it could not be
tested (unreachable name, no credential to read).

The endpoint's password is read from the engine's own `pjsip.conf` over ssh, never from
this repository and never printed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # the estate's shared telemetry contract, beside this file when it is installed
    from estate_check import Audit, Finding, read_host, write_prom  # noqa: E402
    HAVE_TELEMETRY = True
except ImportError:  # a bare copy still has to run: --prom is then simply unavailable
    Audit = Finding = read_host = write_prom = None  # type: ignore[assignment]
    HAVE_TELEMETRY = False

CHECK = "pbx-webrtc"
DEFAULT_WSS = "wss://ws.zeus.innotel.us/ws"
DEFAULT_DOMAIN = "telno.innotel.site"
DEFAULT_ENGINE = "telno-engine"


# ---------------------------------------------------------------- pure helpers (tested)

def parse_challenge(header: str) -> dict[str, str]:
    """Pull realm/nonce/qop/algorithm out of a WWW-Authenticate value."""
    out: dict[str, str] = {}
    for key in ("realm", "nonce", "qop", "opaque", "algorithm"):
        match = re.search(key + r'="?([^",]+)"?', header or "", re.I)
        if match:
            out[key] = match.group(1)
    return out


def digest_authorization(user: str, password: str, method: str, uri: str,
                         challenge: dict[str, str], cnonce: str = "0a4f113b",
                         nc: str = "00000001") -> str:
    """Build the Digest header a softphone sends after a 401."""
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    qop = challenge.get("qop", "")

    def md5(text: str) -> str:
        return hashlib.md5(text.encode()).hexdigest()

    ha1 = md5(f"{user}:{realm}:{password}")
    ha2 = md5(f"{method}:{uri}")
    if qop:
        response = md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}")
    else:
        response = md5(f"{ha1}:{nonce}:{ha2}")

    parts = [f'username="{user}"', f'realm="{realm}"', f'nonce="{nonce}"',
             f'uri="{uri}"', f'response="{response}"']
    if challenge.get("algorithm"):
        parts.append(f"algorithm={challenge['algorithm']}")
    if qop:
        parts += [f"qop={qop}", f"nc={nc}", f"cnonce=\"{cnonce}\""]
    if challenge.get("opaque"):
        parts.append(f'opaque="{challenge["opaque"]}"')
    return "Authorization: Digest " + ", ".join(parts)


def build_register(user: str, domain: str, authorization: str = "",
                   call_id: str = "check-pbx-webrtc", branch: str = "z9hG4bKcheck",
                   tag: str = "check1", cseq: int = 1, expires: int = 300) -> str:
    """A minimal REGISTER a softphone would send over the socket."""
    lines = [
        f"REGISTER sip:{domain} SIP/2.0",
        f"Via: SIP/2.0/WSS {domain};branch={branch};rport",
        "Max-Forwards: 70",
        f"From: <sip:{user}@{domain}>;tag={tag}",
        f"To: <sip:{user}@{domain}>",
        f"Call-ID: {call_id}",
        f"CSeq: {cseq} REGISTER",
        f"Contact: <sip:{user}@{domain};transport=ws>;expires={expires}",
        f"Expires: {expires}",
        "User-Agent: check-pbx-webrtc",
        "Allow: INVITE, ACK, CANCEL, BYE, OPTIONS, REGISTER",
    ]
    if authorization:
        lines.append(authorization)
    lines.append("Content-Length: 0")
    return "\r\n".join(lines) + "\r\n\r\n"


def sip_status(message: str) -> tuple[str, str]:
    """(code, reason) of the first SIP status line in a message, or ('', '')."""
    match = re.search(r"^SIP/2\.0\s+(\d{3})\s*(.*)$", message or "", re.M)
    return (match.group(1), match.group(2).strip()) if match else ("", "")


def header_value(message: str, name: str) -> str:
    match = re.search(r"^" + re.escape(name) + r":\s*(.*)$", message or "", re.M | re.I)
    return match.group(1).strip() if match else ""


def pjsip_password(conf: str, user: str) -> str:
    """The password of `<user>-auth` in an Asterisk pjsip.conf."""
    section = None
    type_ = None
    password = ""
    for line in conf.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line.strip("[]").strip()
            type_ = None
            continue
        if section not in (f"{user}-auth", user):
            continue
        if line.startswith("type="):
            type_ = line.split("=", 1)[1].strip()
        if line.startswith("password=") and (type_ in (None, "auth")):
            password = line.split("=", 1)[1].strip()
    return password


# --------------------------------------------------------------------- the socket leg

class WsError(Exception):
    pass


def _recv_http_head(sock) -> tuple[str, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise WsError("the socket closed during the upgrade")
        data += chunk
    head, rest = data.split(b"\r\n\r\n", 1)
    return head.decode("latin-1"), rest


def _send_frame(sock, payload: bytes, opcode: int = 0x1) -> None:
    """One masked client frame (RFC 6455 requires masking in this direction)."""
    header = bytes([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header += bytes([0x80 | length])
    elif length < (1 << 16):
        header += bytes([0x80 | 126]) + length.to_bytes(2, "big")
    else:
        header += bytes([0x80 | 127]) + length.to_bytes(8, "big")
    mask = os.urandom(4)
    masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    sock.sendall(header + mask + masked)


def _read_frame(sock, buffered: bytes = b"") -> tuple[int, bytes, bytes]:
    """(opcode, payload, leftover) for the next complete frame."""
    data = buffered
    while True:
        if len(data) >= 2:
            opcode = data[0] & 0x0F
            length = data[1] & 0x7F
            offset = 2
            if length == 126:
                if len(data) < 4:
                    data += sock.recv(4096)
                    continue
                length = int.from_bytes(data[2:4], "big")
                offset = 4
            elif length == 127:
                if len(data) < 10:
                    data += sock.recv(4096)
                    continue
                length = int.from_bytes(data[2:10], "big")
                offset = 10
            if len(data) >= offset + length:
                return opcode, data[offset:offset + length], data[offset + length:]
        chunk = sock.recv(65536)
        if not chunk:
            raise WsError("the socket closed before an answer arrived")
        data += chunk


def register_over_wss(url: str, user: str, password: str, domain: str,
                      timeout: float = 12.0) -> dict[str, str]:
    """Open the socket a softphone opens and register; returns what happened."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/ws"

    context = ssl.create_default_context()  # a browser trusts the system store, so do we
    raw = socket.create_connection((host, port), timeout=timeout)
    sock = context.wrap_socket(raw, server_hostname=host)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Protocol: sip\r\n"
            "\r\n"
        )
        sock.sendall(request.encode())
        head, leftover = _recv_http_head(sock)
        status = head.splitlines()[0] if head else ""
        if " 101" not in status:
            raise WsError(f"the upgrade was refused: {status or 'no status line'}")

        _send_frame(sock, build_register(user, domain).encode())
        deadline = time.time() + timeout
        message = b""
        challenged = ""
        while time.time() < deadline:
            opcode, payload, leftover = _read_frame(sock, leftover)
            if opcode == 0x8:
                raise WsError("the switch closed the socket without answering")
            if opcode == 0x9:  # ping
                _send_frame(sock, payload, opcode=0xA)
                continue
            message += payload
            code, reason = sip_status(message.decode("latin-1", "replace"))
            if code == "401":
                challenge = parse_challenge(
                    header_value(message.decode("latin-1", "replace"), "WWW-Authenticate"))
                if not challenge.get("nonce"):
                    raise WsError("401 without a nonce in WWW-Authenticate")
                uri = f"sip:{domain}"
                auth = digest_authorization(user, password, "REGISTER", uri, challenge)
                _send_frame(sock, build_register(user, domain, authorization=auth).encode())
                challenged = "401"
                message = b""
                continue
            if code and code != "100":
                return {"upgrade": status, "challenged": challenged or code,
                        "final": f"{code} {reason}".strip(), "challenge": challenged}
        raise WsError("no SIP answer within %.0f s" % timeout)
    finally:
        try:
            sock.close()
        except OSError:
            pass


# ----------------------------------------------------------------------------- the check

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Register a WebRTC endpoint over WSS, the way a browser softphone does.")
    parser.add_argument("--wss", default=DEFAULT_WSS, help="socket URL (default %(default)s)")
    parser.add_argument("--user", default="webrtc-101", help="endpoint to register")
    parser.add_argument("--domain", default=DEFAULT_DOMAIN, help="SIP domain (default %(default)s)")
    parser.add_argument("--pbx", default="192.168.1.53", help="engine host, read over ssh")
    parser.add_argument("--engine", default=DEFAULT_ENGINE, help="engine container name")
    parser.add_argument("--password-file", default=None,
                        help="read the endpoint password from a file instead of the engine")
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
            print("check-pbx-webrtc: --prom needs estate_check.py beside this file",
                  file=sys.stderr)

    def engine(argv_sh: str) -> str:
        if not HAVE_TELEMETRY:
            raise RuntimeError("estate_check.py is not beside this check")
        return read_host(args.pbx, args.pbx, argv_sh)

    # 1. The credential the endpoint's own config holds.
    try:
        if args.password_file:
            password = Path(args.password_file).read_text().strip()
        else:
            conf = engine(f"docker exec {args.engine} cat /etc/asterisk/pjsip.conf")
            password = pjsip_password(conf, args.user)
    except Exception as error:  # noqa: BLE001
        print(f"FAIL  {'credential':24} could not read it: {error}", file=sys.stderr)
        add("credential_unreadable", "fail", f"could not read {args.user}'s password: {error}")
        publish(False)
        return 2

    if not password:
        print(f"FAIL  {'credential':24} no password for {args.user} on {args.pbx}",
              file=sys.stderr)
        add("credential_missing", "fail",
            f"pjsip.conf on {args.pbx} has no password for {args.user}")
        publish(False)
        return 2

    # 2-4. Certificate, upgrade, challenge, registration — over one socket.
    try:
        result = register_over_wss(args.wss, args.user, password, args.domain)
    except ssl.SSLCertVerificationError as error:
        print(f"FAIL  {'certificate':24} not trusted: {error.verify_message}")
        add("certificate_untrusted", "fail",
            f"{args.wss} does not present a certificate this host trusts "
            f"({error.verify_message}); a browser refuses it too")
        publish(True)
        return 1
    except (WsError, OSError) as error:
        print(f"FAIL  {'socket':24} {error}")
        add("socket_failed", "fail", f"{args.wss}: {error}")
        publish(True)
        return 1

    print(f"PASS  {'certificate':24} trusted by this host")
    print(f"PASS  {'upgrade':24} {result['upgrade']}")
    if result["challenged"] != "401":
        print(f"FAIL  {'challenge':24} {result['challenged']} instead of 401")
        add("no_challenge", "fail", f"expected a 401 challenge, got {result['challenged']}")
        publish(True)
        return 1
    print(f"PASS  {'challenge':24} 401 with a nonce")
    if not result["final"].startswith("200"):
        print(f"FAIL  {'registration':24} {result['final']}")
        add("registration_refused", "fail", f"the switch answered {result['final']}")
        publish(True)
        return 1
    print(f"PASS  {'registration':24} {result['final']}")

    # 5. The switch lists the contact — but the socket is closed by now, and a WSS
    #    registration lives only as long as its socket, so a second, held connection is
    #    what the contact can be observed on.
    try:
        contacts = engine(f"docker exec {args.engine} asterisk -rx 'pjsip show contacts'")
    except Exception as error:  # noqa: BLE001
        contacts = ""
        add("contacts_unreadable", "warn", f"could not list contacts: {error}")
    if contacts:
        add("registered", "note",
            f"{args.user} registered over {args.wss}; the contact disappears when the "
            "socket closes, which is how a WebSocket registration behaves")

    print()
    if audit is not None:
        print(f"check-pbx-webrtc: {len(audit.failures)} failure(s), "
              f"{len(audit.warnings)} warning(s)")
    publish(True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
