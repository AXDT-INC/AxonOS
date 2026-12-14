"""Optional Privy identity exchange. Only the gate handles provider credentials."""
import base64
import hashlib
import json
import os
import re
import secrets
import time
from functools import lru_cache
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

PAGE = Path(__file__).with_name("privy_login.html")
PROVIDERS = {"email", "google_oauth", "apple_oauth"}
LOGIN_COOKIE = "__Host-axonlife-login"


@lru_cache(maxsize=1)
def verification_key(encoded):
    key = serialization.load_der_public_key(base64.b64decode(encoded, validate=True))
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Expected a P-256 public key")
    return key


def app_id():
    if os.getenv("AXON_PRIVY_ENABLED") != "true":
        return None
    app = os.getenv("AXON_PRIVY_APP_ID", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{6,128}", app):
        return None
    try:
        verification_key(os.getenv("AXON_PRIVY_PUBLIC_KEY", ""))
    except (TypeError, ValueError, UnsupportedAlgorithm):
        return None
    return app


def ui_enabled():
    """Control AxonOS workspace entry and purchases independently of authentication."""
    return os.getenv("AXON_PRIVY_UI_ENABLED") == "true"


def pending_login(jar, connect):
    if LOGIN_COOKIE not in jar:
        return None
    value = jar[LOGIN_COOKIE].value
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None
    handle = hashlib.sha256(value.encode("ascii")).digest()
    conn = connect()
    if not conn:
        raise RuntimeError
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""SELECT 1 FROM axonvault_identity.privy_logins
                           WHERE handle=%s AND wallet IS NULL AND expires>statement_timestamp()""", (handle,))
            return handle if cur.fetchone() else None
    finally:
        conn.close()


def verify(payload, app):
    """Bind Privy's two signed tokens to the same app and DID. Ignore all profile data."""
    key = verification_key(os.environ["AXON_PRIVY_PUBLIC_KEY"])

    def decode(token, required):
        if not isinstance(token, str):
            raise ValueError
        claims = jwt.decode(token, key, algorithms=["ES256"], issuer="privy.io", audience=app,
                            options={"require": ["iss", "aud", "sub", "iat", "exp", required]})
        if (claims["aud"] != app or claims["iss"] != "privy.io"
                or type(claims["iat"]) is not int or type(claims["exp"]) is not int
                or claims["iat"] > time.time() or claims["exp"] <= claims["iat"]
                or not isinstance(claims["sub"], str)
                or not re.fullmatch(r"did:privy:[a-zA-Z0-9_-]{1,128}", claims["sub"])):
            raise ValueError
        return claims

    access = decode(payload["access_token"], "sid")
    identity = decode(payload["identity_token"], "linked_accounts")
    if (not isinstance(access["sid"], str) or not access["sid"] or "linked_accounts" in access
            or identity["sub"] != access["sub"] or identity.get("sid", access["sid"]) != access["sid"]):
        raise ValueError
    accounts = json.loads(identity["linked_accounts"])
    if not isinstance(accounts, list) or any(not isinstance(item, dict) for item in accounts):
        raise ValueError
    if not any(item.get("type") in PROVIDERS for item in accounts):
        raise ValueError
    embedded, = (item for item in accounts if item.get("type") not in PROVIDERS)
    if not isinstance(embedded.get("address"), str):
        raise ValueError
    wallet = embedded["address"].lower()
    if (embedded.get("type") != "wallet" or embedded.get("chain_type") != "ethereum"
            or embedded.get("wallet_client_type") != "privy"
            or embedded.get("connector_type", "embedded") != "embedded"
            or embedded.get("imported") or embedded.get("wallet_index", 0) != 0
            or not re.fullmatch(r"0x[0-9a-f]{40}", wallet) or int(wallet, 16) == 0):
        raise ValueError
    digest = hashlib.sha256((app + "\0" + access["sub"]).encode("ascii")).hexdigest()
    return digest, wallet, int(min(access["exp"], identity["exp"]) - time.time())


def bind(cur, subject, wallet):
    # Only a verified pair can create the binding. Never follow a reassignment.
    cur.execute("""CREATE TABLE IF NOT EXISTS axgt_privy_accounts (
        subject TEXT PRIMARY KEY, wallet_address TEXT UNIQUE NOT NULL, pending JSONB
    )""")
    cur.execute("""INSERT INTO axgt_privy_accounts(subject, wallet_address) VALUES (%s, %s)
                   ON CONFLICT DO NOTHING""", (subject, wallet))
    cur.execute("""SELECT 1 FROM axgt_privy_accounts WHERE subject=%s AND wallet_address=%s""",
                (subject, wallet))
    return bool(cur.fetchone())


def funding_config():
    mode = os.getenv("AXON_PRIVY_ONRAMP")
    if mode not in ("sandbox", "production"):
        return None
    import x402_verifier as x
    import x402_facilitator as facilitator
    requirements = x.build_payment_requirements_v2()
    if (not x._x402_settlement_enabled() or not x.usdc_deposits_enabled()
            or not x._get_usdc_rpc_url() or requirements["network"] != "eip155:8453"
            or requirements["asset"] != "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
            or requirements["extra"] != {"name": "USD Coin", "version": "2"}
            or not re.fullmatch(r"0x[0-9a-f]{40}", requirements["payTo"])
            or not int(requirements["payTo"], 16)
            or (mode == "production" and not (facilitator.facilitator_enabled() or x._settlement_private_key()))):
        return None
    return {"mode": mode, "payTo": requirements["payTo"], "minimum": int(requirements["amount"]),
            "minutes": x._credit_per_usdc_minutes()}


def prepare(pending, wallet, config):
    """Recover a lost settlement response by the indexed USDC authorization nonce."""
    import x402_verifier as x
    from eth_utils import keccak
    rpc = x._get_usdc_rpc_url()
    contract = x._get_usdc_contract()
    if int(x._dv._rpc(rpc, "eth_chainId", []), 16) != 8453:
        raise RuntimeError
    block = int(x._dv._rpc(rpc, "eth_blockNumber", []), 16)
    if "block" in pending:
        # Bound the query to this short-lived authorization's possible mining window.
        logs = x._dv._rpc(rpc, "eth_getLogs", [{
            "address": contract, "fromBlock": hex(pending["block"]),
            "toBlock": hex(min(block, pending["block"] + 256)),
            "topics": ["0x" + keccak(text="AuthorizationUsed(address,bytes32)").hex(),
                       "0x" + wallet[2:].zfill(64), pending["nonce"]],
        }])
        if not isinstance(logs, list):
            raise RuntimeError
        if logs:
            pending["tx"] = logs[0]["transactionHash"].lower()
            return
        if pending["validBefore"] + 30 > time.time():
            return
    balance = x._dv._rpc(rpc, "eth_call", [
        {"to": contract, "data": "0x70a08231" + wallet[2:].zfill(64)}, "latest"])
    if int(balance, 16) < pending["units"]:
        return
    pending.update(block=block, validBefore=int(time.time()) + 120, recipient=config["payTo"])


def purchase(cur, wallet, pending, config, data):
    """One in-flight order per account. No provider response can credit minutes."""
    action = data["action"]
    order = data.get("order")
    if not isinstance(order, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", order):
        raise ValueError
    if action == "start" and not pending and config:
        units = data.get("units")
        if type(units) is not int or not config["minimum"] <= units <= 2**53 - 1:
            raise ValueError
        nonce = hashlib.sha256(("axonos/moonpay/" + wallet + "/" + order).encode()).hexdigest()
        pending = {"order": order, "nonce": "0x" + nonce, "units": units, "mode": config["mode"]}
    elif not pending or order != pending["order"]:
        raise ValueError
    elif action == "cancel" and "block" not in pending:
        pending = None
    elif action == "prepare" and config and config["mode"] == pending["mode"] == "production":
        if "tx" not in pending:
            prepare(pending, wallet, config)
    elif action == "finish" and pending.get("tx"):
        cur.execute("""SELECT 1 FROM axgt_verified_deposits WHERE tx_hash=%s
                       AND wallet_address=%s AND payment_rail='usdc' AND credit_source='onchain'""",
                    (pending["tx"], wallet))
        if cur.fetchone():
            pending = None
    else:
        raise ValueError
    cur.execute("UPDATE axgt_privy_accounts SET pending=%s WHERE wallet_address=%s",
                (json.dumps(pending) if pending else None, wallet))
    return pending


def account_session(cur, token, data):
    cur.execute("""SELECT wallet_address FROM axgt_auth_tokens WHERE token=%s AND
                   ((status='account' AND expires_at > extract(epoch FROM statement_timestamp()))
                    OR (status='account_grace' AND grace_until > extract(epoch FROM statement_timestamp())))""",
                (token,))
    row = cur.fetchone()
    if not row:
        return {"authenticated": False}
    wallet, = row
    if data is not None and data.get("wallet") != wallet:
        raise ValueError
    if data and data["action"] == "logout":
        cur.execute("""DELETE FROM axgt_auth_tokens WHERE wallet_address=%s
                       AND status IN ('account','account_grace')""", (wallet,))
        return {"authenticated": False}
    lock = " FOR UPDATE" if data else ""
    cur.execute("SELECT pending FROM axgt_privy_accounts WHERE wallet_address=%s" + lock, (wallet,))
    pending, = cur.fetchone()
    config = funding_config()
    if data is not None:
        pending = purchase(cur, wallet, pending, config, data)
    return {"authenticated": True, "wallet_address": wallet, "pending": pending, "funding": config}


def handle(handler, *, connect, issue, cookie_name, cookie, clear_cookie, ttl, client_ip, limiter,
           verify_challenge, is_guest):
    def reply(status, data, session=None):
        return handler._send_json(status, data, set_cookie=session, no_cache=True)

    app = app_id()
    if not app:
        return reply(404, {"error": "Unavailable"})
    origin = os.getenv("AXGT_PUBLIC_BASE_URL", "").rstrip("/")
    headers = handler.headers
    if (not re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]+)?", origin)
            or headers.get_all("Host") != [origin[8:]] or not handler._request_https()):
        return reply(403, {"error": "HTTPS origin required"})
    try:
        jar = SimpleCookie(headers.get("Cookie", ""))
    except CookieError:
        return reply(400, {"error": "Invalid cookie"})
    try:
        flow = pending_login(jar, connect)
    except Exception:
        return reply(503, {"error": "Sign-in unavailable"})
    if not flow and not ui_enabled():
        return reply(404, {"error": "Unavailable"})
    if handler.command == "GET" and handler.path.split("?", 1)[0] == "/account/sign-in":
        try:
            page = PAGE.read_bytes().replace(b"__PRIVY_APP_ID__", app.encode("ascii"))
            page = page.replace(b"__AXONLIFE_FLOW__", flow.hex().encode("ascii") if flow else b"")
        except OSError:
            return reply(503, {"error": "Account page unavailable"})
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(page)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                            "font-src 'self'; img-src 'self'; "
                            "style-src 'self' 'unsafe-inline'; connect-src 'self' https://auth.privy.io https://api.moonpay.com; "
                            "frame-src https://auth.privy.io; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        handler.end_headers()
        handler.wfile.write(page)
        return

    if handler.path != "/api/auth/account":
        return reply(400, {"error": "Unexpected request target"})
    if flow and handler.command == "GET":
        return reply(200, {"authenticated": False})
    token = jar[cookie_name].value if cookie_name in jar else ""
    data = None
    if handler.command == "POST":
        if (headers.get_all("Origin") != [origin] or headers.get_all("Content-Type") != ["application/json"]
                or len(headers.get_all("Content-Length", [])) != 1 or headers.get_all("Transfer-Encoding")):
            return reply(403, {"error": "Expected a same-origin JSON request"})
        if limiter is not None and not limiter.allow("account:" + client_ip):
            return reply(429, {"error": "Try again later"})
        data, error = handler._read_bounded_json_body(16384, read_timeout_seconds=3)
        if error or not isinstance(data, dict):
            return reply(413 if error == "too_large" else 400, {"error": "Invalid request"})
        if flow and data.pop("axonlife_flow", None) != flow.hex():
            return reply(403, {"error": "Start sign-in again in AxonLife"})
        if set(data) == {"access_token", "identity_token", "message", "signature"}:
            try:
                subject, wallet, remaining = verify(data, app)
                if (remaining < 1 or is_guest(wallet) or not isinstance(data["message"], str)
                        or not isinstance(data["signature"], str)
                        or not verify_challenge(wallet, data["message"], data["signature"])):
                    raise ValueError
            except (jwt.PyJWTError, KeyError, ValueError, TypeError, OverflowError, RecursionError):
                return reply(401, {"error": "Sign-in failed"})
            conn = connect()
            if not conn:
                return reply(503, {"error": "Session unavailable"})
            try:
                with conn, conn.cursor() as cur:
                    if not bind(cur, subject, wallet):
                        return reply(409, {"error": "Account binding changed"})
                    if flow:
                        # Rotate the browser handle and consume the proof exactly
                        # once. An AxonLife login never issues an AxonOS token.
                        proof = secrets.token_urlsafe(32)
                        cur.execute("""UPDATE axonvault_identity.privy_logins
                            SET handle=%s, wallet=%s, expires=LEAST(expires,statement_timestamp()+%s*interval '1 second')
                            WHERE handle=%s AND wallet IS NULL AND expires>statement_timestamp()""",
                            (hashlib.sha256(proof.encode("ascii")).digest(), wallet, remaining, flow))
                        if cur.rowcount != 1:
                            conn.rollback()
                            return reply(409, {"error": "Start sign-in again in AxonLife"})
                if flow:
                    return reply(200, {"axonlife": True},
                                 f"{LOGIN_COOKIE}={proof}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=300")
                bearer, lifetime = issue(wallet, custom_ttl=min(ttl, remaining), account=True)
            except Exception:
                return reply(503, {"error": "Session unavailable"})
            finally:
                conn.close()
            return reply(200, {"authenticated": True, "wallet_address": wallet}, cookie(bearer, lifetime))
        if flow or data.get("action") not in ("logout", "start", "cancel", "prepare", "finish"):
            return reply(400, {"error": "Invalid request"})

    if not re.fullmatch(r"p\.[A-Za-z0-9_-]{43}", token):
        return reply(401 if data else 200, {"authenticated": False})
    conn = connect()
    if not conn:
        return reply(503, {"error": "Session unavailable"})
    try:
        with conn, conn.cursor() as cur:
            result = account_session(cur, token, data)
    except ValueError:
        return reply(409, {"error": "Check the current purchase before continuing"})
    except Exception:
        return reply(503, {"error": "Session or payment service unavailable"})
    finally:
        conn.close()
    logout = bool(data and data["action"] == "logout")
    code = 401 if data and not logout and not result["authenticated"] else 200
    return reply(code, result, clear_cookie() if logout else None)
