"""Offline HTTPS browser fixture. All hostnames resolve inside the internal Compose network."""
import base64
import hashlib
import hmac
import json
import os
import socket
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from issuer import server as issuer
from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data
from eth_utils import keccak

sys.path.append('/axonos_gate')
import websockify_gate as gate
import privy_auth
import x402_verifier as x
import deposit_ledger as ledger

APP = "disposable-axon-check"
ORIGIN = "https://axon.invalid"
ASSETS = {
    '/app/styles/axonos-theme.css': 'text/css',
    '/axon-x.png': 'image/png',
    '/icon.png': 'image/png',
    **{'/' + path.as_posix(): 'font/woff2' for path in Path('app/fonts').glob('*.woff2')},
}
bundle = sys.stdin.buffer.read()
assert bundle and os.environ["AXGT_CHALLENGE_DB_URL"] == "postgresql://fixture@pg/fixture"
key = ec.generate_private_key(ec.SECP256R1())
public = key.public_key().public_bytes(ser.Encoding.DER, ser.PublicFormat.SubjectPublicKeyInfo)
os.environ.update(AXON_PRIVY_PUBLIC_KEY=base64.b64encode(public).decode(), AXON_PRIVY_ENABLED="true",
                  AXON_PRIVY_APP_ID=APP, AXGT_PUBLIC_BASE_URL=ORIGIN, AXON_PRIVY_ONRAMP="production")
assert x._get_usdc_rpc_url() == 'https://rpc.invalid'
assert gate.settle_x402_payment is x.settle_x402_payment
assert ledger.init_once()
assert gate._auth_pg_init_once()
signer = Account.create()
wallet = signer.address.lower()
linked = [{"type": "email", "address": "one@example.invalid"}]
tx = "0x" + "11"*32
sent = []
orders = []
oauth = {}
login_methods = dict(email_auth=True, google_oauth=True, apple_oauth=False)
confirmations = 1
contract = x._get_usdc_contract()
revenue = x._get_revenue_wallet()


def session():
    now = int(time.time())
    subject = "did:privy:disposable-" + linked[0]["type"]
    def token(**values):
        return jwt.encode(dict(sub=subject, iss="privy.io", aud=APP, iat=now, exp=now+600, **values),
                          key, algorithm='ES256')
    return dict(token=token(sid="disposable-session"), identity_token=token(linked_accounts=json.dumps(linked)),
                refresh_token=str(uuid.uuid4()), session_update_action='set',
                user=dict(id=subject, linked_accounts=linked))


def fixture_rpc(message):
    event, data = message['event'], message.get('data')
    result = {}
    if event == 'privy:wallet:create':
        assert len(linked) == 1
        linked.append(dict(type='wallet', address=signer.address, chain_type='ethereum',
                           connector_type='embedded', wallet_client_type='privy', wallet_index=0,
                           recovery_method='privy', imported=False))
        result = dict(address=signer.address)
    elif event.endswith(':connect'):
        result = dict(entropyId=signer.address)
    elif event.endswith(':rpc'):
        method, params = data['request']['method'], data['request']['params']
        if method == 'personal_sign':
            signable = encode_defunct(hexstr=params[0])
        else:
            assert method == 'eth_signTypedData_v4'
            signable = encode_typed_data(full_message=json.loads(params[1]))
        signature = '0x' + bytes(signer.sign_message(signable).signature).hex()
        result = dict(address=signer.address, chainType='ethereum', response=dict(method=method, data=signature))
    else:
        assert event == 'privy:iframe:ready'
    return dict(event=event, id=message['id'], data=result)


def broadcast(url, asset, auth, signature):
    assert asset == contract and auth["value"] == '20000000'
    assert not sent
    sent.append(auth["nonce"])
    return tx, None


def padded(address):
    return "0x" + address[2:].zfill(64)


def rpc(url, method, params):
    if method == "eth_chainId":
        return hex(8453)
    if method == "eth_blockNumber":
        return hex(99 + confirmations)
    if method == "eth_call":
        return hex(20000000 if params[0]['data'].startswith('0x70a08231') else 6)
    if method == "eth_getLogs":
        if not sent:
            return []
        assert params[0]["topics"] == ["0x" + keccak(text="AuthorizationUsed(address,bytes32)").hex(),
                                      padded(wallet), sent[0]]
        return [dict(transactionHash=tx)]
    if method == "eth_getTransactionByHash":
        return {"chainId": hex(8453), "from": "0x"+"99"*20, "to": contract}
    if method == "eth_getTransactionReceipt":
        assert params[0] == tx
        return {"status": "0x1", "blockNumber": "0x64", "logs": [{
            "address": contract, "topics": [x._dv.TRANSFER_TOPIC, padded(wallet), padded(revenue)],
            "data": "0x" + format(20000000,"064x")}]}
    raise AssertionError(method)


