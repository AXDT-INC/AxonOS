# AxonVault on AxonOS

This opt-in Compose project serves private sync for the existing AxonOS wallet account. The production AxonOS Compose file does not load it. The production-shaped public profiles in this directory are release candidates.

## Identity and transport

The public AxonOS web application signs an EVM challenge with `personal_sign`. Its gate at port 6080 implements `GET /api/auth/challenge` and `POST /api/auth/verify-wallet`. Successful ownership verification sets an HttpOnly wallet session cookie, including for a wallet with zero prepaid minutes. The existing `/openapi.json` describes the x402 compute API.

The authorization page reuses this cookie. A signed-out user can use the existing AxonOS page, connect an injected wallet, or sign the gate's one-time message in a separate wallet. The issuer resolves the cookie through a restricted PostgreSQL function that checks the gate's current and grace expiry rules. It excludes the reserved guest namespace. A keyed digest of the issuer origin and normalized wallet gives both mobile clients the same opaque subject. The subject key is independent of the RSA signing key.

The user approves the named client and wallet. The approval ticket is bound to the browser session. An authorization code expires after 60 seconds and can be redeemed once for its registered client, callback and S256 challenge. The browser offers the exact registered callback for a user-activated return to the app. The issuer signs a five-minute RS256 access token with the dedicated audience and scope. The vault validates the pinned public key and then requires an Ed25519 device signature. The web cookie, mobile access token and device session have distinct uses. GPU billing and attribution receive no health data.

The ingress sends `/vault/v1/account/challenge` to `/v1/account/challenge` and preserves the HTTP method, body, bearer and service status. The secure vault listener and issuer use verified TLS 1.3 from ingress. Private sync exposes account, device, recovery, health and logout operations. The prototype's synthetic proof and demo sync endpoints are outside the public route.

## Mobile release inputs

Package the platform's file using `AXON_HEALTH_PROFILE_FILE`, in the Gradle environment for Android or as an Xcode build setting for iOS. Both files contain only public values.

| Setting | Candidate value |
|---|---|
| Service URL | `https://app.axonos.io/vault/v1` |
| Issuer | `https://app.axonos.io` |
| Authorization endpoint | `https://app.axonos.io/oauth/authorize` |
| Token endpoint | `https://app.axonos.io/oauth/token` |
| Android client ID | `io.axondao.axonlife.android` |
| iOS client ID | `io.axondao.axonlife.ios` |
| Audience and authorization request `resource` | `urn:axonlife:private-sync` |
| Domain | `app.axonos.io` |
| Consent recipient | `axonlife-private-sync` |
| Scope | `axonlife:account` |
| Exact redirect URI for both registrations | `io.axondao.axonlife.oauth:/callback` |

Use the system browser, `response_type=code`, `grant_type=authorization_code`, `code_challenge_method=S256`, a fresh verifier and state, and token endpoint authentication method `none`. Each app must verify its returned state. The discovery and public verification endpoints are `/.well-known/oauth-authorization-server` and `/oauth/jwks`. The generic wallet sign-in is implemented. The Google and Apple choices described in the supplied mobile READMEs require broker integration and verified account linking before release.

[Android profile](profiles/android/axon-health-service.json) · [iOS profile](profiles/ios/axon-health-service.json)

## Embedded wallet sign-in

The two registered clients can also use an embedded EVM wallet. Read `wallet_challenge_endpoint` and `token_endpoint` from discovery on the configured HTTPS issuer. Select this flow when `grant_types_supported` includes `urn:axonlife:grant-type:wallet-signature`. Use form-encoded POST bodies for both steps.

1. Generate a fresh PKCE verifier (43–128 unreserved ASCII characters). Its S256 challenge is the unpadded base64url SHA-256 of the ASCII verifier. POST `address`, `client_id`, `resource`, `scope`, `code_challenge_method=S256` and `code_challenge` to `/oauth/wallet/challenge`. Use a lowercase `0x` address, the registered client ID, resource `urn:axonlife:private-sync` and scope `axonlife:account`. The JSON response contains `nonce` (64 lowercase hex digits) and `expires_at` (integer Unix seconds).
2. Substitute the literal request and response values below. Use the exact configured issuer, decimal expiry and UTF-8 bytes joined by single LF characters, with no trailing LF. Have the wallet approve an EIP-191 personal signature of these bytes.

