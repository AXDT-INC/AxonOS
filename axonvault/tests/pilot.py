"""Exercise roster changes at each boundary in a disposable Compose realm."""
import hashlib
import html
import os
import re
import secrets
import subprocess
from urllib.parse import parse_qs, urlsplit

from acceptance import Account, CALLBACK, Device, ORIGIN, PROFILES, api, b64, browser, grant, http, sign_in
from embedded_wallet import check_expiration, exercise, rejected, signed


def sync_wallets(raw, other_wallet, *, valid=True):
    env = os.environ.copy()
    env["AXONOS_TEST_CREDIT_WALLETS"] = other_wallet
    env["AXONOS_INTELLIGENCE_PUBLIC_ACCESS"] = "true"
    if raw is None:
        env.pop("AXONOS_WHITELISTED_WALLETS", None)
    else:
        env["AXONOS_WHITELISTED_WALLETS"] = raw
    result = subprocess.run(["/usr/bin/python3", "/fixture/pilot_roster.py", "--subject-key", "/fixture/subject.key",
                             "--origin", ORIGIN, "--output", "/roster/subjects.json", "--from-env"], env=env)
    assert (result.returncode == 0) == valid


def approval(web, expected=200, platform="android"):
    client = PROFILES[platform]["clientID"]
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    params = dict(response_type="code", client_id=client, redirect_uri=CALLBACK, scope="axonlife:account",
                  resource=PROFILES["android"]["audience"], code_challenge_method="S256", state=state,
                  code_challenge=b64(hashlib.sha256(verifier.encode()).digest()))
    response = http("GET", "/oauth/authorize", expected, session=web, params=params)
    if expected == 403:
        assert 'name="ticket"' not in response.text and 'no-store' in response.headers['Cache-Control']
        href = html.unescape(re.search(r'id="cancel" href="([^"]+)"', response.text)[1])
        callback, query = href.split("?", 1)
        assert callback == CALLBACK and parse_qs(query) == {"error": ["access_denied"], "state": [state]}
        retry = urlsplit(html.unescape(re.search(r'id="reload" href="([^"]+)"', response.text)[1]))
        assert retry.path == "/oauth/authorize" and parse_qs(retry.query) == {k: [v] for k, v in params.items()}
        return
    ticket = re.search(r'name="ticket" value="([\w-]+)"', response.text)[1]
    return dict(ticket=ticket, decision="allow"), verifier, state


def main():
    pilot, excluded = Account.create(), Account.create()
    web, other = browser(), browser()
    sign_in(web, pilot)
    sign_in(other, excluded)
    raw = f" {pilot.address}, ,{pilot.address.lower()} "
    sync_wallets(raw, excluded.address)
    sync_wallets(raw + ",*", excluded.address, valid=False)
    approval(web, 403)
    sync_wallets(raw, excluded.address)
    for platform in ("android", "ios"):
        approval(other, 403, platform)
    body = {"publicKey": Device().key}
    http("POST", "/vault/v1/account/challenge", 403, session=other, json=body)
    api("POST", "account/challenge", other.cookies["axgt_auth_token"], body, expected=401)
    device = Device()
    access = grant(web, "ios", pilot)
    device.login(access)
    signed_ticket, expiry_ticket, expires = exercise(pilot, excluded, access, device)
    android = grant(web, "android", pilot)
    pending_login = api("POST", "account/challenge", android, {"publicKey": device.key})
    device.call("GET", "health/epochs/0/sync/activity", expected=403)
    api("GET", "health/epochs/0/sync/activity", expected=401)
    pending_ticket, _, _ = approval(web)
    approve, verifier, state = approval(web)
    response = http("POST", "/oauth/authorize", 303, session=web, headers={"Origin": ORIGIN}, data=approve)
    result = parse_qs(urlsplit(response.headers["Location"]).query)
    assert result["state"] == [state]
    sync_wallets(None, excluded.address)
    rejected(signed_ticket)
    http("POST", "/oauth/authorize", 403, session=web, headers={"Origin": ORIGIN}, data=pending_ticket)
    form = dict(code=result["code"][0], grant_type="authorization_code", client_id=PROFILES["android"]["clientID"],
                redirect_uri=CALLBACK, code_verifier=verifier)
    assert http("POST", "/oauth/token", 400, data=form).json() == {"error": "invalid_grant"}
    api("POST", "account/challenge", access, {"publicKey": device.key}, expected=403)
    api("POST", "account/verify", body=device.proof(pending_login), expected=403)
    device.call("GET", "health/epoch", expected=403)
    device.call("POST", "devices/challenge", {"publicKey": Device().key, "action": "enroll"}, expected=403)
    print("PASS 6080: allowlisted Android and iOS S256, signed enrollment and consent")
    print("PASS 6080: second signed wallet denied authorization for both clients and denied enrollment")
    print("PASS removal blocked approval, code exchange, issued JWT, pending enrollment and active device session")
    before_listing, _, _ = signed(excluded, "ios")
    sync_wallets(excluded.address, pilot.address)
    rejected(before_listing)
    sync_wallets(raw, excluded.address)
    check_expiration(expiry_ticket, expires)


if __name__ == "__main__":
    main()