x._settlement_private_key = lambda: True
x._dv._rpc = rpc
x._dv._import_discount = lambda: None
x._submit_transfer_with_authorization = broadcast
x._wait_for_confirmations = lambda *args: False
x._warn_on_domain_mismatch = lambda *args: None


class Handler(BaseHTTPRequestHandler):
    _request_https = gate.AxonOSProxyRequestHandler._request_https
    _read_bounded_json_body = gate.AxonOSProxyRequestHandler._read_bounded_json_body
    _read_json_body = gate.AxonOSProxyRequestHandler._read_json_body
    _proxy_stripe_request = gate.AxonOSProxyRequestHandler._proxy_stripe_request
    _account_request = gate.AxonOSProxyRequestHandler._account_request

    def _send_json(self, code, data, **kwargs):
        if self.path == '/api/x402/settle':
            # Lose the HTTP response after broadcast, before the browser learns the hash.
            assert code == 200 and data.get('settlement_tx_hash') == tx
            self.close_connection = True
            return
        gate.AxonOSProxyRequestHandler._send_json(self, code, data, **kwargs)

    def log_message(self, *args):
        pass

    def _observe_request_gpc_early(self, *args):
        pass

    def reply(self, data, kind='application/json'):
        body = json.dumps(data).encode() if kind == 'application/json' else data
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", ORIGIN)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", self.headers.get("Access-Control-Request-Headers", "*"))
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.reply({})

    def dispatch(self):
        host, path = self.headers["Host"], urlsplit(self.path).path
        if host == 'axon.invalid':
            if not self.server.ssl_only or gate.vault_proxy.is_target(self.path):
                self.headers['X-Forwarded-Proto'] = 'https'
                self.headers['X-Forwarded-For'] = '192.0.2.1'
            if gate.vault_proxy.is_target(self.path):
                return gate.vault_proxy.forward(self, self.path, privy=gate._privy_issuer_enabled())
            if path in ASSETS:
                return self.reply(Path(path.lstrip('/')).read_bytes(), ASSETS[path])
            if path == '/account/account.js':
                return self.reply(bundle, "application/javascript")
            if path in ('/favicon.ico', '/vnc.html'):
                return self.reply(b"workspace", "text/html")
            if self.command == "POST":
                return gate.AxonOSProxyRequestHandler.do_POST(self)
            return gate.AxonOSProxyRequestHandler.do_GET(self)
        if host == 'checkout.stripe.com':
            return self.reply(b'<title>Simulated Checkout</title>', 'text/html')
        if host == "api.moonpay.com":
            assert path.endswith(orders[0])
            return self.reply([dict(status="completed", currency=dict(code="usdc_base"), quoteCurrencyAmount="20")])
        assert host == "auth.privy.io"
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if path.endswith('/embedded-wallets'):
            return self.reply(b"""<script>
              onmessage=async e=>{
                if(e.origin!=='https://axon.invalid') return;
                const res=await fetch('/mock-iframe',{method:'POST',body:e.data});
                e.source.postMessage(await res.json(),e.origin);
              };
            </script>""", "text/html")
        if path == '/mock-iframe':
            return self.reply(fixture_rpc(json.loads(body)))
        if path.startswith('/api/v1/apps/'):
            return self.reply(dict(id=APP, embedded_wallet_config=dict(mode='embedded-wallets-only'), **login_methods))
        if path.endswith('/oauth/init'):
            request = json.loads(body)
            assert login_methods.get(request['provider'] + '_oauth')
            assert request['redirect_to'] == ORIGIN + '/account/sign-in'
            oauth.update(request)
            return self.reply({'url': request['redirect_to']+'?privy_oauth_code=fixture&privy_oauth_state='+request['state_code']})
        if path.endswith('/oauth/authenticate'):
            request = json.loads(body)
            assert request['authorization_code'] == 'fixture' and request['state_code'] == oauth['state_code']
            challenge = hashlib.sha256(request['code_verifier'].encode()).digest()
            assert base64.urlsafe_b64encode(challenge).decode().rstrip('=') == oauth['code_challenge']
        if path.endswith(('/authenticate', '/sessions', '/me')):
            return self.reply(session())
        if 'moonpay' in path and 'sign' in path:
            request = json.loads(body)
            assert request['config']['currencyCode'] == 'USDC_BASE'
            assert request['address'].lower() == wallet and not request['useSandbox']
            assert not orders
            orders.append(str(uuid.uuid4()))
            return self.reply(dict(signedUrl='https://buy.moonpay.com/?fixture', externalTransactionId=orders[0]))
        self.reply(dict(success=True))

    do_GET = do_POST = dispatch