```text
AxonVault sign-in v1
Issuer: {issuer}
Wallet: {address}
Client: {client_id}
Resource: {resource}
Scope: axonlife:account
Nonce: {nonce}
Expires: {expires_at}
S256: {code_challenge}
```

3. POST `grant_type=urn:axonlife:grant-type:wallet-signature`, the same `address`, `client_id`, `resource` and `scope`, plus `nonce`, `signature` and `code_verifier` to `/oauth/token`. Send the 65-byte personal signature as hex (`r || s || v`). A successful exchange returns the same five-minute bearer token format and wallet subject as browser sign-in. Continue with signed device authentication and the existing category consent flow.

A nonce lasts 180 seconds and supports one successful redemption. The issuer limits challenges to six per address during their lifetime and 120 valid challenge requests per fixed minute across all addresses. A rate-limited request returns 429 and `Retry-After`. The unsigned challenge response keeps roster membership private. A wallet must qualify when requesting the nonce and when receiving a token. An expired, already used, ineligible or incorrectly signed grant, or a mismatched verifier, returns `invalid_grant`. The vault independently checks current eligibility at enrollment and on device sessions.

The issuer keeps the challenge address, signed fields, eligibility at request time and redemption status in its grants database. Expired rows are purged on issuer startup and on subsequent challenge requests. Signatures and PKCE verifiers are used only for verification.

## Isolated verification

From the AxonOS repository root, run the following with Docker Compose, Python 3 with `cryptography`, OpenSSL, and the local AxonOS gate image. Set `AXON_TEST_GATE_IMAGE` to the local gate image tag when it differs from `axonos:latest`.

```sh
./axonvault/tests/run.sh
./axonvault/tests/run.sh pilot
./axonvault/tests/run.sh public
```

The runner creates a unique project, a fresh PostgreSQL gate database, independent SQLite volumes, disposable EVM wallets, and a one-day CA. It uses internal Docker networks and publishes zero host ports. The acceptance clients contact `app.axonos.test`. The project removes its containers, test volumes and temporary keys on exit.

The public suite sets `AXON_VAULT_ACCESS_MODE=public` with an empty roster, enrolls accounts, exercises device pairing and checks category-specific consent. It returns the same database to pilot mode and verifies that previously issued credentials for an unlisted identity lose access. See [enrollment modes and capacity](DEPLOYMENT.md) for deployment details.

The pilot suite exercises an allowed wallet and an excluded wallet on both mobile registrations. It also removes a member with an outstanding grant and an enrolled device. The issuer and vault each read the same roster. For the production issuer, mount its directory read-only in both services, set `AXON_PILOT_SUBJECTS` to the mounted JSON file, and use `issuer/pilot_roster.py --from-gate` with the running gate container, issuer origin, subject key and output path. Refresh the roster when `AXONOS_WHITELISTED_WALLETS` changes or the gate is replaced. Wallet addresses and derived subjects belong outside the repository.

| Check | Observed in the isolated integration |
|---|---|
| Web identity | A zero-credit disposable wallet signed the real 6080 challenge. Both public registrations received the same subject. A second wallet received a different subject. |
| Session lookup | The dedicated issuer login could resolve valid current and grace cookies. Expired, unknown and guest cookies returned no identity. The login had no direct read privilege on the wallet session table. |
| Browser handoff | Chromium signed a new wallet in through the real gate form and reused the browser session on the second registration. Both approval pages produced the exact callback with the original state, and both returned codes exchanged with S256. |
| Code exchange | Incorrect verifier, client, resource and callback were rejected. Only one of two simultaneous exchanges succeeded. Cancellation preserved state. Cross-origin approval was rejected. |
| Enrollment | An independent signer could not sign in before approval. The primary signed enrollment. The secondary required its own private key and the same wallet subject. |
| Consent | Both categories started denied. Granting activity left sleep blocked. Expanding consent required the primary and the reviewed retention terms. |
| Encrypted restore | Two software devices used distinct signing keys and a signed, encrypted transfer of their shared sync root. The secondary decrypted the original synthetic activity and sleep records. Changing the authenticated revision failed decryption. |
| Withdrawal | The secondary withdrew activity for the account. Both devices lost read and write access. Sleep remained readable. Regrant exposed an empty object at a higher revision and rejected the stale write. The sleep withdrawal also cleared its object. |

