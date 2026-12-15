# Deploy the wallet pilot behind an AxonOS gate

Use this procedure on a supported Linux Docker host with a working AxonOS wallet gate and its PostgreSQL database. The public app proxy sends requests to the gate on port 6080. The gate forwards the vault and OAuth routes over TLS to a private edge. The issuer checks the wallet session and pilot roster. The vault independently checks the roster, device proof and category consent.

## Establish the deployment inputs

1. Record the gate image ID, its source revision, the sidecar/overlay revision and the GitOps revision. Use the gate image's exact source revision in the authorized gate checkout when running the release controller. A new GPU host first needs the NVIDIA and Docker prerequisites, the wallet stack and a validated gate image containing `/axonos_gate/vault_proxy.py` and its call site in `websockify_gate.py`. The gate update controller operates on an existing deployment. See the [host prerequisites](../README.md) and [gate image and deployment procedure](../docs/PRODUCTION_DEPLOYMENT.md).
2. In the `axondao-io-gitops-main` checkout, inspect `components/axonos-proxy/overlays/mgmt-cluster/{httproute-desktop.yaml,nginx-configmap.yaml,deployment.yaml}`. Confirm the public hostname, the catch-all upstream and the proxy's private connectivity to the intended gate on TCP 6080. A different server needs the intended upstream identity or a reviewed upstream change. Keep the existing wallet origin `https://app.axonos.io` for these [mobile profiles](profiles/). Verify ordinary wallet sign-in before changing traffic.
3. Choose **fresh realm** or **migration** before provisioning storage. A fresh installation uses an unused set of volumes and independently generated keys. For a migration of existing accounts, quiesce the old writers, retain the wallet database and restore the vault records, current erasure checkpoint, issuer grants, subject key, signing material and public pins for the same realm. Check the source identities and restored state before startup. Starting against empty volumes can look like a successful new installation. A whole-host restore also requires the [withdrawal reconciliation procedure](README.md#recovering-after-a-withdrawal).

Supply these values through a private operator environment. Run the shell fragments below in the same Bash session from the AxonOS checkout. Use Docker Compose with support for `!override` and Docker Engine with `network connect --gw-priority`. The vault commands pass `--env-file /dev/null` and take configuration from explicit exports.

| Shell input | Value or contract |
|---|---|
| `VAULT_PROJECT`, `GATE`, `WALLET_DB` | Stable vault Compose project name and the intended running gate and wallet PostgreSQL container names or IDs. |
| `AXON_VAULT_ORIGIN`, `AXON_VAULT_DOMAIN` | `https://app.axonos.io` and `app.axonos.io` for the supplied profiles. |
| `AXON_VAULT_ACCESS_MODE` | Shared by the OAuth issuer and Vault. The production default, `pilot`, requires a valid roster. Select `public` explicitly to allow any authenticated, non-guest identity to enroll its own device and account. |
| `AXON_VAULT_CONFIG_DIR` | Absolute, private directory outside both checkouts, readable by the provisioning operator. |
| `AXON_VAULT_FRONT_NETWORK`, `AXON_VAULT_IDENTITY_NETWORK` | Two distinct dedicated internal bridge networks. The front joins the gate and edge. The identity network joins the issuer and wallet database. |
| `AXON_VAULT_RECORDS_VOLUME`, `AXON_VAULT_CHECKPOINT_VOLUME`, `AXON_VAULT_GRANTS_VOLUME` | Three distinct external volume names. Select the reviewed existing volumes for a migration. Compose refuses missing external volumes. |
| `AXON_SNAPSHOT_DAYS`, `AXON_RECEIPT_DAYS` | Approved retention periods for records and receipts. Match the terms shown to users. |
| `AXGT_AUTH_COOKIE_NAME` | Set to the gate's cookie name if it differs from the default `axgt_auth_token`. |

## Vault enrollment

For an enrollment policy change, recreate the issuer and Vault with the same mode and retain their volumes, issuer identity and roster. Refresh the private edge's upstream connections after service recreation. To return to pilot access, refresh the intended roster first and recreate both services in `pilot` mode. They recheck eligibility when redeeming grants and using device sessions. Newly excluded users lose access and their stored records survive the switch.

Public enrollment has the same limit of 256 accounts per Vault database. At capacity, new enrollments receive HTTP 429. Existing accounts can still sign in, subject to session limits. Each verified identity can claim a slot. Review enrollment abuse and load before raising this limit because identity state is serialized into a single SQLite row. AxonOS workspace admission is configured separately.

## Prepare private resources

For an empty installation, create the two named networks with `docker network create --internal --driver bridge` and each of the three new named volumes with `docker volume create`. Confirm the chosen names are unused first. For an existing installation, inspect the actual mounts and select its current resources. Verify both bridges report `Internal=true` and review their member containers. Use one active gate/edge pair per front network.

Provision the following configuration through the operator's secret store or PKI. Keep private keys, DSNs, wallet lists, peer addresses and volume contents outside Git. Give each service read access only to its own directory. The issuer runs as UID 10001 and the vault as UID 1000.

| Under `AXON_VAULT_CONFIG_DIR` | Required material |
|---|---|
| `issuer/` | TLS certificate and key for DNS name `issuer` (`tls.pem`, `tls.key`), RSA `signing.pem`, 32-byte `subject.key`, and `lookup.dsn` for a dedicated wallet lookup login. The DSN host must resolve on the identity network. |
| `vault/` | TLS certificate and key for DNS name `vault`, plus `jwks.json` independently pinned to the issuer signing public key. See the [key format and rotation instructions](README.md#deployment-handoff). |
| `edge/` | `tls.pem` and `tls.key` for `app.axonos.io`. The public `ca.pem` authenticates the internal issuer and vault certificates. |
| `gate/` | Public `ca.pem` authenticating the edge certificate. Keep the CA signing key outside the deployment. |
| `pilot/` | Directory writable by the roster publisher and traversable by both service UIDs. Both services mount it read-only so they see atomic replacements of `subjects.json`. |

Have the wallet table owner apply [issuer/session.sql](issuer/session.sql) to the correct gate database. Grant the dedicated issuer login membership in `axonvault_lookup`. Verify the login can execute the lookup function and has no direct access to the wallet token table. Use the cookie name and realm already used by the gate. Preserve the issuer subject key when migrating or rotating the signing key.

On first attachment, connect the existing containers to their respective private networks. Use the identity network alias below in the issuer DSN. On subsequent runs inspect the existing attachments and aliases before making changes. Preserve the original network attachments and default routes of both containers.

```sh
docker network connect --gw-priority -1 --alias wallet-db "$AXON_VAULT_IDENTITY_NETWORK" "$WALLET_DB"
docker network connect --gw-priority -1 --alias wallet-gate "$AXON_VAULT_FRONT_NETWORK" "$GATE"
```

## Start privately and verify

Begin with the activation CA absent from `/run/axonvault-gate/ca.pem` in the target gate. A gate built with the relay answers 404 for discovery while closed. For a migration, keep the target outside the public routing path until its private checks pass. A project or container replacement needs its network attachments and trust settings verified again.

```sh
vault_compose() {
    docker compose --env-file /dev/null -p "${VAULT_PROJECT:?set the vault project}" \
        -f axonvault/compose.yaml -f axonvault/compose.pilot.yaml "$@"
}
refresh_roster() {
    python3 axonvault/issuer/pilot_roster.py --from-gate "${GATE:?set the gate container}" \
        --origin "$AXON_VAULT_ORIGIN" --subject-key "$AXON_VAULT_CONFIG_DIR/issuer/subject.key" \
        --output "$AXON_VAULT_CONFIG_DIR/pilot/subjects.json"
}
vault_compose config --quiet && refresh_roster && vault_compose up --build -d
vault_compose ps --all
```

The helper reads only `AXONOS_WHITELISTED_WALLETS` from the running gate and writes realm-specific subjects. A missing or empty list admits nobody. An invalid or unavailable wallet source publishes an empty roster and returns an error. Check the exit status and expected count. Repeat the refresh after a membership change and before reopening on a replacement gate. Keep the routes closed if the roster cannot be published or verified.

The overlay publishes no host port. Obtain the edge address from the target Docker host with the following command.

```sh
docker inspect --format '{{json .NetworkSettings.Networks}}' "$(vault_compose ps -q edge)" |
    python3 -c 'import json, os, sys; print(json.load(sys.stdin)[os.environ["AXON_VAULT_FRONT_NETWORK"]]["IPAddress"])'
```

On a Linux host that can reach its Docker bridge, forward a workstation loopback port over SSH to that address and port 8443. On the workstation, set `EDGE_IP` to the returned address, `SSH_TARGET` to the approved destination, and `EDGE_CA` to a verified copy of the public edge CA. Run the tunnel and probe in separate terminals.

```sh
ssh -o ExitOnForwardFailure=yes -N -L "127.0.0.1:20443:${EDGE_IP}:8443" "$SSH_TARGET"
```

```sh
curl --fail --connect-to app.axonos.io:443:127.0.0.1:20443 --cacert "$EDGE_CA" \
    https://app.axonos.io/.well-known/oauth-authorization-server
```

Use the same transport override in the wallet test client and preserve the canonical issuer URL, Host and TLS SNI. The private edge forwards only the challenge, wallet verification and wallet status routes to the gate, in addition to the OAuth and vault routes.

| Private check, then repeat from outside the VPN after activation | Expected result |
|---|---|
| Existing wallet sign-in, discovery, JWKS | HTTPS verifies. Ordinary sign-in succeeds. Discovery advertises the canonical issuer, endpoints and S256. The signing key matches the configured public pin. |
| Listed disposable wallet | Complete S256 for both mobile clients and verify the same account. Enroll a fresh secondary with the authorized primary, then authenticate with the secondary's signed proof. |
| Embedded wallet | For both clients, redeem the [signed wallet grant](README.md#embedded-wallet-sign-in) and compare its subject with browser sign-in. Check rejection after expiry, after a successful redemption, with a different verifier, and with a valid signature from an unlisted wallet. Public activation requires gate and private-edge support for the exact challenge path. |
| Second, unlisted disposable wallet | Ordinary sign-in succeeds. Both vault authorization requests are denied. No vault token is issued and wallet-cookie enrollment is denied. |
| Anonymous health reads | Activity and sleep each return 401. Use only synthetic records for any consent, upload or restore checks. |

Use the [isolated Compose suite](README.md#isolated-verification) to rehearse consent, revocation and browser callbacks. Run `./axonvault/tests/run-restore-drill.sh "$(vault_compose ps -q vault)"` against the selected vault image to check stale-backup rejection on disposable storage.

## Activate, close and recover

Verify the immediate TCP peer observed **at the gate** during a known proxy request against the proxy's private-network identity. Verify that the proxy sets the HTTPS scheme from its trusted ingress. The gate expects a single IP in `proxy-ip`. Set `APP_PROXY_PEER` to that verified address. Use the following probe from the gate to check private DNS, the TLS 1.3 connection and the edge certificate for `app.axonos.io`. It takes the public CA on standard input and leaves the activation path closed.

```sh
docker exec -i "$GATE" python3 -c '
import socket, ssl, sys
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.minimum_version = ssl.TLSVersion.TLSv1_3
ctx.load_verify_locations(cadata=sys.stdin.read())
with socket.create_connection(("axonvault-pilot-edge-1", 8443), timeout=5) as conn:
    with ctx.wrap_socket(conn, server_hostname="app.axonos.io") as tls:
        print(tls.version())
' < "$AXON_VAULT_CONFIG_DIR/gate/ca.pem"
```

Resolve peer ambiguity, certificate failure or a failed private wallet check before activation.

On an operator-approved switch, use the following in the target gate's writable runtime directory. Install the public CA last. Its presence enables forwarding on the next request. The existing GitOps catch-all handles the new paths.

```sh
(
    set -eu
    : "${APP_PROXY_PEER:?verify the private proxy peer first}"
    docker exec -u 0 "$GATE" test ! -e /run/axonvault-gate/ca.pem
    refresh_roster
    docker exec -u 0 "$GATE" install -d -m 0755 /run/axonvault-gate
    printf '%s\n' "$APP_PROXY_PEER" | docker exec -i -u 0 "$GATE" sh -ec \
        'cd /run/axonvault-gate && cat > peer.next && chmod 0444 peer.next && mv -f peer.next proxy-ip'
    docker cp "$AXON_VAULT_CONFIG_DIR/gate/ca.pem" "$GATE:/run/axonvault-gate/ca.next"
    docker exec -u 0 "$GATE" sh -ec \
        'cd /run/axonvault-gate && chmod 0444 ca.next && mv -f ca.next ca.pem'
)
```

Repeat the table from outside the VPN with normal DNS and system CA trust, with the SSH tunnel and transport overrides disabled. If a check fails, close the relay immediately and verify public discovery returns 404 while ordinary wallet sign-in still succeeds. To close it on a gate configured as above, run the following command.

```sh
docker exec -u 0 "$GATE" rm -f /run/axonvault-gate/ca.pem
```

To take the vault offline, close the relay, then run `vault_compose stop edge` followed by `vault_compose stop issuer vault`. Retain the named volumes, original keys and current withdrawal checkpoint through image rollback. The sidecars use manual startup. Recheck the target volumes and withdrawal state before every recovery. After a whole-host restore keep the vault offline until independent evidence accounts for every withdrawal. Incomplete evidence can mean indefinite downtime. A withdrawal clears the selected remote category and blocks further sync. Previously saved device copies remain local.

## What has been rehearsed

A single-host Compose rehearsal used the production issuer name on isolated Docker networks with a disposable CA, wallet gate, database, wallets and volumes. Both mobile registrations completed S256 through the private edge and again through the activated gate. The authorized primary enrolled a fresh secondary on the same account. The second wallet could sign in to the wallet gate while vault authorization and enrollment returned 403. Anonymous activity and sleep reads returned 401. After closing the relay, discovery returned 404 and ordinary wallet sign-in succeeded. The backup drill rejected the pre-withdrawal database before listen with the current checkpoint, then reopened the current state with empty consent, absent ciphertext and a denied read.

The rehearsal covered the relay source and the sidecar overlay on internal networks. A target deployment still needs its own image validation, proxy reachability, independent public TLS and wallet checks. Installing the GPU stack on a second physical server and migrating existing user data remain separate validations.
