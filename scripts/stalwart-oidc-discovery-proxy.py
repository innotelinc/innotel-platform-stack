#!/usr/bin/env python3
"""Serve Stalwart's OIDC metadata locally, from a primed cache.

WHY
---
Stalwart 0.16.27 initialises its OIDC directory exactly once at start-up. It
fetches the metadata document (RFC 8414 first, then the OpenID configuration)
and then the JWKS; a failure at any of those three fetches is cached for the
life of the process, after which every bearer token answers 500 and the
webmail's SSO fails *after* a correct sign-in. A restart is the only recovery
(docs/mail-sso-directory-2026-11-06.md).

The fix is to remove the network from start-up entirely:

  * all three documents are copied to disk and served from there;
  * the service refuses to start (so systemd retries) unless a valid document
    is already on disk, and `--prime` refreshes it *before* the listening
    socket exists -- a request can never be answered with an empty cache;
  * a failed refresh keeps the last good copy, so an Authentik outage no
    longer affects restarts;
  * every other path is forwarded upstream unchanged, for the interactive
    OAuth flow.

The container redirects the issuer's hostname to this port for Stalwart only
(a per-service hosts file and an iptables DNAT), so ordinary container traffic
is untouched and this process's own refresh -- exempted by uid -- still reaches
the real IdP.
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("STALWART_OIDC_UPSTREAM", "auth.innotel.us")
ISSUER_PATH = "/application/o/stalwart-webui"
DOC_PATH = ISSUER_PATH + "/.well-known/openid-configuration"
# Stalwart asks for the RFC 8414 location first and only falls back to the
# OpenID one; both are served from the same cached document.
RFC8414_PATH = "/.well-known/oauth-authorization-server" + ISSUER_PATH
JWKS_PATH = ISSUER_PATH + "/jwks/"

CACHE_DIR = os.environ.get("STALWART_OIDC_CACHE_DIR", "/etc/stalwart-oidc/cache")
CACHE = os.path.join(CACHE_DIR, "discovery.json")
JWKS_CACHE = os.path.join(CACHE_DIR, "jwks.json")
BASE = "/etc/stalwart-oidc"
CERT = os.path.join(BASE, "tls/server.pem")
KEY = os.path.join(BASE, "tls/server.key")

REFRESH_SECONDS = 900
PRIME_ATTEMPTS = 5
LISTEN = ("127.0.0.1", int(os.environ.get("STALWART_OIDC_PORT", "8443")))
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "te", "trailers",
              "transfer-encoding", "upgrade", "host", "content-length"}
DOC_FIELDS = ("issuer", "jwks_uri", "token_endpoint", "authorization_endpoint")


def _fetch(path: str) -> tuple[int, bytes]:
    context = ssl.create_default_context()
    conn = http.client.HTTPSConnection(UPSTREAM, 443, timeout=20, context=context)
    try:
        conn.request("GET", path, headers={"User-Agent": "stalwart-oidc-cache"})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _store(path: str, body: bytes) -> None:
    """Replace the cache atomically: a reader never sees a half-written file."""
    tmp = path + ".tmp"
    with open(tmp, "wb") as handle:
        handle.write(body)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _body(path: str, required: tuple[str, ...]) -> bytes | None:
    """Return the cached document only if it is readable and complete."""
    try:
        with open(path, "rb") as handle:
            body = handle.read()
        document = json.loads(body)
    except (OSError, ValueError):
        return None
    if isinstance(document, dict) and all(document.get(field) for field in required):
        return body
    return None


def refresh_once() -> bool:
    """Refresh both documents; a failed fetch changes nothing."""
    changed = False
    try:
        status, body = _fetch(DOC_PATH)
        if status == 200:
            document = json.loads(body)
            if all(document.get(field) for field in DOC_FIELDS):
                _store(CACHE, body)
                changed = True
    except Exception:  # noqa: BLE001 - a failed refresh must never stop serving
        pass
    try:
        status, body = _fetch(JWKS_PATH)
        if status == 200 and json.loads(body).get("keys"):
            _store(JWKS_CACHE, body)
            changed = True
    except Exception:  # noqa: BLE001
        pass
    return changed


def refresh_forever() -> None:
    while True:
        time.sleep(REFRESH_SECONDS)
        refresh_once()


def prime() -> int:
    """ExecStartPre: make sure a usable document exists before we listen.

    Exits 0 when the cache is complete -- freshly fetched, or the last good
    copy when the IdP is unreachable. Exits 1 only when neither is available,
    which leaves the unit failed so systemd retries instead of Stalwart
    initialising against an empty response.
    """
    for attempt in range(1, PRIME_ATTEMPTS + 1):
        if refresh_once() and _body(CACHE, DOC_FIELDS):
            return 0
        if attempt < PRIME_ATTEMPTS:
            time.sleep(2)
    if _body(CACHE, DOC_FIELDS):
        return 0
    print("no discovery document available: neither the IdP nor the cache "
          "answered with a complete document", file=sys.stderr)
    return 1


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "stalwart-oidc-cache"

    def log_message(self, fmt: str, *args) -> None:  # keep the journal quiet
        pass

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _send(self, status: int, headers: dict, body: bytes) -> None:
        self.send_response(status)
        for name, value in headers.items():
            if name.lower() in HOP_BY_HOP:
                continue
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _serve_cached(self, path: str, required: tuple[str, ...]) -> bool:
        body = _body(path, required)
        if body is None:
            return False
        self._send(200, {"Content-Type": "application/json"}, body)
        return True

    def _handle(self, method: str) -> None:
        path = self.path.split("?", 1)[0]
        if method in ("GET", "HEAD"):
            if path == DOC_PATH and self._serve_cached(CACHE, DOC_FIELDS):
                return
            if path == RFC8414_PATH and self._serve_cached(CACHE, DOC_FIELDS):
                return
            if path == JWKS_PATH and self._serve_cached(JWKS_CACHE, ("keys",)):
                return
        host = (self.headers.get("Host") or UPSTREAM).split(":")[0]
        try:
            context = ssl.create_default_context()
            conn = http.client.HTTPSConnection(host, 443, timeout=20, context=context)
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
            payload = self._read_body()
            conn.request(method, self.path, body=payload or None, headers=headers)
            upstream = conn.getresponse()
            body = upstream.read()
            self._send(upstream.status, dict(upstream.getheaders()), body)
            conn.close()
        except Exception as error:  # noqa: BLE001
            self._send(502, {"Content-Type": "text/plain"}, f"upstream unavailable: {error}".encode())

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_HEAD(self) -> None:
        self._handle("HEAD")


def main() -> None:
    if "--prime" in sys.argv[1:]:
        raise SystemExit(prime())
    # Never listen without a document: a request answered from an empty cache
    # is exactly what poisons Stalwart's directory for the life of the process.
    if _body(CACHE, DOC_FIELDS) is None:
        raise SystemExit("refusing to serve: no primed discovery document")
    threading.Thread(target=refresh_forever, daemon=True).start()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERT, KEY)
    server = ThreadingHTTPServer(LISTEN, Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
