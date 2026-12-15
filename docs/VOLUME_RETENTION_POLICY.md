# Persistent Storage Volume Retention & Cleanup Policy

AxonOS provides users with persistent storage for their desktop sessions backed by loop-backed `ext4` Docker volumes (`axgt-user-storage-<sanitized_wallet>`). Volumes are provisioned as sparse `.ext4` image files under `/var/lib/docker/axonos_storage/`.

Users choose 10 to 500 GB of capacity, with 100 GB selected by default. Billing measures disk blocks used by files and directories with `du -sk`. Each GB represents 1,048,576 KiB. At the default rate, a home using 20 GB of a 100 GB volume costs 1 credit-minute per hour.

**The checked-in Compose stack pauses billing and automatic deletion by default.** The following lifecycle describes enabled billing. Charges apply to active and inactive homes and may take the wallet balance below zero. Older ledger entries describe this as "Offline storage charge" even for active sessions.

The pinned launcher predates the separate billing start and storage exemptions.
The rules below require the updated launcher. Follow the
[coordinated rollout procedure](PRODUCTION_DEPLOYMENT.md#resuming-storage-billing-without-deletion)
before enabling deductions.

**Whitelisted homes are exempt.** The launcher skips their usage measurements,
storage debits and debt-based pruning, even when a wallet already has a negative
balance. The exemption leaves past ledger entries, compute charges, access
checks and capacity limits unchanged. Wallet addresses match case-insensitively
against `AXONOS_TEST_CREDIT_WALLETS`, falling back to `AXONOS_WHITELISTED_WALLETS`
when the primary list is empty. The test credit switch only controls grants.

Each enabled sweep records membership changes in `axgt_storage_exemptions`
before listing volumes. Adding a wallet stops charges and debt pruning without
settling any unbilled partial interval or reversing earlier debits. Removing it
starts a new billing period at the first sweep that observes the removal.
Repeated sweeps and restarts preserve this timestamp. Changes to one wallet
never move the billing start for another. A change that begins and ends between
observations cannot be reconstructed from a later snapshot of the list.

Demo/guest sessions and launches flagged `ephemeral_storage` receive no persistent volume and are outside this policy. The whole subsystem is gated by `AXGT_PERSISTENT_STORAGE_ENABLED` (default `true`).

---

## 1. Lifecycle Summary

| Lifecycle Event | Container State | Volume State | Action / Billing |
| :--- | :--- | :--- | :--- |
| **Active Session** | Running | Mounted | Compute credits deducted on heartbeat; the storage sweep also charges the volume footprint. |
| **Credits Exhausted** | Running (Grace Period) | Mounted | Active for **2 hours** to allow top-up. Compute billing stopped; storage billing continues under this policy. |
| **Grace Period Expiry** | **Destroyed** | Unmounted (Saved) | Resources (GPU, CPU, RAM) released. Volume saved. |
| **Storage Billing (no session)** | N/A | Saved | Storage charges keep accruing to the balance. Credit balance may go negative. |
| **Debt Limit Exceeded** | N/A | Depends on maintenance | Billing alone preserves the volume. Full maintenance can remove the volume below the configured threshold. |

---

## 2. Configured Variables

With persistent homes enabled, the updated launcher uses these settings.

| Maintenance | Billing start | Storage charges for regular wallets | Startup capacity scan and automatic debt pruning |
|---|---|---|---|
| Off | Empty | Paused | Both off |
| Off | Timestamp with time zone | From the configured start | Both off |
| On | Empty | Existing elapsed-time rules, up to seven days per charge | Both enabled |
| On | Timestamp with time zone | From the configured start | Startup scan enabled. Pruning can run once the start arrives. |

Keep maintenance off to resume billing alone. A displayed price or an enabled
persistent home does not establish that the worker is deducting credits.

- `AXGT_STORAGE_MAINTENANCE_ENABLED` controls startup capacity scans and debt pruning. Compose fixes it to `false`.
- `AXGT_STORAGE_BILLING_FROM` enables billing from a fixed ISO 8601 time with a time zone. Leave it empty with maintenance off to pause all background storage work. See [resuming billing](PRODUCTION_DEPLOYMENT.md#resuming-storage-billing-without-deletion).
- `AXGT_PERSISTENT_STORAGE_ENABLED`: Master switch for per-wallet volumes and the billing/prune sweep (default: `true`).
- `AXGT_PERSISTENT_STORAGE_DIR`: Host directory for the sparse `.ext4` images (default: `/var/lib/docker/axonos_storage`; must match the launcher bind mount in `docker-compose.yml`).
- `AXGT_PERSISTENT_STORAGE_MOUNT_PATH`: In-container mount point (default: `/home/aXonian`).
- `AXGT_PERSISTENT_STORAGE_VOLUME_PREFIX`: Docker volume name prefix (default: `axgt-user-storage-`).
- `AXGT_SESSION_CREDIT_GRACE_MINUTES`: How long a credit-exhausted running container is retained for top-up before teardown (default: `120` minutes).
- `AXGT_PERSISTENT_STORAGE_GB_HOUR_COST_MINUTES`: The storage cost in equivalent desktop minutes per GB per hour (defaults to `0.05` minutes/GB-hour).
- `AXGT_PERSISTENT_STORAGE_CLEANUP_INTERVAL_SECONDS` defaults to 3600 seconds, with a 60-second minimum. The worker first checks after 30 seconds. Charges start at the latest of the configured billing start, volume creation, the wallet's most recent exemption removal and its last storage deduction. Intervals under 60 seconds carry forward and each charge covers at most 168 hours.
- `AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES`: The maximum storage debt allowed before volume deletion, expressed as a negative value (default: `-1440.0` minutes / -24 hours of standard compute equivalent).

See [`ENVIRONMENT_VARIABLES.md`](ENVIRONMENT_VARIABLES.md#persistent-storage-per-wallet-volumes) for the full table.

---

## 3. Built-in Stack Automation (Recommended)

The launcher checks the local Docker volume and verifies any ext4 loop device against the wallet's backing image. A temporary container uses a read-only mount with copy-up disabled. The host must have the `alpine` image locally. A failed measurement skips the debit and leaves the last charge time unchanged. A later successful measurement can therefore cover the missed interval.

Each charge updates the wallet and writes a `usage_deduction` row with `created_by = volume_billing_daemon` in one transaction. Automatic deletion requires explicit maintenance and a successful measurement. An invalid or nonnegative threshold suppresses deletion while billing continues.

The worker measures usage before locking the deposit row. It then checks the
current balance, exemption and last deduction. This preserves a payment or
compute charge posted during measurement and prevents two overlapping sweeps
from charging the same interval. A failed ledger insert rolls back the debit.
The worker skips ambiguous wallet matches and mismatched loop devices.

### Reclaiming space on a debt breach

Deleting a home is irreversible. At the default threshold a balance of exactly
−1,440 is still eligible to keep its home. A lower balance can trigger removal
during the same sweep that posted a debit. There is no additional storage
grace period. Only an explicit true maintenance setting enables automatic
removal, even on older installations with implicit billing.

The launcher and manual tool recheck the balance under a database row lock,
take the session allocation guard, check current and recorded exemptions, and
skip non-ended sessions. They require one wallet, one matching capacity record,
a local Docker volume backed by the expected loop device, and a regular
single-link ext4 image of the registered capacity. A changed volume, in-use
device, container reference, failed inspection or ambiguous mapping prevents
removal. Legacy plain Docker volumes require separate review.

Cleanup uses normal Docker volume removal, clears the verified loop device
through its open file descriptor and checks for deferred detach before
unlinking the same image. The capacity record is retired on success.
Deposits and billing history are retained. Disk operations and PostgreSQL
cannot commit atomically. If an operation fails after Docker removal, pause
cleanup for the affected home and inspect the volume, loop association, image
and capacity record before provisioning. A retained image can still contain
user data. Never remove a file just because its Docker volume is missing.

### Why storage charges paused

| Date (IST) | Evidence | Operational effect |
|---|---|---|
| 9 June 2026 | `2284e3c` | Introduced storage deductions and debt pruning in one worker. |
| 9 July 2026 | `535cc54` | Switched to elapsed time to prevent a launcher restart from charging a full interval. |
| 7 October 2026 | `ddb7c99` | Added the maintenance switch to protect inactive homes during upgrades. Disabling the worker also paused billing. |
| 8 October 2026 | Ledger review on 15 December | Last observed deduction before the pause. |
| 28 October 2026 | `4b2731a` | Compose began explicitly enabling persistent homes and disabling maintenance. |

The last debit before the pause predates the Compose change. The upgrade procedure
explains why operators could disable maintenance. The available evidence
does not establish which action stopped the worker on 8 October or how long
the pause was intended to last. On the older launcher, switching maintenance
back on can charge up to seven days and remove homes below the debt threshold.

---

## 4. Using the Pruning Script

The host-side utility `scripts/prune_user_volumes.py` skips whitelisted homes
in previews and live runs. Supply the same wallet list to the host process
as to the launcher. The utility reads the process environment and cannot infer
exemptions from the database balance. It stops before scanning if both list
variables are absent. Set `AXONOS_TEST_CREDIT_WALLETS` explicitly to an empty
value only when there are no exempt wallets and the legacy list is empty.

### Command Arguments

- `--debt-limit <float>`: Set a custom debt threshold limit in minutes (default: reads `AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES`).
- `--prefix <string>`: Set the prefix of the named volumes (default: `axgt-user-storage-`).
- `--dry-run`: Runs the same eligibility and device checks without mounting, detaching, deleting or changing capacity records.

### Running a preview

Use the launcher database, exemption lists and storage directory. The host
must have Docker and loop device access. Run the preview before applying the
same threshold. The live command can permanently destroy inactive homes.

```bash
python3 scripts/prune_user_volumes.py --dry-run
```

Omit `--dry-run` only for an approved cleanup. A missing exemption or
capacity table, a mismatch, or a failed device check requires review.
