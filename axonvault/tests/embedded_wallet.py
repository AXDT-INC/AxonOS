"""Exercise the embedded grant directly on the private TLS edge inside the test project."""
import hashlib
import json
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, urlsplit

import urllib3
from eth_account.messages import encode_defunct

from acceptance import ORIGIN, PROFILES, b64, http, unb64

GRANT = "urn:axonlife:grant-type:wallet-signature"
CHALLENGE = "/oauth/wallet/challenge"


def private_post(path, form):
    origin = urlsplit(ORIGIN)
    with urllib3.HTTPSConnectionPool("axonvault-pilot-edge-1", port=8443, ca_certs="/ca.pem", cert_reqs="CERT_REQUIRED",
                                     server_hostname=origin.hostname, assert_hostname=origin.hostname) as edge:
        response = edge.urlopen("POST", path, headers={"Host": origin.netloc,
                                "Content-Type": "application/x-www-form-urlencoded"},
                                body=urlencode(form).encode(), retries=False, timeout=10)
        assert "no-store" in response.headers["Cache-Control"]
        return response.status, json.loads(response.data)


def params(wallet, platform, verifier):
    return dict(address=wallet.address.lower(), client_id=PROFILES[platform]["clientID"],
                resource=PROFILES[platform]["audience"], scope="axonlife:account",
                code_challenge_method="S256", code_challenge=b64(hashlib.sha256(verifier.encode()).digest()))


def signed(wallet, platform):
    verifier = secrets.token_urlsafe(48)
    p = params(wallet, platform, verifier)
    before = int(time.time())
    status, result = private_post(CHALLENGE, p)
    assert status == 200 and set(result) == {"nonce", "expires_at"}
    nonce, expires = result["nonce"], result["expires_at"]
    assert re.fullmatch("[0-9a-f]{64}", nonce)
    assert type(expires) is int and before < expires <= int(time.time()) + 180
    message = (f"AxonVault sign-in v1\nIssuer: {ORIGIN}\nWallet: {p['address']}\nClient: {p['client_id']}\n"
               f"Resource: {p['resource']}\nScope: axonlife:account\nNonce: {nonce}\nExpires: {expires}\n"
               f"S256: {p['code_challenge']}")
    signature = wallet.sign_message(encode_defunct(text=message)).signature
    form = {k: p[k] for k in ("address", "client_id", "resource", "scope")}
    form.update(grant_type=GRANT, nonce=nonce, signature="0x" + bytes(signature).hex(), code_verifier=verifier)
    return form, expires, message


def rejected(form):
    assert private_post("/oauth/token", form) == (400, {"error": "invalid_grant"})


def exercise(pilot, excluded, browser_access, device):
    meta = http("GET", "/.well-known/oauth-authorization-server").json()
    assert {"authorization_code", GRANT} <= set(meta["grant_types_supported"])
    assert meta["wallet_challenge_endpoint"] == ORIGIN + CHALLENGE
    verifier = secrets.token_urlsafe(48)
    request = params(pilot, "ios", verifier)
    for invalid in (dict(request, address="0x" + "AB" * 20), dict(request, code_challenge_method="plain"),
                    dict(request, resource="different"), [*request.items(), ("address", request["address"])]):
        assert private_post(CHALLENGE, invalid)[0] == 400
    for platform in PROFILES:
        unlisted, _, _ = signed(excluded, platform)
        rejected(unlisted)
    expired, expiry, _ = signed(pilot, "ios")
    old = json.loads(unb64(browser_access.split(".")[1]))
    for platform in PROFILES:
        form, _, message = signed(pilot, platform)
        rejected(dict(form, code_verifier=secrets.token_urlsafe(48)))
        other_client = PROFILES["android" if platform == "ios" else "ios"]["clientID"]
        rejected(dict(form, client_id=other_client))
        rejected(dict(form, address=excluded.address.lower()))
        rejected(dict(form, signature="0x" + "00" * 64 + "1b"))
        for signer, transcript in ((excluded, message), (pilot, message + "\n")):
            sig = signer.sign_message(encode_defunct(text=transcript)).signature
            rejected(dict(form, signature=bytes(sig).hex()))
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: private_post("/oauth/token", form), range(2)))
        assert sorted(status for status, _ in replies) == [200, 400]
        token = next(body for status, body in replies if status == 200)
        assert token["token_type"] == "Bearer" and token["scope"] == old["scope"]
        claims = json.loads(unb64(token["access_token"].split(".")[1]))
        assert all(claims[k] == old[k] for k in ("iss", "sub", "aud", "scope"))
        assert claims["client_id"] == form["client_id"]
        device.login(token["access_token"], device.account)
        rejected(form)
    pending, _, _ = signed(pilot, "ios")
    # Exercise challenge dispatch through the 6080 gate as well as the direct edge.
    http("POST", CHALLENGE, data=params(pilot, "android", verifier))
    assert private_post(CHALLENGE, params(pilot, "ios", verifier))[0] == 200
    assert private_post(CHALLENGE, params(pilot, "ios", verifier))[0] == 429
    print("PASS embedded private edge: both clients, browser subject, device sign-in, signer, S256, atomic replay and quota", flush=True)
    return pending, expired, expiry


def check_expiration(form, expires):
    # Keep the stored fields, signature, verifier and roster valid; only time advances.
    time.sleep(max(0, expires + 1 - time.time()))
    rejected(form)
    print("PASS expired signed challenge denied on the private edge", flush=True)
