# Updating wallet access on an AxonOS Vault host

This runbook covers the single-host deployment with browser consent, schema 8
and a frozen X baseline. The host command discovers the release directory from
the running gate's Compose labels. It uses the same gate, worker and launcher
images already in service. No rebuild or consent epoch increase is needed for
a routine wallet change.

## Choose the lists to edit

The updater compares both lists with the running configuration. Use commas
between distinct addresses. Order, case and surrounding spaces have no effect.

| Setting changed | Effect | Services recreated |
| --- | --- | --- |
| `AXONOS_GPU_CREDIT_GRANTERS` | Controls who can grant GPU hours from **Your workspace**. An empty list revokes all granter permissions. | Gate only |
| `AXONOS_WHITELISTED_WALLETS` | Controls storage exemptions, test credit eligibility and X exclusion on this host. Keep the list nonempty. | X worker, launcher, then gate |
| Both | Applies both sets of changes in one maintenance window. | X worker, launcher, then gate once |
| Neither | Leaves all services running. | None |

Whitelisting a wallet does not give it permission to grant credits. Adding
a granter does not fund that wallet, change storage billing or exclude its
conversions. A wallet can belong to both lists. The Vault pilot roster is
managed separately.

## Check and apply wallet access

1. In the authorized checkout, update the relevant list or lists in the
   private operator configuration. Keep existing addresses for additions.
   On this installation `AXONOS_TEST_CREDIT_WALLETS` must remain empty because it takes precedence
   for access and storage. Keep `X_CAPI_TEST_WALLET_BASELINE` unchanged.
2. From a clean checkout on the host, run the check below. Review both sets
   of counts and the services listed. The command never prints the addresses.
   Both commands use the deployment lock, so let an active build finish.
   The update intentionally runs only while the scheduler has no sessions or
   pending allocations.

   ```bash
   ./scripts/update-wallet-access.sh --check
   ```

3. In a maintenance window, run the update in a detached session. The gate
   briefly stops serving traffic. **Apply includes every pending change to
   both lists.** If either list shows an unexpected change, correct it before
   applying.

   ```bash
   tmux new-session -d -s axonos-wallet-access -c "$PWD" \
     './scripts/update-wallet-access.sh --apply || { echo "Update failed. Check service state."; exec bash; }'
   ```

   Attach with `tmux attach -t axonos-wallet-access` while it runs. Repeat
   `--check` after completion. Both lists should report zero changes.
   For a newly authorized granter, sign in with that wallet and confirm
   **Your workspace → Grant GPU hours** appears. No test transfer is needed.

For intentional removals, add `--allow-removals` to both check and apply.
Removing a granter revokes permission to issue future grants. Previously
issued credits remain. Removing a whitelist entry can resume storage billing
and expose a home to the normal debt cleanup policy. X suppression history
remains in place.

The command checks the gate, launcher, X worker, NetBird proxy, billing
configuration and Vault links. It refuses unrelated environment changes,
unverified images or a missing baseline. It locks new allocations. For a
granter-only change, the worker keeps delivering pending conversions and
the launcher keeps running. A whitelist change requires an empty X queue,
drains the original gate and worker, and saves a private X database archive
before staging replacements. It validates the worker first, then checks the
launcher and storage exemptions. In both cases, the command copies the public
Vault trust files to the new gate before startup and checks internal TLS and
the public sign-in and desktop endpoints. It does not run database migrations.

## Where the host configuration lives

The original verified release is `bc7a0b2`. Its operator directory is
`~/.local/state/axonos/releases/bc7a0b2/` outside the checkout. A Git clone
alone cannot restore this host. Keep restricted backups of the directory,
the configured key files, the independent privacy and runtime volumes, and
the separate application databases. Use the latest verified site directory
for each host. Never put resolved Compose output, real wallets, dumps or
credentials into Git or an image build context.

| Private host file | Purpose |
| --- | --- |
| `RELEASE.md`, `stages` and image manifests | Local release history, verified immutable image IDs and recovery notes |
| `after-site.json` | Controller checks for the upgraded launcher, storage policy, original X baseline, public sign-in mode and existing wallet database network |
| `operator-site.json` | The same settings plus the gate, X worker and privacy initializer image pins |
| `relay-site.json` | Existing internal Vault front network and gateway priority |
| `axonvault-gate/ca.pem` and `axonvault-gate/proxy-ip` | Public edge trust certificate and verified immediate proxy peer, installed in the gate under `/run/axonvault-gate/` |
| `before-site.json` | Historical pre-upgrade state only |
| `*.dump` | Private X database recovery points, including pre-change archives |