A separate run of the supplied `prototype/test-compose.sh` passed all 47 tests with zero skips, the remote demo and the backend replacement check. The vendored service and required proof module come from the supplied archive with SHA-256 `ce2621d076433dcf52e30e4123a8ff34e4d24f219f4cd60e6544d60464780cdb`.

The supplied Android and iOS directories contain READMEs only. These tests exercise the wire protocol and software-device encryption. Signed-app callbacks, the native pairing format, hardware-backed keys and physical Android-to-iOS restore still require the mobile projects and signed builds. The database uses a prototype limit of 256 accounts and 1,024 simultaneous sessions.

## Deployment handoff

For the production mobile profiles, follow the [wallet pilot deployment guide](DEPLOYMENT.md). It connects the existing wallet gate to the private services and covers a fresh installation, migration and rollback.

1. Prepare a private configuration directory outside the checkout. Give `issuer/` the files `tls.pem`, `tls.key`, `signing.pem`, `subject.key` and `lookup.dsn`. Use an RSA signing key of 2,048 to 8,192 bits and 32 random bytes for the subject key. Preserve the subject key across releases and signing-key rotation. Only the issuer runtime UID 10001 needs access to these secrets.
2. Have the gate database administrator apply [the lookup function](issuer/session.sql) and grant the `axonvault_lookup` role to a dedicated login. Put that login's connection string in `issuer/lookup.dsn`. Attach the gate database to the issuer's private `wallet_identity` network. Restrict the login to this lookup, and use verified PostgreSQL TLS when crossing hosts.
3. Give `vault/` its own `tls.pem`, `tls.key` and independently verified public `jwks.json`, readable by UID 1000. The issuer's key ID is the unpadded base64url SHA-256 of its DER SubjectPublicKeyInfo. Pin the replacement public key before switching signers, signal the vault with SIGHUP, then keep the previous pin through the last token's expiry. Use separate storage for health records, the erasure checkpoint and issuer grants. Restore and purge procedures must preserve withdrawals.
4. Give `edge/` its `tls.pem`, `tls.key` and trusted upstream `ca.pem`. Upstream certificates must cover the service names `issuer` and `vault`. Configure `AXON_VAULT_CONFIG_DIR`, `AXON_VAULT_ORIGIN`, `AXON_VAULT_DOMAIN`, `AXON_SNAPSHOT_DAYS` and `AXON_RECEIPT_DAYS`. Match `AXGT_AUTH_COOKIE_NAME` if the gate uses a custom name. The fixture uses 7 and 3 days. The deployment operator chooses and discloses the real retention terms.
5. The private edge listens on port 8443 on the dedicated `vault_front` network. After release approval, route the public vault prefix, authorization, token, wallet challenge, JWKS and discovery endpoints to this edge on the existing wallet origin. Keep the web UI and `/api/auth/*` on the existing gate. An existing Nginx HTTPS ingress can instead include [the exact route configuration](ingress/vault.conf) on the private service network. Configure all upstream access logs and shared caches to omit token exchanges, payloads and authorization URLs.
6. Compare both signed packages against the registered clients and profiles using the supplied archive's `prototype/client/provider-readiness.mjs`. Exercise sign-in, cancellation, pairing, separate grants, restore and withdrawal on supported signed devices. Android enrollment requires Android 13 or newer. Verify the public TLS chain and certificate renewal, review capacity and retention, and rehearse restoring backups against the separate erasure checkpoint before enabling external traffic.

## Recovering after a withdrawal

Withdrawing consent clears the active remote ciphertext for the selected category and blocks further uploads and downloads until the account grants consent again. Records already saved on a device remain available there.

Close ingress before restoring records. Keep the current erasure checkpoint when testing or restoring a database backup. The service rejects a database that predates a withdrawal recorded in that checkpoint. To rehearse against a deployed version, run `./axonvault/tests/run-restore-drill.sh CONTAINER` with the vault container name. The Compose drill uses its immutable image ID, synthetic records and separate temporary filesystems.

On a single host, a whole-host restore can rewind the records and the checkpoint together. Keep ingress, the issuer and the vault offline until independent evidence covers every withdrawal through the last accepted request and operators verify the corresponding deletions in the recovered database. Record the evidence before reopening. If complete evidence is unavailable, the outage can continue indefinitely. To roll back application code, retain the current records, checkpoint, grants and keys.
