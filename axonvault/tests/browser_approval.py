"""Run the wallet form and account approval in Chromium through WebDriver."""
import base64
import hashlib
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode

import requests
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from eth_account import Account
from eth_account.messages import encode_defunct

from acceptance import CALLBACK, ORIGIN, PROFILES, b64, http

DRIVER = "http://chromium:4444"
ELEMENT = "element-6066-11e4-a52e-4f735466cecf"


class Browser:
    def __init__(self):
        # Trust exactly this disposable ingress certificate in this browser session.
        pub = x509.load_pem_x509_certificate(Path("/edge.pem").read_bytes()).public_key()
        der = pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        pin = base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")
        caps = {"browserName": "chrome",
                "goog:chromeOptions": {"mobileEmulation": {"deviceMetrics": {"width": 320, "height": 568, "pixelRatio": 2}}, "args": ["--headless=new", "--ignore-certificate-errors-spki-list=" + pin]}}
        self.driver = requests.Session()
        self.driver.trust_env = False
        res = self.driver.post(DRIVER + "/session", json={"capabilities": {"alwaysMatch": caps}}, timeout=40)
        assert res.ok, f"Chromium session failed ({res.status_code})"
        self.url = DRIVER + "/session/" + res.json()["value"]["sessionId"]

    def post(self, path, data):
        res = self.driver.post(self.url + path, json=data, timeout=15)
        assert res.ok, f"WebDriver command {path.split('/')[1]} failed ({res.status_code})"
        return res.json()["value"]

    def close(self):
        self.driver.delete(self.url, timeout=10)
        self.driver.close()

    def wait(self, script):
        for _ in range(60):
            result = self.post("/execute/sync", {"script": "return " + script, "args": []})
            if result:
                return result
            time.sleep(0.15)
        raise AssertionError(f"Chromium did not reach the expected state for {script}")


    def element(self, selector):
        return self.post("/element", {"using": "css selector", "value": selector})[ELEMENT]

    def click(self, selector):
        self.post("/element/" + self.element(selector) + "/click", {})

    def type(self, selector, text):
        self.post("/element/" + self.element(selector) + "/value", {"text": text})


def main():
    wallet = Account.create()
    ui = Browser()
    try:
        for platform in ("android", "ios"):
            profile = PROFILES[platform]
            verifier = secrets.token_urlsafe(48)
            state = secrets.token_urlsafe(32)
            params = dict(client_id=profile["clientID"], redirect_uri=CALLBACK, response_type="code",
                          state=state, resource=profile["audience"], scope="axonlife:account",
                          code_challenge_method="S256", code_challenge=b64(hashlib.sha256(verifier.encode()).digest()))
            ui.post("/url", {"url": ORIGIN + "/oauth/authorize?" + urlencode(params)})
            if platform == "android":
                ui.click("summary")
                ui.type("#wallet", wallet.address)
                ui.click("#start button")
                message = ui.wait("document.querySelector('#message')?.textContent")
                assert wallet.address.lower() in message
                signed = wallet.sign_message(encode_defunct(text=message))
                ui.type("#signature", "0x" + bytes(signed.signature).hex())
                assert ui.wait("parseFloat(getComputedStyle(document.querySelector('#signature')).fontSize) >= 16 && document.documentElement.scrollWidth <= 320")
                ui.click("#finish button")
            assert ui.wait("document.querySelector('strong')?.textContent") == wallet.address.lower()
            assert ui.wait("""(() => { const box = document.querySelector('button[value=allow]').getBoundingClientRect();
                return document.documentElement.scrollWidth <= 320 && box.left >= 0 && box.right <= 320 && box.height >= 44; })()""")
            ui.click("button[value=allow]")
            # Chromium has no mobile OS handler. Exercise the same callback the
            # browser offers to the user for a native handoff.
            uri = ui.wait("document.querySelector('#return:not([hidden])')?.href")
            callback, query = uri.split("?", 1)
            assert callback == CALLBACK
            result = parse_qs(query)
            assert result["state"] == [state]
            response = http("POST", "/oauth/token", data=dict(grant_type="authorization_code",
                            code=result["code"][0], code_verifier=verifier, client_id=profile["clientID"],
                            redirect_uri=CALLBACK))
            assert response.json()["scope"] == "axonlife:account"
        print("PASS Chromium signed-out wallet form, returning wallet session, both native callbacks and S256 exchanges")
    finally:
        ui.close()


if __name__ == "__main__":
    main()
