"""Public enrollment followed by pilot rollback in the same disposable realm."""
import json
import sys
from pathlib import Path

from acceptance import Account, Device, api, browser, grant, http, sign_in, unb64
from embedded_wallet import rejected, signed


def main(phase):
    # Only synthetic short-lived credentials, in the fixture's private directory.
    pending = Path("/client/public-session.json")
    if phase == "rollback":
        tokens = json.loads(pending.read_text())
        pending.unlink()
        rejected(tokens["pending_grant"])
        api("POST", "account/challenge", tokens["jwt"], {"publicKey": Device().key}, expected=403)
        api("GET", "health/epoch", tokens["device"], expected=403)
        print("PASS pilot rollback denies an outstanding wallet grant, issued token and active device session")
        return
    assert phase == "public"
    wallet, web, device = Account.create(), browser(), Device()
    sign_in(web, wallet)
    access = grant(web, "android", wallet)
    device.login(access)
    form, _, _ = signed(wallet, "ios")
    native = http("POST", "/oauth/token", data=form).json()["access_token"]
    assert json.loads(unb64(access.split(".")[1]))["sub"] == json.loads(unb64(native.split(".")[1]))["sub"]
    account = device.account
    device.login(native, account)
    assert device.account == account
    rejected(form)
    device.call("GET", "health/epochs/0/sync/activity", expected=403)
    outstanding, _, _ = signed(wallet, "android")
    pending.write_text(json.dumps(dict(pending_grant=outstanding, jwt=access, device=device.token)))
    print("PASS unlisted wallet, browser and native grants, one account, signed device and category consent")


if __name__ == "__main__":
    main(sys.argv[1])
