"""Wallet-backed OAuth authorization server for the two public AxonLife clients."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import ssl
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import jwt
import psycopg2
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_keys.exceptions import BadSignature
from eth_utils.exceptions import ValidationError
from flask import Flask, abort, g, jsonify, redirect, render_template, request

CLIENTS = {"io.axondao.axonlife.android": "Android", "io.axondao.axonlife.ios": "iOS"}
CALLBACK = "io.axondao.axonlife.oauth:/callback"
AUDIENCE = "urn:axonlife:private-sync"
SCOPE = "axonlife:account"
TOKEN_SECONDS = 300
WALLET_GRANT = "urn:axonlife:grant-type:wallet-signature"
WALLET_FIELDS = ("address", "client_id", "resource", "scope")
CHALLENGE_SECONDS = 180
CHALLENGES_PER_WALLET = 6
CHALLENGES_PER_MINUTE = 120
LOGIN_COOKIE = "__Host-axonlife-login"


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def digest(value):
    return hashlib.sha256(value.encode("ascii")).digest()


def signed_transcript(row):
    return "\n".join(("AxonVault sign-in v1", f"Issuer: {row['issuer']}", f"Wallet: {row['address']}",
                      f"Client: {row['client']}", f"Resource: {row['resource']}", f"Scope: {row['scope']}",
                      f"Nonce: {row['nonce']}", f"Expires: {row['expires']}", f"S256: {row['challenge']}"))


def pilot_subjects(path):
    subjects = json.loads(Path(path).read_text())
    if (not isinstance(subjects, list) or len(subjects) > 256
            or any(not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", s) for s in subjects)):
        raise ValueError("Invalid pilot subject list")
    return subjects


def create_app():
    origin = os.environ["AXON_VAULT_ORIGIN"]
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or origin != "https://" + url.netloc
            or not re.fullmatch(r"[a-z0-9.-]+(:[0-9]+)?", url.netloc)):
        raise ValueError("Expected a canonical HTTPS origin")
    access_mode = os.environ.get("AXON_VAULT_ACCESS_MODE")
    if access_mode not in (None, "pilot", "public"):
        raise ValueError("AXON_VAULT_ACCESS_MODE must be pilot or public")
    public = access_mode == "public"
    roster = None if public else os.environ.get("AXON_PILOT_SUBJECTS")
    if not public and not roster and (access_mode == "pilot" or url.hostname == "app.axonos.io"):
        raise ValueError("Pilot access requires a pilot subject list")
    if roster:
        pilot_subjects(roster)
    wallet_grant_enabled = public or bool(roster)

    def account_allowed(sub):
        try:
            return not roster or sub in pilot_subjects(roster)
        except (ValueError, OSError):
            abort(503)

    key = serialization.load_pem_private_key(Path(os.environ["AXON_VAULT_SIGNING_KEY"]).read_bytes(), None)
    if not isinstance(key, rsa.RSAPrivateKey) or not 2048 <= key.key_size <= 8192:
        raise ValueError("Expected a 2048 to 8192 bit RSA signing key")
    public = key.public_key()
    kid = b64(hashlib.sha256(public.public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)).digest())
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public))
    jwk.update(kid=kid, use="sig", alg="RS256")
    subject_key = Path(os.environ["AXON_VAULT_SUBJECT_KEY"]).read_bytes()
    if len(subject_key) != 32:
        raise ValueError("Expected a 32-byte random subject key")
    dsn = Path(os.environ["AXON_VAULT_LOOKUP_DSN"]).read_text().strip()
    cookie_name = os.environ.get("AXGT_AUTH_COOKIE_NAME", "axgt_auth_token")
    database = os.environ.get("AXON_VAULT_CODES_DB", "/data/grants.sqlite")
    with closing(sqlite3.connect(database)) as db, db:
        # Losing the subject key would assign a second vault identity to every wallet.
        realm = hmac.digest(subject_key, ("realm\0" + origin).encode(), "sha256")
        db.execute("CREATE TABLE IF NOT EXISTS realm (id INTEGER PRIMARY KEY CHECK(id=1), tag BLOB NOT NULL)")
        db.execute("INSERT OR IGNORE INTO realm VALUES (1,?)", (realm,))
        if db.execute("SELECT tag FROM realm WHERE id=1").fetchone()[0] != realm:
            raise ValueError("Issuer origin or subject key changed for this database")
        db.execute("""CREATE TABLE IF NOT EXISTS grants (
            ticket BLOB PRIMARY KEY, browser BLOB NOT NULL, subject TEXT NOT NULL, client TEXT NOT NULL,
            challenge TEXT NOT NULL, state TEXT NOT NULL, expires INTEGER NOT NULL,
            code BLOB UNIQUE)""")
        db.execute("CREATE INDEX IF NOT EXISTS grants_expiry ON grants(expires)")
        db.execute("DELETE FROM grants WHERE expires<=?", (int(time.time()),))
        db.execute("""CREATE TABLE IF NOT EXISTS wallet_challenges (
            nonce TEXT PRIMARY KEY, issuer TEXT NOT NULL, address TEXT NOT NULL, client TEXT NOT NULL,
            resource TEXT NOT NULL, scope TEXT NOT NULL, challenge TEXT NOT NULL, expires INTEGER NOT NULL,
            eligible INTEGER NOT NULL, redeemed INTEGER NOT NULL DEFAULT 0)""")
        db.execute("CREATE INDEX IF NOT EXISTS wallet_challenge_expiry ON wallet_challenges(expires)")
        db.execute("DELETE FROM wallet_challenges WHERE expires<=?", (int(time.time()),))
        db.execute("CREATE TABLE IF NOT EXISTS wallet_challenge_rate (minute INTEGER PRIMARY KEY, count INTEGER NOT NULL)")

    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 8192

    @app.before_request
    def secure_request():
        if not request.is_secure or request.host != url.netloc:
            abort(400)
        if len(request.query_string) > 4096:
            abort(400)
        if request.method == "POST" and (request.query_string or
                request.mimetype != "application/x-www-form-urlencoded"):
            abort(400)

    @app.after_request
    def protect(response):
        response.headers["Cache-Control"] = "no-store"
        # Chromium applies the document referrer policy to the Origin of a form
        # POST. Send the origin alone so the approval's CSRF check can verify it.
        response.headers["Referrer-Policy"] = "strict-origin" if "nonce" in g else "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        scripts = f"script-src 'nonce-{g.nonce}'" if "nonce" in g else "script-src 'none'"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
            f"form-action 'self' io.axondao.axonlife.oauth:; connect-src 'self'; {scripts}")
        if "style_nonce" in g:
            response.headers["Content-Security-Policy"] += (
                f"; style-src 'nonce-{g.style_nonce}'; img-src {origin}/axon-x.png"
                f"; font-src {origin}/app/fonts/BrutalType-ExtraBold.woff2")
        return response

    def fields(data, required, optional=()):
        if (set(data) - set(required) - set(optional) or not set(required) <= set(data)
                or any(len(data.getlist(k)) != 1 or not data[k] for k in data)):
            abort(400)
        return data

    def wallet():
        cookie = request.cookies.get(cookie_name, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie):
            return None
        try:
            with closing(psycopg2.connect(dsn, connect_timeout=3)) as conn, conn.cursor() as cur:
                cur.execute("SELECT axonvault_identity.wallet_for_cookie(%s)", (cookie,))
                return cur.fetchone()[0]
        except psycopg2.Error:
            abort(503)

    def subject(address):
        return b64(hmac.digest(subject_key, (origin + "\0" + address.lower()).encode(), "sha256"))

    def access_token(sub, client):
        now = int(time.time())
        access = jwt.encode(dict(iss=origin, sub=sub, aud=AUDIENCE, client_id=client,
                                 scope=SCOPE, iat=now, exp=now + TOKEN_SECONDS, jti=secrets.token_urlsafe(24)),
                            key, algorithm="RS256", headers={"typ": "at+jwt", "kid": kid})
        return jsonify(access_token=access, token_type="Bearer", expires_in=TOKEN_SECONDS, scope=SCOPE)

    def wallet_fields(extra):
        p = fields(request.form, (*WALLET_FIELDS, *extra))
        if (not re.fullmatch(r"0x[0-9a-f]{40}", p["address"]) or p["client_id"] not in CLIENTS
                or p["resource"] != AUDIENCE or p["scope"] != SCOPE or request.headers.get("Authorization")):
            abort(400)
        return p

    @app.errorhandler(400)
    def invalid(_):
        return jsonify(error="invalid_request"), 400

    @app.errorhandler(psycopg2.Error)
    def lookup_unavailable(_):
        return jsonify(error="temporarily_unavailable"), 503

    @app.get("/.well-known/oauth-authorization-server")
    def metadata():
        return jsonify(issuer=origin, authorization_endpoint=origin + "/oauth/authorize",
                       token_endpoint=origin + "/oauth/token", jwks_uri=origin + "/oauth/jwks",
                       wallet_challenge_endpoint=origin + "/oauth/wallet/challenge",
                       grant_types_supported=["authorization_code", WALLET_GRANT], scopes_supported=[SCOPE],
                       response_types_supported=["code"], code_challenge_methods_supported=["S256"],
                       token_endpoint_auth_methods_supported=["none"])

    @app.get("/oauth/jwks")
    def jwks():
        return jsonify(keys=[jwk])

    def privy_available():
        # Set by the trusted gate proxy, which discards caller-supplied headers.
        return request.headers.get("X-AxonOS-Privy") == "1"

    def login_browser():
        values = request.cookies.getlist(LOGIN_COOKIE)
        if not privy_available() or len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", values[0]):
            abort(403)
        return digest(values[0])

    def authorization_params(data):
        p = fields(data, ("response_type", "client_id", "redirect_uri", "resource",
                          "scope", "code_challenge_method", "code_challenge", "state"))
        if (p["client_id"] not in CLIENTS or p["redirect_uri"] != CALLBACK or
                p["response_type"] != "code" or p["code_challenge_method"] != "S256" or
                p["scope"] != SCOPE or p["resource"] != AUDIENCE or
                not re.fullmatch(r"[A-Za-z0-9_-]{43}", p["code_challenge"]) or
                not re.fullmatch(r"[A-Za-z0-9._~-]{16,256}", p["state"])):
            abort(400)
        return p

    def authorization_page(p, *, address=None, ticket=None, resumed=False, denied=False):
        g.style_nonce = secrets.token_urlsafe(24)
        g.nonce = secrets.token_urlsafe(24)
        cancel = CALLBACK + "?" + urlencode({"error": "access_denied", "state": p["state"]})
        return render_template("authorize.html", address=address, ticket=ticket, nonce=g.nonce,
                               cancel=cancel, platform=CLIENTS[p["client_id"]], resumed=resumed,
                               denied=denied, retry="/oauth/authorize?" + urlencode(p) if denied else None,
                               login_params=p if (denied or not resumed) and privy_available() else None)

    def pilot_denial(client, challenge, state):
        # Only values from a validated request or its bound grant reach the retry form.
        p = dict(response_type="code", client_id=client, redirect_uri=CALLBACK, resource=AUDIENCE,
                 scope=SCOPE, code_challenge_method="S256", code_challenge=challenge, state=state)
        return authorization_page(p, denied=True), 403

    @app.get("/oauth/authorize")
    def authorize():
        resume = request.query_string == b"resume=privy"
        now = int(time.time())
        deadline = now + 300
        if resume:
            handle = login_browser()
            with closing(psycopg2.connect(dsn, connect_timeout=3)) as conn, conn, conn.cursor() as cur:
                cur.execute("SELECT * FROM axonvault_identity.take_privy(%s)", (handle,))
                row = cur.fetchone()
            if not row:
                abort(403)
            address, client, challenge, state, deadline = row
            p = dict(client_id=client, code_challenge=challenge, state=state)
            # Distinguish this grant from a wallet-cookie grant through redemption.
            browser = b"P" + handle
        else:
            p = authorization_params(request.args)
            address = wallet()
            if address:
                browser = digest(request.cookies[cookie_name])
        ticket = None
        if address:
            sub = subject(address)
            if not account_allowed(sub):
                return pilot_denial(p["client_id"], p["code_challenge"], p["state"])
            ticket = secrets.token_urlsafe(32)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("DELETE FROM grants WHERE expires <= ?", (now,))
                db.execute("INSERT INTO grants VALUES (?,?,?,?,?,?,?,NULL)",
                           (digest(ticket), browser, sub, p["client_id"], p["code_challenge"],
                            p["state"], deadline))
        return authorization_page(p, address=address, ticket=ticket, resumed=resume)

    @app.post("/oauth/authorize")
    def decide():
        if request.headers.get("Origin") != origin:
            abort(403)
        if "response_type" in request.form:
            if not privy_available():
                abort(403)
            params = authorization_params(request.form)
            handle = secrets.token_urlsafe(32)
            with closing(psycopg2.connect(dsn, connect_timeout=3)) as conn, conn, conn.cursor() as cur:
                cur.execute("SELECT axonvault_identity.begin_privy(%s,%s,%s,%s)",
                            (digest(handle), params["client_id"], params["code_challenge"], params["state"]))
            response = redirect("/account/sign-in", 303)
            response.set_cookie(LOGIN_COOKIE, handle, secure=True, httponly=True, samesite="Lax", max_age=300)
            return response
        p = fields(request.form, ("ticket", "decision"), ("return_mode", "privy"))
        if (p["decision"] not in {"allow", "deny"} or p.get("return_mode", "redirect") not in {"redirect", "link"}
                or p.get("privy", "1") != "1"
                or not re.fullmatch(r"[\w-]{43}", p["ticket"], re.ASCII)):
            abort(400)
        now = int(time.time())
        code = secrets.token_urlsafe(32)
        if "privy" in p:
            browser = b"P" + login_browser()
            with closing(sqlite3.connect(database)) as db:
                row = db.execute("SELECT subject FROM grants WHERE ticket=? AND browser=? AND expires>? AND code IS NULL",
                                 (digest(p["ticket"]), browser, now)).fetchone()
            if not row:
                abort(400)
            sub = row[0]
        else:
            address = wallet()
            if not address:
                abort(401)
            browser, sub = digest(request.cookies[cookie_name]), subject(address)
        lookup = (digest(p["ticket"]), browser, sub, now)
        where = " WHERE ticket=? AND browser=? AND subject=? AND expires>? AND code IS NULL"
        allowed = p["decision"] == "allow" and account_allowed(sub)
        with closing(sqlite3.connect(database)) as db, db:
            if allowed:
                row = db.execute("UPDATE grants SET code=?, expires=?" + where + " RETURNING state",
                                 (digest(code), now + 60, *lookup)).fetchone()
                result = {"code": code}
            else:
                row = db.execute("DELETE FROM grants" + where + " RETURNING state,client,challenge", lookup).fetchone()
                result = {"error": "access_denied"}
        if not row:
            abort(400)
        if p["decision"] == "allow" and not allowed:
            return pilot_denial(row[1], row[2], row[0])
        callback = CALLBACK + "?" + urlencode({**result, "state": row[0]})
        # Some system browsers require a user gesture for a private-use URI.
        # The browser response gives that gesture a first-party, no-store page.
        if p.get("return_mode") == "link":
            g.style_nonce = secrets.token_urlsafe(24)
            response = app.make_response(render_template("return.html", callback=callback))
        else:
            response = redirect(callback, 303)
        if "privy" in p:
            response.delete_cookie(LOGIN_COOKIE, secure=True, httponly=True, samesite="Lax")
        return response

    @app.post("/oauth/wallet/challenge")
    def wallet_challenge():
        p = wallet_fields(("code_challenge_method", "code_challenge"))
        challenge = p["code_challenge"]
        if p["code_challenge_method"] != "S256" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
            abort(400)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            minute = now // 60
            db.execute("DELETE FROM wallet_challenges WHERE expires<=?", (now,))
            db.execute("DELETE FROM wallet_challenge_rate WHERE minute<>?", (minute,))
            counted = db.execute("""INSERT INTO wallet_challenge_rate VALUES (?,1)
                ON CONFLICT(minute) DO UPDATE SET count=count+1 WHERE count<? RETURNING count""",
                                 (minute, CHALLENGES_PER_MINUTE)).fetchone()
            if not counted:
                return jsonify(error="rate_limited"), 429, {"Retry-After": str(60 - now % 60)}
            count, first_expiry = db.execute("SELECT COUNT(*), MIN(expires) FROM wallet_challenges WHERE address=?",
                                             (p["address"],)).fetchone()
            if count >= CHALLENGES_PER_WALLET:
                return jsonify(error="rate_limited"), 429, {"Retry-After": str(first_expiry - now)}
            # An unsigned request must not reveal whether an address belongs to the pilot.
            address = p["address"]
            eligible = wallet_grant_enabled and not address.startswith("0x6775657374") and account_allowed(subject(address))
            nonce, expires = secrets.token_hex(32), now + CHALLENGE_SECONDS
            db.execute("""INSERT INTO wallet_challenges(nonce,issuer,address,client,resource,scope,challenge,expires,eligible)
                VALUES (?,?,?,?,?,?,?,?,?)""",
                       (nonce, origin, address, p["client_id"], AUDIENCE, SCOPE, challenge, expires, eligible))
        return jsonify(nonce=nonce, expires_at=expires)

    def wallet_token():
        p = wallet_fields(("grant_type", "nonce", "signature", "code_verifier"))
        if (not re.fullmatch(r"[0-9a-f]{64}", p["nonce"]) or
                not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", p["code_verifier"])):
            abort(400)
        invalid_grant = {"error": "invalid_grant"}, 400
        if not re.fullmatch(r"(?:0x)?[a-fA-F0-9]{128}(?:00|01|1[bBcC])", p["signature"]):
            return invalid_grant
        with closing(sqlite3.connect(database)) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT * FROM wallet_challenges WHERE nonce=? AND issuer=? AND address=?
                AND client=? AND resource=? AND scope=? AND redeemed=0 AND expires>?""",
                             (p["nonce"], origin, p["address"], p["client_id"], p["resource"], p["scope"],
                              int(time.time()))).fetchone()
            if not row or not hmac.compare_digest(row["challenge"], b64(digest(p["code_verifier"]))):
                return invalid_grant
            try:
                signer = Account.recover_message(encode_defunct(text=signed_transcript(row)), signature=p["signature"])
            except (ValueError, BadSignature, ValidationError):
                return invalid_grant
            if signer.lower() != row["address"]:
                return invalid_grant
            # Keep redeemed rows until expiry so redemption cannot reset the issuance quota.
            used = db.execute("""UPDATE wallet_challenges SET redeemed=1
                WHERE nonce=? AND redeemed=0 AND expires>unixepoch()""", (row["nonce"],))
            if used.rowcount != 1 or not row["eligible"] or not wallet_grant_enabled:
                return invalid_grant
            sub = subject(row["address"])
            if not account_allowed(sub):
                return invalid_grant
            return access_token(sub, row["client"])

    @app.post("/oauth/token")
    def token():
        if request.form.get("grant_type") == WALLET_GRANT:
            return wallet_token()
        p = fields(request.form, ("grant_type", "code", "client_id", "redirect_uri", "code_verifier"),
                   ("resource",))
        if p["grant_type"] != "authorization_code":
            return jsonify(error="unsupported_grant_type"), 400
        if (p["client_id"] not in CLIENTS or request.headers.get("Authorization") or
                p.get("resource", AUDIENCE) != AUDIENCE or p["redirect_uri"] != CALLBACK or
                not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", p["code_verifier"]) or
                not re.fullmatch(r"[A-Za-z0-9_-]{43}", p["code"])):
            abort(400)
        now = int(time.time())
        with closing(sqlite3.connect(database)) as db, db:
            row = db.execute("""DELETE FROM grants WHERE code=? AND client=? AND challenge=?
                                AND expires>? AND (length(browser)=32 OR ?) RETURNING subject""",
                             (digest(p["code"]), p["client_id"], b64(digest(p["code_verifier"])), now,
                              privy_available())).fetchone()
            if not row:
                return jsonify(error="invalid_grant"), 400
            if not account_allowed(row[0]):
                return jsonify(error="invalid_grant"), 400
            return access_token(row[0], p["client_id"])

    return app


if __name__ == "__main__":
    from gevent.pywsgi import WSGIServer
    os.umask(0o077)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_3
    tls.load_cert_chain(os.environ["AXON_TLS_CERT"], os.environ["AXON_TLS_KEY"])
    WSGIServer(("0.0.0.0", 8443), create_app(), ssl_context=tls, log=None, error_log=None).serve_forever()