The owner runs the deployment. Use mode 0700 on the operator directory and
0600 on each overlay. Inside that private directory, use 0755 on
`axonvault-gate/` and 0444 on its two public files so the gate can read
them after Docker copies them. Verify the actual connected NetBird proxy and the
edge certificate before restoring them. The gate expects one trusted hop
and the connected proxy's single IPv4 address with a /32 mask.

For a release with the same layout, Compose uses project `axonos`, profile
`x-capi`, the checkout as project directory, and the private deployment
environment. The operator file order is significant.

1. `docker-compose.yml`
2. `docker-compose.x-capi.yml`
3. `operator-site.json` in the operator directory
4. `docker-compose.x-capi-live.yml`
5. `relay-site.json` in the operator directory

For the controller's consistency checks the command uses `after-site.json`
in position 3 and verifies the final pins and relay separately. Generic
Compose recreation or the standard gate-only rollout omits site settings.
A container restart keeps the old environment. A recreation requires the
overlays and a fresh installation of the gate's public relay files.

## Reconstructing the overlays

These are illustrative Compose fragments in YAML for readability. The host
uses their JSON equivalents. Replace all placeholders from approved release
records. Preserve the exact original billing cutoff and maintenance setting.
The frozen baseline is the union of the two operational wallet lists **before**
the first migration, seven addresses on the original host. Deriving it from
today's list would change the accepted consent fingerprint.

```yaml
# after-site.json, shown as YAML
services:
  postgres:
    networks:
      existing_wallet_identity:
        aliases: [wallet-db]
  axonos:
    environment:
      X_CAPI_TEST_WALLET_BASELINE: "<frozen list>"
      AXON_PRIVY_ONRAMP: "off"
  x-capi-worker:
    environment:
      X_CAPI_TEST_WALLET_BASELINE: "<same frozen list>"
  axonos-launcher:
    image: "<verified launcher image ID>"
    environment:
      AXGT_STORAGE_MAINTENANCE_ENABLED: "<existing maintenance setting>"
      AXGT_STORAGE_BILLING_FROM: "<original timestamp with time zone>"
      AXONOS_GPU_CREDIT_GRANTERS: ""
      AXON_PRIVY_APP_ID: ""
      AXON_PRIVY_PUBLIC_KEY: ""
      AXON_PRIVY_ENABLED: ""
      AXON_PRIVY_UI_ENABLED: ""
      X_CAPI_TEST_WALLET_BASELINE: ""
networks:
  existing_wallet_identity:
    external: true
    name: "<existing Vault identity network>"
```

For `operator-site.json`, copy that structure and set `services.axonos.image`
to the verified gate ID. Set both `services.x-capi-worker.image` and
`services.x-capi-privacy-init.image` to the same verified worker ID. Preserve
the session desktop pin from the base file. The shared `axonos:latest` tag
does not select the pinned desktop or override the release gate ID.

```yaml
# relay-site.json, shown as YAML
services:
  axonos:
    networks:
      existing_vault_front:
        gw_priority: -1
networks:
  existing_vault_front:
    external: true
    name: "<existing internal Vault front network>"
```

For a new software release, validate all three immutable images, review the
overlays and retain the persistent volumes. Check that both external networks
are the expected private bridges. Stage only the affected services with
dependencies disabled. Establish worker readiness and the launcher's storage
exemption set before starting the staged gate with the relay files installed.
Verify the [Vault acceptance checks](../axonvault/DEPLOYMENT.md#start-privately-and-verify)
and [X policy](X_CAPI.md#verified-wallet-only-measurement). Do not run the
wallet command as a first-install or software upgrade tool.

## Failure and recovery

If the check fails, correct the reported discrepancy and repeat the check.
If a gate-only replacement fails, inspect the gate before retrying. Restore
the verified gate image with the operator overlays and public relay files
before starting it. Verify its health, TLS and public endpoints. Leave
the launcher, worker and databases running.

If the whitelist drain or backup fails before replacement, the command attempts to
restart the unchanged originals. Once worker replacement begins, stop and
inspect service state on failure. Keep the current X database, keys and
independent attestation together. Complete the upgrade forward using matching
images and overlays. Never erase the wallet history or decrease the epoch.

For a recovery rehearsal use an isolated PostgreSQL 15 instance with no
network and the original role and database grants. Recreate the exact catalog
using the committed X migrations from the backup version. The initial schema 7
release used revision `991964b`, and schema 8 used `bc7a0b2`. On an empty,
disposable instance only, remove the two fresh seed rows in the schema metadata
and capacity tables before a single-transaction data-only restore. Verify the
version-specific catalog and ACL postflight, consent fingerprint, worker
ticket cutoff, exclusion history, accepted and deduplication counts. A plain
full SQL restore can change check expressions and owner ACL representation.
The private release notes identify the tested archives. Never use a rehearsal
database to deliver live events.
