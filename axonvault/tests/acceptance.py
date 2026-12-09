"""Exercise the public wire contract from the isolated Compose client.

Device keys and the signed, wrapped test package below are software fixtures.
The mobile projects own the native pairing codec and on-device key storage.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from eth_account import Account
from eth_account.messages import encode_defunct

ORIGIN = os.environ["TEST_ORIGIN"]
assert ORIGIN == "https://app.axonos.test:8443"
DOMAIN = urlsplit(ORIGIN).netloc
CALLBACK = "io.axondao.axonlife.oauth:/callback"
PROFILES = {p: json.loads(Path(f"/profiles/{p}/axon-health-service.json").read_text())
            for p in ["android", "ios"]}
PUBLIC_ORIGIN = "https://app.axonos.io"


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def encode(obj):
    return json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()


def browser():
    s = requests.Session()
    s.trust_env = False
    s.verify = "/ca.pem"
    return s


native = browser()


def http(method, path, expected=200, session=None, **kwargs):
    response = (session or native).request(method, ORIGIN + path, allow_redirects=False, timeout=12, **kwargs)
    assert response.status_code == expected, f"{method} {path.split('?')[0]} expected {expected}, got {response.status_code}"
    return response


def sign_in(web, wallet):
    params = {"wallet_address": wallet.address}
    message = http("GET", "/api/auth/challenge", params=params, session=web).json()["challenge"]
    assert wallet.address.lower() in message
    signed = wallet.sign_message(encode_defunct(text=message))
    proof = dict(params, message=message, signature="0x" + bytes(signed.signature).hex())
    response = http("POST", "/api/auth/verify-wallet", session=web, json=proof)
    assert web.cookies.get("axgt_auth_token") and not response.json()["verified"]
    assert "HttpOnly" in response.headers["Set-Cookie"] and "Secure" in response.headers["Set-Cookie"]


def grant(web, platform, wallet, check=False):
    profile = PROFILES[platform]
    client = profile["clientID"]
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    params = dict(client_id=client, redirect_uri=CALLBACK, response_type="code", state=state,
                  resource=profile["audience"], scope="axonlife:account", code_challenge_method="S256",
                  code_challenge=b64(hashlib.sha256(verifier.encode()).digest()))
    path = "/oauth/authorize"
    resp = http("GET", path, session=web, params=params)
    assert wallet.address.lower() in resp.text and "no-store" in resp.headers["Cache-Control"]
    ticket = re.search(r'name="ticket" value="([\w-]+)"', resp.text).group(1)
    decision = {"ticket": ticket, "decision": "allow"}
    origin = {"Origin": ORIGIN}
    if check:
        fresh = http("GET", path, params=params)
        assert 'name="ticket"' not in fresh.text and "AxonOS wallet sign-in" in fresh.text
        http("POST", path, 401, headers=origin, data=decision)
        http("POST", path, 403, session=web, headers={"Origin": "https://elsewhere.test"}, data=decision)
        http("GET", path, 400, session=web, params=dict(params, code_challenge_method="plain"))
        http("GET", path, 400, session=web, params=dict(params, redirect_uri=CALLBACK + "/extra"))
        http("GET", path, 400, session=web, params=dict(params, resource="urn:other"))
        cancel = re.search(r'name="ticket" value="([\w-]+)"',
                           http("GET", path, session=web, params=params).text).group(1)
        denied = http("POST", path, 303, session=web, headers=origin, data={"ticket": cancel, "decision": "deny"})
        assert parse_qs(urlsplit(denied.headers["Location"]).query) == {"error": ["access_denied"], "state": [state]}
    r = http("POST", path, 303, session=web, headers=origin, data=decision)
    callback, query = r.headers["Location"].split("?", 1)
    result = parse_qs(query)
    assert callback == CALLBACK and result["state"] == [state]
    form = dict(grant_type="authorization_code", code=result["code"][0], code_verifier=verifier,
                client_id=client, redirect_uri=CALLBACK)
    if check:
        http("POST", path, 400, session=web, headers=origin, data=decision)
        for change in [dict(code_verifier=secrets.token_urlsafe(48)), dict(client_id=PROFILES["ios"]["clientID"]),
                       dict(redirect_uri=CALLBACK + "/extra"), dict(resource="urn:other")]:
            http("POST", "/oauth/token", 400, data=dict(form, **change))
        # Separate TLS clients race a single code. Exactly one consumes it.
        def exchange(_):
            with browser() as s:
                return s.post(ORIGIN + "/oauth/token", data=form, timeout=10)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(exchange, range(2)))
        assert sorted(r.status_code for r in replies) == [200, 400]
        tokens = next(r.json() for r in replies if r.ok)
    else:
        tokens = http("POST", "/oauth/token", data=form).json()
    assert tokens["token_type"] == "Bearer" and 0 < tokens["expires_in"] <= 3600
    return tokens["access_token"]


def api(method, path, token=None, body=None, expected=200):
    headers = {"Authorization": "Bearer " + token} if token else {}
    r = http(method, "/vault/v1/" + path, expected, headers=headers, json=body)
    assert "no-store" in r.headers["Cache-Control"]
    return r.json()


class Device:
    def __init__(self):
        self.signer = ed25519.Ed25519PrivateKey.generate()
        self.exchange = ec.generate_private_key(ec.SECP256R1())
        self.key = b64(self.signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
        self.public = self.exchange.public_key().public_bytes(serialization.Encoding.X962,
                                                              serialization.PublicFormat.UncompressedPoint)
        self.local_consent = set()
        self.root = None

    def proof(self, challenge):
        assert f"Domain: {DOMAIN}\n" in challenge["message"]
        assert f"Nonce: {challenge['id']}\n" in challenge["message"]
        assert challenge["expiresAt"] > time.time() * 1000
        return {"id": challenge["id"], "signature": b64(self.signer.sign(challenge["message"].encode()))}

    def login(self, token, account=None, expected=200):
        body = {"publicKey": self.key}
        if account:
            body["existingAccountId"] = account
        c = api("POST", "account/challenge", token, body)
        assert self.key in c["message"] and (not account or account in c["message"])
        result = api("POST", "account/verify", body=self.proof(c), expected=expected)
        if expected == 200:
            self.account, self.token = result["accountId"], result["token"]

    def call(self, method, path, body=None, expected=200):
        return api(method, path, self.token, body, expected)

    def wrap_key(self, peer_public, context):
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), peer_public)
        shared = self.exchange.exchange(ec.ECDH(), peer)
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=context).derive(shared)

    def encrypt(self, category, revision, rows):
        assert category in self.local_consent
        nonce = secrets.token_bytes(12)
        return b64(nonce + AESGCM(self.root).encrypt(nonce, encode(rows), self.aad(category, revision)))

    def restore(self, category, revision, snapshot):
        if category not in self.local_consent:
            raise PermissionError(category)
        blob = unb64(snapshot)
        return json.loads(AESGCM(self.root).decrypt(blob[:12], blob[12:], self.aad(category, revision)))

    def aad(self, category, revision):
        return encode([PROFILES["ios"]["recipient"], self.account, 0, category, revision])


def pair(owner, peer, access, stranger):
    # Sign the proposed target key, then compare it with the primary's displayed pairing.
    request = encode([DOMAIN, owner.account, peer.key, b64(peer.public)])
    peer.signer.public_key().verify(peer.signer.sign(request), request)
    assert owner.call("GET", "devices") == {"publicKeys": [], "deviceRevision": 0}
    c = owner.call("POST", "devices/challenge", {"action": "enroll", "publicKey": peer.key})
    for line in ["Intent: enroll a secondary device", owner.account, owner.key, peer.key, "Device revision: 0"]:
        assert line in c["message"]
    owner.call("POST", "devices/verify", owner.proof(c))
    assert owner.call("GET", "devices") == {"publicKeys": [peer.key], "deviceRevision": 1}
    peer.login(stranger, owner.account, 401)
    peer.login(access, owner.account)
    assert peer.account == owner.account
    trusted = peer.call("GET", "account/primary")["publicKey"]
    assert trusted == owner.key
    # Out-of-band software pairing fixture. The service receives neither sync root.
    context = encode([DOMAIN, owner.account, 0, owner.key, peer.key, b64(owner.public), b64(peer.public)])
    nonce = secrets.token_bytes(12)
    key = owner.wrap_key(peer.public, context)
    package = nonce + AESGCM(key).encrypt(nonce, owner.root, context)
    signature = owner.signer.sign(context + package)
    ed25519.Ed25519PublicKey.from_public_bytes(unb64(trusted)).verify(signature, context + package)
    peer.root = AESGCM(peer.wrap_key(owner.public, context)).decrypt(nonce, package[12:], context)


def health(owner, peer):
    epoch = owner.call("GET", "health/epoch")
    assert epoch == {"epoch": 0, "retention": {"snapshotDays": 7, "receiptDays": 3}}
    path = "health/epochs/0/"
    consent = path + "consent"
    def set_scopes(device, rev, scopes, expected=200):
        return device.call("PUT", consent, dict(version=1, expectedRevision=rev, scopes=scopes,
                                                retention=epoch["retention"]), expected)
    assert owner.call("GET", consent)["scopes"] == []
    activity, sleep = "health:activity", "health:sleep"
    set_scopes(peer, 0, [activity], 403)
    for cat in ["activity", "sleep"]:
        owner.call("GET", path + "sync/" + cat, expected=403)
    res = set_scopes(owner, 0, [activity])
    assert res["recipient"] == PROFILES["ios"]["recipient"] and res["scopes"] == [activity]
    peer.call("GET", path + "sync/sleep", expected=403)
    owner.local_consent.add("activity")
    records = {"activity": [{"date": "2026-01-03", "steps": 321, "distanceM": 180}],
               "sleep": [{"date": "2026-01-03", "totalMinutes": 425}]}
    def upload(cat, grant):
        value = owner.encrypt(cat, 1, records[cat])
        assert encode(records[cat]) not in unb64(value)
        body = dict(expectedRevision=0, consentRevision=grant, snapshot=value)
        assert owner.call("PUT", path + "sync/" + cat, body)["revision"] == 1
        return body
    first = upload("activity", 1)
    owner.call("PUT", path + "sync/sleep", first, 403)
    try:
        peer.restore("activity", 1, first["snapshot"])
    except PermissionError:
        pass
    else:
        raise AssertionError("Secondary did not require local approval")
    assert set_scopes(owner, 1, [activity, sleep])["revision"] == 2
    owner.local_consent.add("sleep")
    second = upload("sleep", 2)
    peer.local_consent.update(["activity", "sleep"])
    for cat, original in [("activity", first), ("sleep", second)]:
        saved = peer.call("GET", path + "sync/" + cat)
        assert saved["snapshot"] == original["snapshot"]
        assert peer.restore(cat, saved["revision"], saved["snapshot"]) == records[cat]
        try:
            peer.restore(cat, saved["revision"] + 1, saved["snapshot"])
        except InvalidTag:
            pass
        else:
            raise AssertionError("Context change failed to invalidate the ciphertext")
    print("PASS separate activity and sleep grants, local approval, encrypted restore of both categories")
    assert set_scopes(peer, 2, [sleep])["revision"] == 3
    for device in [peer, owner]:
        device.call("GET", path + "sync/activity", expected=403)
        device.call("PUT", path + "sync/activity", first, 403)
        assert device.call("GET", path + "sync/sleep")["snapshot"] == second["snapshot"]
    set_scopes(owner, 2, [activity, sleep], 409)
    set_scopes(owner, 3, [activity, sleep])
    assert owner.call("GET", path + "sync/activity") == {"revision": 2, "snapshot": None}
    owner.call("PUT", path + "sync/activity", first, 409)
    set_scopes(peer, 4, [])
    set_scopes(owner, 5, [sleep])
    assert peer.call("GET", path + "sync/sleep") == {"revision": 2, "snapshot": None}
    set_scopes(peer, 6, [])
    print("PASS account-wide withdrawal, unaffected category, stale write denial, empty objects after regrant")


def main():
    for attempt in range(50):
        try:
            meta = http("GET", "/.well-known/oauth-authorization-server").json()
            http("GET", "/api/auth/challenge", 400)
            break
        except (requests.ConnectionError, AssertionError):
            if attempt == 49:
                raise
            time.sleep(1)
    assert meta["issuer"] == ORIGIN and meta["code_challenge_methods_supported"] == ["S256"]
    for p in PROFILES.values():
        assert p["issuer"] == PUBLIC_ORIGIN and p["serviceURL"] == PUBLIC_ORIGIN + "/vault/v1"
        assert p["authorizationEndpoint"].replace(PUBLIC_ORIGIN, ORIGIN) == meta["authorization_endpoint"]
        assert p["tokenEndpoint"].replace(PUBLIC_ORIGIN, ORIGIN) == meta["token_endpoint"]
    http("GET", "/vault/v1", 404)
    http("GET", "/vault/v1/proof/challenge", 404)
    user, other_user = Account.create(), Account.create()
    android_web, ios_web, other_web = browser(), browser(), browser()
    sign_in(android_web, user)
    android = grant(android_web, "android", user, check=True)
    sign_in(ios_web, user)
    ios = grant(ios_web, "ios", user)
    sign_in(other_web, other_user)
    other = grant(other_web, "ios", other_user)
    payloads = [json.loads(unb64(t.split(".")[1])) for t in [android, ios, other]]
    assert payloads[0]["sub"] == payloads[1]["sub"] != payloads[2]["sub"]
    for claims in payloads:
        assert user.address.lower() not in json.dumps(claims).lower()
    print("PASS web wallet sign-in, uncredited wallet, two public PKCE clients, concurrent one-use code, distinct wallet subjects")
    owner, peer = Device(), Device()
    api("POST", "account/challenge", body={"publicKey": owner.key}, expected=401)
    owner.login(android)
    peer.login(ios, expected=403)
    owner.root = AESGCM.generate_key(256)
    pair(owner, peer, ios, other)
    print("PASS independent device keys, primary-authorized enrollment, same account, other wallet denied")
    health(owner, peer)
    peer.call("POST", "logout", {})
    peer.call("GET", "health/epoch", expected=401)
    print("PASS device logout")


if __name__ == "__main__":
    main()
