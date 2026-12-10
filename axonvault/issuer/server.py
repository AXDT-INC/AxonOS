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
from flask import Flask, abort, g, jsonify, redirect, render_template, request

CLIENTS = {"io.axondao.axonlife.android": "Android", "io.axondao.axonlife.ios": "iOS"}
CALLBACK = "io.axondao.axonlife.oauth:/callback"
AUDIENCE = "urn:axonlife:private-sync"
SCOPE = "axonlife:account"
TOKEN_SECONDS = 300


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def digest(value):
    return hashlib.sha256(value.encode("ascii")).digest()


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
    roster = os.environ.get("AXON_PILOT_SUBJECTS")
    if url.hostname == "app.axonos.io" and not roster:
        raise ValueError("Production issuer requires a pilot subject list")
    if roster:
        pilot_subjects(roster)

    def pilot_allowed(sub):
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
            response.headers["Content-Security-Policy"] += f"; style-src 'nonce-{g.style_nonce}'"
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

    @app.errorhandler(400)
    def invalid(_):
        return jsonify(error="invalid_request"), 400

    @app.get("/.well-known/oauth-authorization-server")
    def metadata():
        return jsonify(issuer=origin, authorization_endpoint=origin + "/oauth/authorize",
                       token_endpoint=origin + "/oauth/token", jwks_uri=origin + "/oauth/jwks",
                       grant_types_supported=["authorization_code"], scopes_supported=[SCOPE],
                       response_types_supported=["code"], code_challenge_methods_supported=["S256"],
                       token_endpoint_auth_methods_supported=["none"])

    @app.get("/oauth/jwks")
    def jwks():
        return jsonify(keys=[jwk])

    @app.get("/oauth/authorize")
    def authorize():
        p = fields(request.args, ("response_type", "client_id", "redirect_uri", "resource",
                                  "scope", "code_challenge_method", "code_challenge", "state"))
        if (p["client_id"] not in CLIENTS or p["redirect_uri"] != CALLBACK or
                p["response_type"] != "code" or p["code_challenge_method"] != "S256" or
                p["scope"] != SCOPE or p["resource"] != AUDIENCE or
                not re.fullmatch(r"[A-Za-z0-9_-]{43}", p["code_challenge"]) or
                not re.fullmatch(r"[A-Za-z0-9._~-]{16,256}", p["state"])):
            abort(400)
        address = wallet()
        ticket = None
        if address:
            sub = subject(address)
            if not pilot_allowed(sub):
                return jsonify(error="access_denied"), 403
            ticket = secrets.token_urlsafe(32)
            now = int(time.time())
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("DELETE FROM grants WHERE expires <= ?", (now,))
                db.execute("INSERT INTO grants VALUES (?,?,?,?,?,?,?,NULL)",
                           (digest(ticket), digest(request.cookies[cookie_name]), sub, p["client_id"], p["code_challenge"],
                            p["state"], now + 300))
        g.style_nonce = secrets.token_urlsafe(24)
        g.nonce = secrets.token_urlsafe(24)
        cancel = CALLBACK + "?" + urlencode({"error": "access_denied", "state": p["state"]})
        return render_template("authorize.html", address=address, ticket=ticket, nonce=g.nonce,
                               cancel=cancel, platform=CLIENTS[p["client_id"]])

    @app.post("/oauth/authorize")
    def decide():
        if request.headers.get("Origin") != origin:
            abort(403)
        p = fields(request.form, ("ticket", "decision"), ("return_mode",))
        if (p["decision"] not in {"allow", "deny"} or p.get("return_mode", "redirect") not in {"redirect", "link"}
                or not re.fullmatch(r"[\w-]{43}", p["ticket"], re.ASCII)):
            abort(400)
        address = wallet()
        if not address:
            abort(401)
        if p["decision"] == "allow" and not pilot_allowed(subject(address)):
            return jsonify(error="access_denied"), 403
        now = int(time.time())
        code = secrets.token_urlsafe(32)
        lookup = (digest(p["ticket"]), digest(request.cookies[cookie_name]), subject(address), now)
        where = " WHERE ticket=? AND browser=? AND subject=? AND expires>? AND code IS NULL RETURNING state"
        with closing(sqlite3.connect(database)) as db, db:
            if p["decision"] == "allow":
                row = db.execute("UPDATE grants SET code=?, expires=?" + where,
                                 (digest(code), now + 60, *lookup)).fetchone()
                result = {"code": code}
            else:
                row = db.execute("DELETE FROM grants" + where, lookup).fetchone()
                result = {"error": "access_denied"}
        if not row:
            abort(400)
        callback = CALLBACK + "?" + urlencode({**result, "state": row[0]})
        # Some system browsers require a user gesture for a private-use URI.
        # The browser response gives that gesture a first-party, no-store page.
        if p.get("return_mode") == "link":
            g.style_nonce = secrets.token_urlsafe(24)
            return render_template("return.html", callback=callback)
        return redirect(callback, 303)

    @app.post("/oauth/token")
    def token():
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
                                AND expires>? RETURNING subject""",
                             (digest(p["code"]), p["client_id"], b64(digest(p["code_verifier"])), now)).fetchone()
            if not row:
                return jsonify(error="invalid_grant"), 400
            if not pilot_allowed(row[0]):
                return jsonify(error="invalid_grant"), 400
            access = jwt.encode(dict(iss=origin, sub=row[0], aud=AUDIENCE, client_id=p["client_id"],
                                     scope=SCOPE, iat=now, exp=now + TOKEN_SECONDS,
                                     jti=secrets.token_urlsafe(24)),
                                key, algorithm="RS256", headers={"typ": "at+jwt", "kid": kid})
        return jsonify(access_token=access, token_type="Bearer", expires_in=TOKEN_SECONDS, scope=SCOPE)

    return app


if __name__ == "__main__":
    from gevent.pywsgi import WSGIServer
    os.umask(0o077)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_3
    tls.load_cert_chain(os.environ["AXON_TLS_CERT"], os.environ["AXON_TLS_KEY"])
    WSGIServer(("0.0.0.0", 8443), create_app(), ssl_context=tls, log=None, error_log=None).serve_forever()
