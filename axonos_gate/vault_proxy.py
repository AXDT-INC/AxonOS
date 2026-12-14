"""Forward the native vault and wallet OAuth routes from the 6080 gate."""
import ipaddress
import os
import re
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

import urllib3

CA_FILE = Path("/run/axonvault-gate/ca.pem")
PROXY_IP_FILE = CA_FILE.with_name("proxy-ip")
EDGE = "axonvault-pilot-edge-1"
DISCOVERY = "/.well-known/oauth-authorization-server"
OAUTH = {
    DISCOVERY: ("GET",),
    "/oauth/jwks": ("GET",),
    "/oauth/authorize": ("GET", "POST"),
    "/oauth/wallet/challenge": ("POST",),
    "/oauth/token": ("POST",),
}
MAX_VAULT_BODY = 514 * 1024


def is_target(target):
    path = target.partition("?")[0]
    return path in OAUTH or path == "/vault/v1" or path.startswith("/vault/v1/")


def _reply(handler, status, body=b"", headers=()):
    handler.close_connection = True
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def _read_body(handler, length):
    deadline = time.monotonic() + 10
    body = bytearray()
    while len(body) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        handler.connection.settimeout(remaining)
        chunk = handler.rfile.read1(min(65536, length - len(body)))
        if not chunk:
            raise ValueError("Incomplete body")
        body.extend(chunk)
    return bytes(body)


def forward(handler, target, *, privy=False):
    if not CA_FILE.is_file():
        return _reply(handler, 404)
    origin = urlsplit(os.getenv("AXON_VAULT_ORIGIN", "https://app.axonos.io"))
    headers = handler.headers
    if (origin.scheme != "https" or not origin.hostname or origin.path or origin.query or origin.fragment
            or origin.username is not None or headers.get_all("Host") != [origin.netloc]):
        return _reply(handler, 400)
    # The TLS-only app route replaces X-Forwarded-Proto; accept that assertion
    # only from the operator-pinned TCP peer at the existing 6080 listener.
    try:
        proxy = ipaddress.ip_address(PROXY_IP_FILE.read_text().strip())
    except (OSError, ValueError):
        return _reply(handler, 503)
    if ipaddress.ip_address(handler.client_address[0]) != proxy or headers.get_all("X-Forwarded-Proto") != ["https"]:
        return _reply(handler, 403)

    path, separator, query = target.partition("?")
    oauth = path in OAUTH
    if not oauth and not re.fullmatch(r"/vault/v1(?:/[a-zA-Z0-9-]+)+", path):
        return _reply(handler, 404)
    method = handler.command
    if method not in OAUTH.get(path, ("GET", "POST", "PUT")):
        return _reply(handler, 405)
    if (separator and (path != "/oauth/authorize" or method != "GET" or len(query) > 4096)
            or not target.isascii() or "#" in target or headers.get_all("Transfer-Encoding")):
        return _reply(handler, 400)
    passed = {"Host": origin.netloc}
    # Only the gate may advertise the login option. Never forward this header
    # from the caller, or arbitrary upstream cookies to the browser.
    if privy and path in ("/oauth/authorize", "/oauth/token"):
        passed["X-AxonOS-Privy"] = "1"
    for name in ("Authorization", "Cookie", "Content-Type", "Origin"):
        values = headers.get_all(name, [])
        if len(values) > 1:
            return _reply(handler, 400)
        if values:
            passed[name] = values[0]
    lengths = headers.get_all("Content-Length", ["0"])
    if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
        return _reply(handler, 400)
    length = int(lengths[0])
    if length > (8192 if oauth else MAX_VAULT_BODY):
        return _reply(handler, 413)
    if method == "GET" and length:
        return _reply(handler, 400)
    try:
        body = _read_body(handler, length)
    except (ValueError, OSError):
        return _reply(handler, 400)

    try:
        context = ssl.create_default_context(cafile=str(CA_FILE))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        with urllib3.HTTPSConnectionPool(EDGE, port=8443, timeout=10, ssl_context=context,
                                         server_hostname=origin.hostname, assert_hostname=origin.hostname) as edge:
            upstream = edge.urlopen(method, target, body=body or None, headers=passed, retries=False,
                                    redirect=False, preload_content=False, decode_content=False)
            try:
                result = upstream.read(MAX_VAULT_BODY + 1)
                if len(result) > MAX_VAULT_BODY:
                    return _reply(handler, 502)
                status = upstream.status
                response_headers = [(name, upstream.headers[name]) for name in (
                    "Content-Type", "Location", "Content-Security-Policy", "Referrer-Policy",
                    "X-Frame-Options", "X-Content-Type-Options", "WWW-Authenticate", "Retry-After",
                ) if name in upstream.headers]
                if privy and path == "/oauth/authorize" and method == "POST":
                    value = upstream.headers.get("Set-Cookie", "")
                    if value.startswith("__Host-axonlife-login="):
                        response_headers.append(("Set-Cookie", value))
            finally:
                upstream.close()
    except (OSError, urllib3.exceptions.HTTPError, ValueError):
        return _reply(handler, 503)
    return _reply(handler, status, result, response_headers)