def serve_issuer(cert, tls):
    from werkzeug.serving import make_server
    import logging
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    proxy = gate.vault_proxy
    proxy.EDGE = '127.0.0.1'
    proxy.CA_FILE = Path('/tmp/ca.crt')
    proxy.CA_FILE.write_bytes(cert.public_bytes(ser.Encoding.PEM))
    proxy.PROXY_IP_FILE = Path('/tmp/peer')
    proxy.PROXY_IP_FILE.write_text(socket.gethostbyname('chromium'))
    conn = gate._auth_pg_get_connection()
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(Path('issuer/session.sql').read_text())
        cur.execute("CREATE ROLE vault_test LOGIN IN ROLE axonvault_lookup")
        cur.execute("SET ROLE vault_test")
        cur.execute("SELECT current_user, has_table_privilege(current_user,'axonvault_identity.privy_logins','SELECT')")
        assert cur.fetchone() == ('vault_test', False)
    conn.close()
    # Generate disposable materials in the fixture's tmpfs only.
    os.environ.update(AXON_VAULT_ORIGIN=ORIGIN, AXON_VAULT_CODES_DB='/tmp/grants.sqlite',
                      AXON_VAULT_SIGNING_KEY='/tmp/issuer.pem', AXON_VAULT_SUBJECT_KEY='/tmp/subject',
                      AXON_VAULT_LOOKUP_DSN='/tmp/dsn', AXON_PILOT_SUBJECTS='/tmp/pilots')
    Path('/tmp/dsn').write_text('postgresql://vault_test@pg/fixture')
    Path('/tmp/issuer.pem').write_bytes(issuer_key.private_bytes(
        ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
    Path('/tmp/subject').write_bytes(subject_key)
    listed = [] if os.environ.get('AXON_VAULT_ACCESS_MODE') == 'public' else [expected_sub, external_sub]
    Path('/tmp/pilots').write_text(json.dumps(listed))
    server = make_server('127.0.0.1', 8443, issuer.create_app(), ssl_context=tls)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def serve():
    now = datetime.now(timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'axon.invalid')])
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name).public_key(key.public_key())
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('axon.invalid')]), False)
            .serial_number(1).not_valid_before(now-timedelta(minutes=2)).not_valid_after(now+timedelta(hours=1))
            .sign(key, hashes.SHA256()))
    path = Path('/tmp/fixture.pem')
    path.write_bytes(cert.public_bytes(ser.Encoding.PEM) +
                     key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(path)
    path.unlink()
    serve_issuer(cert, tls)
    server = ThreadingHTTPServer(('0.0.0.0', 8444), Handler)
    server.ssl_only = True
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def chrome():
    driver = 'http://chromium:4444'
    host = socket.gethostbyname(socket.gethostname())
    hosts = ('axon.invalid', 'auth.privy.io', 'api.moonpay.com', 'checkout.stripe.com')
    rules = ','.join('MAP '+h+' '+host+':8444' for h in hosts)
    pin = base64.b64encode(hashlib.sha256(public).digest()).decode()
    caps = {'browserName': 'chrome', 'goog:chromeOptions': {'args': [
        '--headless=new', '--ignore-certificate-errors-spki-list='+pin, '--host-resolver-rules='+rules]}}
    for _ in range(60):
        try:
            if requests.get(driver+'/status', timeout=2).json()['value']['ready']:
                break
        except requests.RequestException:
            pass
        time.sleep(.5)
    result = requests.post(driver+'/session', json={'capabilities': {'alwaysMatch': caps}}, timeout=40)
    result.raise_for_status()
    return driver+'/session/'+result.json()['value']['sessionId']


def post(path, **payload):
    r = requests.post(browser+path, json=payload, timeout=20)
    r.raise_for_status()
    return r.json()['value']


def js(script):
    return post('/execute/sync', script='return '+script, args=[])


def wait(expression):
    for _ in range(85):
        if js(expression):
            return
        time.sleep(.15)
    print('status', js("document.querySelector('#status')?.textContent"))
    for log in post('/se/log', type='browser'):
        print(log['level'], log['source'])
    raise AssertionError(expression)


def click(element):
    wait("!document.getElementById('%s').disabled && document.getElementById('%s').offsetWidth>0" % (element,element))
    js("document.getElementById('%s').click()" % element)


def login(*, account_ui=True):
    wait("document.getElementById('email').offsetWidth>0")
    js("document.getElementById('email').value='one@example.invalid'")
    js("document.querySelector('#email-form button').click()")
    wait("document.getElementById('code').offsetWidth>0")
    js("document.getElementById('code').value='123456'")
    js("document.querySelector('#code-form button').click()")
    if account_ui:
        wait("document.getElementById('balance').textContent.includes('credits available')")
    else:
        wait("document.getElementById('approval')?.offsetWidth > 0")


def test_sign_in_only():
    post('/url', url=ORIGIN+'/vnc.html')
    config = "fetch('/api/config', {cache:'no-store'}).then(r=>r.json())"
    assert js(config)['account_sign_in'] is False
    for path in ('/account/sign-in', '/api/auth/account'):
        assert js(f"fetch('{path}').then(r=>r.status)") == 404
    assert js("fetch('/api/auth/account',{method:'POST'}).then(r=>r.status)") == 404
    def themed():
        wait("document.querySelector('.axonos-topbar__logo')?.naturalWidth>0")
        assert js("document.fonts.ready.then(fonts => [...fonts].some(f => f.family === 'Brutal' && f.status === 'loaded'))")
        assert js("document.documentElement.scrollWidth <= innerWidth")

    verifier = 'z'*64
    client = 'io.axondao.axonlife.ios'
    params = dict(client_id=client, redirect_uri=issuer.CALLBACK, response_type='code',
                  resource=issuer.AUDIENCE, scope=issuer.SCOPE, state=uuid.uuid4().hex,
                  code_challenge_method='S256', code_challenge=issuer.b64(issuer.digest(verifier)))
    def authorize(**changes):
        return '/oauth/authorize?' + urlencode({**params, **changes})

    post('/url', url=ORIGIN+authorize(client_id='io.axondao.axonlife.android'))
    themed()
    assert js("document.querySelector('#privy-login button').offsetHeight >= 44 && !document.querySelector('details.wallet').open")
    post('/window/rect', width=320, height=740)
    js("document.querySelector('summary').click()")
    assert js("document.querySelector('details.wallet').open && document.querySelector('#wallet').getBoundingClientRect().right <= innerWidth")
    themed()
    post('/window/rect', width=1366, height=768)
    js("localStorage.setItem('axonos_last_wallet', 'remembered')")
    external, _ = gate._issue_auth_token(external_wallet)
    post('/cookie', cookie=dict(name=gate._auth_cookie_name(), value=external, path='/', secure=True, httpOnly=True))
    def workspace_cookie():
        response = requests.get(browser+'/cookie/'+gate._auth_cookie_name(), timeout=10)
        response.raise_for_status()
        return response.json()['value']['value']

    assert js(f"fetch('{authorize(client_id='other')}').then(r=>r.status)") == 400
    assert js("fetch('/oauth/authorize?resume=privy').then(r=>r.status)") == 403
    with patch.dict(os.environ, AXON_PRIVY_UI_ENABLED='true', AXON_PRIVY_ENABLED='false'):
        assert not js(config).get('account_sign_in')
        assert js("fetch('/account/sign-in').then(r=>r.status)") == 404
        assert not js("fetch('" + authorize() + "',{headers:{'X-AxonOS-Privy':'1'}})"
                      ".then(r=>r.text()).then(t=>t.includes('privy-login'))")
    def start_login():
        post('/url', url=ORIGIN+authorize())
        wait("document.querySelector('#privy-login button')?.offsetWidth>0")
        js("document.querySelector('#privy-login button').click()")
        wait("document.querySelector('#email')?.offsetWidth>0")

    start_login()
    with patch.dict(os.environ, X_CAPI_TRUSTED_PROXY_CIDRS='192.0.2.1/32'):
        assert js("fetch('/api/auth/account').then(r=>r.status)") == 403
    assert js("fetch('" + authorize() + "',{headers:{'X-Forwarded-Proto':'https'}}).then(r=>r.status)") == 403
    assert js("fetch('/api/auth/account').then(r=>r.status)") == 200
    print('PASS untrusted login proxy and duplicate OAuth scheme rejected')
    assert js("""fetch('/api/auth/account',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({action:'logout'})}).then(r=>r.status)""") == 403
    conn = gate._auth_pg_get_connection()
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE axonvault_identity.privy_logins SET expires=now()-interval '1 second'")
    conn.close()
    assert js("fetch('/account/sign-in').then(r=>r.status)") == 404
    start_login()
    assert js("document.getElementById('back').offsetWidth === 0")
    login(account_ui=False)
    themed()
    assert js("document.querySelector('#approval [name=privy]').value") == '1'
    assert js("fetch('/oauth/authorize?resume=privy').then(r=>r.status)") == 403
    assert js("fetch('/account/sign-in').then(r=>r.status)") == 404
    assert js("localStorage.getItem('axonos_last_wallet')") == 'remembered'
    assert workspace_cookie() == external
    assert gate._current_wallet_token_and_remaining(wallet, account=True)[0] is None
    js("document.querySelector('#approval [value=allow]').click()")
    wait("document.querySelector('#return')?.href")
    themed()
    result = parse_qs(urlsplit(js("document.querySelector('#return').href")).query)
    assert result['state'] == [params['state']]
    def redeem(value):
        body = urlencode(dict(code_verifier=value,code=result['code'][0],client_id=client,
                              grant_type='authorization_code', redirect_uri=issuer.CALLBACK))
        return js("fetch('/oauth/token',{method:'POST',body:new URLSearchParams('"+body+"')}).then(r=>r.json())")
    assert redeem('x'*64)['error'] == 'invalid_grant'
    with patch.dict(os.environ, AXON_PRIVY_ENABLED='false'):
        assert redeem(verifier)['error'] == 'invalid_grant'
    token = redeem(verifier)['access_token']
    claims = jwt.decode(token, issuer_key.public_key(), algorithms=['RS256'], audience=issuer.AUDIENCE, issuer=ORIGIN)
    assert claims['sub'] == expected_sub and claims['scope'] == issuer.SCOPE and claims['client_id'] == client
    assert redeem(verifier)['error'] == 'invalid_grant'
    assert workspace_cookie() == external
    print('PASS restricted login, independent wallet cookie, AxonLife consent, PKCE, rollback and replay')
    os.environ['AXON_PRIVY_UI_ENABLED'] = 'true'
    assert js(config)['account_sign_in'] is True
    client = 'io.axondao.axonlife.android'
    params.update(client_id=client, state=uuid.uuid4().hex)
    pilot = os.environ.get('AXON_VAULT_ACCESS_MODE') != 'public'
    def check_denial():
        wait("document.querySelector('#cancel')?.textContent === 'Return to AxonLife'")
        callback, query = js("document.querySelector('#cancel').href").split('?', 1)
        assert callback == issuer.CALLBACK and parse_qs(query) == {'state': [params['state']], 'error': ['access_denied']}
        assert js("!document.querySelector('#approval') && !document.querySelector('[name=ticket]')")
        assert dict(js("Array.from(new FormData(document.querySelector('#privy-login')))")) == params
        assert workspace_cookie() == external
    if pilot:
        Path('/tmp/pilots').write_text('[]')
        post('/url', url=ORIGIN+authorize())
        check_denial()
    start_login()
    js("document.querySelector('[data-provider=google]').click()")
    if pilot:
        check_denial()
        Path('/tmp/pilots').write_text(json.dumps([expected_sub]))
        js("document.querySelector('#privy-login button').click()")
        wait("document.querySelector('#email')?.offsetWidth>0")
        js("document.querySelector('[data-provider=google]').click()")
    wait("document.querySelector('#approval [name=privy]')?.value === '1'")
    assert workspace_cookie() == external
    if os.environ.get('AXON_VAULT_ACCESS_MODE') == 'public':
        assert json.loads(Path('/tmp/pilots').read_text()) == []
        print('PASS unlisted Privy user reaches consent in public mode')
    else:
        Path('/tmp/pilots').write_text(json.dumps([external_sub]))
        ticket = js("document.querySelector('[name=ticket]').value")
        js("document.querySelector('#approval [value=allow]').click()")
        check_denial()
        Path('/tmp/pilots').write_text(json.dumps([expected_sub, external_sub]))
        assert js("fetch('/oauth/authorize',{method:'POST',body:new URLSearchParams({ticket:'"
                  + ticket + "',privy:'1',decision:'allow'})}).then(r=>r.status)") == 400
        js("document.querySelector('#privy-login button').click()")
        wait("document.querySelector('#email')?.offsetWidth>0")
        js("document.querySelector('[data-provider=google]').click()")
        wait("document.querySelector('#approval [name=privy]')?.value === '1'")
        print('PASS state-bound pilot denial, alternative sign-in and consumed approval ticket')
    js("document.querySelector('#approval [value=allow]').click()")
    wait("document.querySelector('#return')?.href")
    result = parse_qs(urlsplit(js("document.querySelector('#return').href")).query)
    assert result['state'] == [params['state']]
    claims = jwt.decode(redeem(verifier)['access_token'], issuer_key.public_key(),
                        algorithms=['RS256'], audience=issuer.AUDIENCE, issuer=ORIGIN)
    assert claims['sub'] == expected_sub and claims['client_id'] == client
    params['state'] = uuid.uuid4().hex
    start_login()
    login(account_ui=False)
    js("document.querySelector('#approval [value=deny]').click()")
    wait("document.querySelector('#return')?.href")
    result = parse_qs(urlsplit(js("document.querySelector('#return').href")).query)
    assert result == {'state': [params['state']], 'error': ['access_denied']}
    assert workspace_cookie() == external
    # The original Web3 cookie can still authorize independently.
    post('/url', url=ORIGIN+authorize(state=uuid.uuid4().hex))
    assert js("document.querySelector('strong').textContent") == external_wallet
    js("document.querySelector('#approval [value=allow]').click()")
    wait("document.querySelector('#return')?.href")
    result = parse_qs(urlsplit(js("document.querySelector('#return').href")).query)
    claims = jwt.decode(redeem(verifier)['access_token'], issuer_key.public_key(),
                        algorithms=['RS256'], audience=issuer.AUDIENCE, issuer=ORIGIN)
    assert claims['sub'] == external_sub and claims['sub'] != expected_sub
    print('PASS expiry, Android Google return, cancellation and separate Web3 OAuth identity')


def test_session():
    import gate_server as flask_gate
    token, ttl = gate._current_wallet_token_and_remaining(wallet, account=True)
    assert token.startswith("p.") and ttl > 0
    assert gate._is_auth_token_valid(token, wallet)
    assert not gate._is_auth_token_valid(token, "0x"+"21"*20)
    assert flask_gate._is_gate_auth_token_valid(token, wallet)
    with flask_gate.app.test_request_context(headers={'X-AXGT-Auth-Token':token}):
        assert flask_gate._authenticated_wallet_for_token(token,'denied') == (wallet, None)
        assert flask_gate._require_auth_token(wallet) is None
        assert flask_gate._gate_current_wallet_token_and_remaining(wallet)[0] == token
    external, _ = gate._issue_auth_token(wallet)
    assert gate._current_wallet_token_and_remaining(wallet)[0] == external
    rotated, _ = gate._rotate_auth_token(token, wallet)
    assert rotated.startswith('p.') and rotated != token
    assert gate._current_wallet_token_and_remaining(wallet)[0] == external
    assert gate._is_auth_token_valid(token, wallet)
    os.environ["AXON_PRIVY_ENABLED"] = 'false'
    assert not gate._is_auth_token_valid(rotated, wallet)
    assert not flask_gate._is_gate_auth_token_valid(rotated, wallet)
    assert gate._is_auth_token_valid(external, wallet)
    os.environ["AXON_PRIVY_ENABLED"] = 'true'
    conn = gate._auth_pg_get_connection()
    with conn, conn.cursor() as cur:
        subject, _, _ = privy_auth.verify(dict(access_token=session()['token'],
                                              identity_token=session()['identity_token']),APP)
        assert not privy_auth.bind(cur, subject, '0x'+'12'*20)
        assert not privy_auth.bind(cur, 'alternate', wallet)
        fixture = {'mode':'sandbox','minimum':1000000}
        start = {'action':'start','order':'sandbox','units':20000000}
        pending = privy_auth.purchase(cur,wallet,None,fixture,start)
        for action in ['start','prepare','finish']:
            try:
                privy_auth.purchase(cur,wallet,pending,fixture,dict(start, action=action))
            except ValueError:
                continue
            raise AssertionError(action)
        privy_auth.purchase(cur,wallet,pending,fixture,dict(start,action='cancel'))
    conn.close()
    print('PASS token rotation, Stripe principal, independent Web3 status, immutable binding, feature rollback and sandbox guard')


def test_card():
    """Use the account page, both gate listeners and the real fixture ledger."""
    from werkzeug.serving import make_server
    from axonos_gate.tests.test_stripe_payments import ENV, checkout, signed_event
    import gate_server as backend

    assert gate.stripe_payments is backend.stripe_payments
    with patch.dict(os.environ, {'AXON_PRIVY_ONRAMP': ''}):
        post('/refresh')
        wait("document.getElementById('balance').textContent.includes('credits available')")
        assert js("document.getElementById('card-form').hidden && document.getElementById('funding').hidden")
        assert js("document.querySelector('#workspace a').offsetWidth > 0")
    before = len(sent), len(orders)
    provider = MagicMock()
    sessions = provider.v1.checkout.sessions

    def create(params, options):
        price = params['line_items'][0]['price_data']
        assert price['currency'] == 'usd' and price['unit_amount'] == 5000
        reference = params['client_reference_id']
        assert options['idempotency_key'] == 'axonos-card-' + reference
        return dict(checkout(), client_reference_id=reference, metadata=params['metadata'])

    sessions.create.side_effect = create
    with make_server('127.0.0.1', 0, backend.app) as server, patch.dict(os.environ, {
            **ENV, 'AXGT_CHALLENGE_DB_URL': 'postgresql://fixture@pg/fixture', 'AXGT_PUBLIC_BASE_URL': ORIGIN,
            'AXON_PRIVY_ONRAMP': '', 'GATE_PORT': str(server.server_port),
    }), patch.object(backend.stripe_payments, '_client', return_value=provider):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with patch.dict(os.environ, AXON_PRIVY_UI_ENABLED='false'):
            post('/refresh')
            assert js("fetch('/account/sign-in').then(r=>r.status)") == 404
            config = js("fetch('/api/config', {cache:'no-store'}).then(r=>r.json())")
            assert config['card_payments_enabled'] and not config['account_sign_in']
            assert js("!document.getElementById('card-form')")
            assert not sessions.create.called
            print('PASS enabling Stripe does not expose the account UI or start Checkout')
        post('/refresh')
        wait("document.getElementById('card-amount')?.offsetWidth > 0")
        assert js("document.getElementById('funding').hidden && document.getElementById('reauth').hidden")
        assert js("document.querySelector('#card-form button').getBoundingClientRect().bottom <= innerHeight")
        for value in ('0.99', '50.001', '1e2', '1001', '50.00'):
            js(f"document.getElementById('card-amount').value='{value}'")
            js("document.getElementById('card-amount').dispatchEvent(new Event('input'))")
            assert js("document.getElementById('card-amount').checkValidity()") == (value == '50.00')
        assert '3,000' in js("document.getElementById('card-estimate').textContent")
        js("Array.from({length:2}, () => document.querySelector('#card-form button').click())")
        wait("document.title === 'Simulated Checkout'")
        assert sessions.create.call_count == 1
        params = sessions.create.call_args.args[0]
        reference = params['client_reference_id']
        assert ledger.get_remaining_minutes(wallet) == 0
        post('/url', url=ORIGIN+'/account/sign-in')
        wait("document.getElementById('card-status')?.offsetWidth > 0")
        assert reference in js("document.getElementById('card-status').href")
        assert ledger.get_remaining_minutes(wallet) == 0

        paid = dict(checkout(True), client_reference_id=reference, metadata=params['metadata'])
        sessions.retrieve.return_value = paid
        body, signature = signed_event(obj=paid)
        client = backend.app.test_client()
        webhook = '/api/payments/stripe/webhook'
        headers = {'Stripe-Signature': signature, 'Content-Type': 'application/json'}
        assert client.post(webhook, data=body+b' ', headers=headers).status_code == 400
        assert ledger.get_remaining_minutes(wallet) == 0
        for _ in range(2):
            assert client.post(webhook, data=body, headers=headers).status_code == 200
        assert ledger.get_remaining_minutes(wallet) == 3000
        post('/refresh')
        wait("document.getElementById('balance').textContent === '3000.00 credits available'")

        # Signing out in a different tab must invalidate the open form.
        assert js("""fetch('/api/auth/account', {method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({action:'logout',wallet:localStorage.getItem('axonos_last_wallet')})})
            .then(r=>r.ok)""")
        js("document.querySelector('#card-form button').click()")
        wait("document.getElementById('status').textContent.includes('Request interrupted')")
        assert sessions.create.call_count == 1
        assert (len(sent), len(orders)) == before
        server.shutdown()
    print("PASS account USD Checkout, double click, payment status, signed webhook replay and stale sign-out")


def test_denials():
    tokens = session()
    access = tokens['token']
    identity = jwt.decode(tokens['identity_token'], key.public_key(), algorithms=['ES256'], audience=APP)
    for change in [
        {'aud': 'other'}, {'exp': 10}, {'sub': 'did:privy:someone-else'}, {'iss': 'wrong'},
        {'linked_accounts': json.dumps(linked[:1])},
        {'linked_accounts': json.dumps(linked + [linked[1]])},
        *[{'linked_accounts': json.dumps([linked[0], dict(linked[1], **patch)])}
          for patch in ({'wallet_client_type': 'external'}, {'wallet_index': 1}, {'imported': True})],
    ]:
        token = jwt.encode(dict(identity, **change), key, algorithm='ES256')
        try:
            privy_auth.verify(dict(access_token=access, identity_token=token), APP)
        except (jwt.PyJWTError, ValueError):
            continue
        raise AssertionError('Accepted invalid identity')
    challenge = gate.get_challenge_message(wallet)
    proof = '0x' + bytes(signer.sign_message(encode_defunct(text=challenge)).signature).hex()
    assert gate.verify_signed_challenge(wallet, challenge, proof)
    assert not gate.verify_signed_challenge(wallet, challenge, proof)
    print('PASS rejected invalid token claims, ambiguous wallets, imports and replayed proof')


issuer_key = rsa.generate_private_key(65537, 2048)
subject_key = os.urandom(32)
expected_sub = issuer.b64(hmac.digest(subject_key, (ORIGIN + chr(0) + wallet).encode(), 'sha256'))
external_wallet = Account.create().address.lower()
external_sub = issuer.b64(hmac.digest(subject_key, (ORIGIN + chr(0) + external_wallet).encode(), 'sha256'))
server = serve()
browser = chrome()
try:
    post('/window/rect', width=1366, height=768)
    # Emulate TLS termination at the one trusted reverse proxy.
    server.ssl_only = False
    os.environ.update(X_CAPI_TRUSTED_PROXY_HOPS='1',
                      X_CAPI_TRUSTED_PROXY_CIDRS=socket.gethostbyname('chromium')+'/32')
    test_sign_in_only()
    server.ssl_only = True
    post('/url', url=ORIGIN+'/account/sign-in')
    wait("document.querySelector('#email').offsetWidth > 0")
    wait("document.querySelector('.axonos-topbar__logo').naturalWidth > 0")
    assert js("document.fonts.ready.then(fonts => [...fonts].some(f => f.family === 'Brutal' && f.status === 'loaded'))")
    assert js("document.querySelector('#email-form button').getBoundingClientRect().bottom <= innerHeight")
    assert js("document.querySelector('[data-provider=google]').offsetWidth > 0")
    assert js("document.querySelector('[data-provider=apple]').offsetWidth === 0")
    assert js("document.querySelector('[data-provider=apple]').onclick === null")
    print("PASS email and Google visible, disabled Apple hidden and inactive")
    login()
    assert js("document.getElementById('card-form').hidden")
    assert js("localStorage.getItem('axonos_last_wallet')") == wallet
    print("PASS browser sign-in and proof")
    test_denials()
    test_session()
    js("document.querySelector('#purchase button').click()")
    wait("document.getElementById('checkout').offsetWidth>0")
    post('/refresh')
    click('check')
    click('reauth')
    login()
    click('check')
    click('confirm')
    wait("document.getElementById('status').textContent.includes('Request interrupted')")
    assert len(sent) == 1 and ledger.get_deposit_status(wallet)['remaining_minutes'] == 0
    print("PASS signed x402 and lost HTTP response")
    post('/refresh')
    click('check')
    wait("document.getElementById('status').textContent.includes('Waiting for confirmation')")
    confirmations = 6
    post('/refresh')
    click('check')
    wait("document.getElementById('status').textContent.includes('Credits added')")
    assert ledger.get_deposit_status(wallet)['remaining_minutes'] == 1200
    assert len(orders) == len(sent) == 1
    assert not x.verify_usdc_deposit(wallet, tx)['verified']
    assert ledger.get_deposit_status(wallet)['remaining_minutes'] == 1200
    print("PASS one order, one authorization and one deposit after three reloads")
    click('logout')
    wait("location.pathname==='/vnc.html'")
    post('/url', url=ORIGIN+'/account/sign-in')
    login()
    assert len(linked) == 2 and js("localStorage.getItem('axonos_last_wallet')") == wallet
    print("PASS returning identity after logout")
    original = wallet
    for method in ("google","apple"):
        click('logout')
        wait("location.pathname==='/vnc.html'")
        signer = Account.create()
        wallet = signer.address.lower()
        linked = [{"type": method+"_oauth", "email": "one@example.invalid"}]
        if method == 'apple':
            login_methods['apple_oauth'] = True
        post('/url', url=ORIGIN+'/account/sign-in')
        wait("document.getElementById('email').offsetWidth>0")
        assert js(f"document.querySelector('[data-provider={method}]').offsetWidth > 0")
        js(f"document.querySelector('[data-provider={method}]').click()")
        wait("document.getElementById('balance')?.textContent.includes('credits available')")
        assert oauth['provider'] == method
        assert js("localStorage.getItem('axonos_last_wallet')") == wallet
        assert ledger.get_deposit_status(wallet)['remaining_minutes'] == 0
        assert ledger.get_deposit_status(original)['remaining_minutes'] == 1200
        print("PASS", method, "PKCE callback and same-email identity isolation")
    test_card()
    assert ledger.get_deposit_status(original)['remaining_minutes'] == 1200
finally:
    requests.delete(browser,timeout=10)
