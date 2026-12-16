#!/usr/bin/env python3
"""
Host-side launcher service for AxonOS sessions.

Run this service on the Docker host (not inside the AxonOS gate container) and
configure gate/session_manager to use:

  AXGT_SESSION_LAUNCHER_MODE=http
  AXGT_SESSION_LAUNCHER_URL=http://<host>:8090
  AXGT_SESSION_LAUNCHER_TOKEN=<shared-secret>
"""

from datetime import datetime
import hashlib
import json
import logging
import math
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from flask import Flask, jsonify, request

if __package__:
    from .storage_cleanup import prune_home
    from .wallet_policy import configured_wallets, storage_billing_exempt
else:
    from storage_cleanup import prune_home
    from wallet_policy import configured_wallets, storage_billing_exempt


_ALLOCATION_KEY_LABEL = "com.axonos.session-allocation-key-sha256"


def _allocation_key_digest(files_key: str) -> str:
    return hashlib.sha256(str(files_key or "").encode("utf-8")).hexdigest()


def _tool_path(name: str) -> str:
    path = shutil.which(name)
    if path:
        return path
    for fallback in (f"/sbin/{name}", f"/usr/sbin/{name}", f"/bin/{name}", f"/usr/bin/{name}"):
        if os.path.exists(fallback):
            return fallback
    return name

try:
    from .docker_gpu_cli import (
        SESSION_MEDIA_ENV_NAMES,
        docker_run_gpus_device_value,
        normalize_session_template,
        session_runtime_config_digest,
        session_container_ompi_mca_env_flags,
        subprocess_env_for_nested_docker,
        strip_conflicting_gpu_run_flags,
        strip_unsafe_session_run_flags,
    )
except ImportError:
    try:
        from axonos_gate.docker_gpu_cli import (
            SESSION_MEDIA_ENV_NAMES,
            docker_run_gpus_device_value,
            normalize_session_template,
            session_runtime_config_digest,
            session_container_ompi_mca_env_flags,
            subprocess_env_for_nested_docker,
            strip_conflicting_gpu_run_flags,
            strip_unsafe_session_run_flags,
        )
    except ImportError:
        from docker_gpu_cli import (
            SESSION_MEDIA_ENV_NAMES,
            docker_run_gpus_device_value,
            normalize_session_template,
            session_runtime_config_digest,
            session_container_ompi_mca_env_flags,
            subprocess_env_for_nested_docker,
            strip_conflicting_gpu_run_flags,
            strip_unsafe_session_run_flags,
        )


try:
    from .guest_mode import is_guest_identity as _is_guest_identity
except ImportError:
    try:
        from axonos_gate.guest_mode import is_guest_identity as _is_guest_identity
    except ImportError:
        try:
            from guest_mode import is_guest_identity as _is_guest_identity
        except ImportError:
            # This service runs on the Docker host and may be deployed without the
            # gate package alongside it. Without the helper, treat nothing as a
            # guest: the gate's explicit payload flag still governs, so a demo is
            # never handed a persistent volume by this fallback -- it only loses
            # the redundant second opinion.
            def _is_guest_identity(_address):
                return False


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)
app = Flask(__name__)

_STORAGE_VOLUME_TABLE = "axgt_storage_volumes"


def _ephemeral_storage_for_payload(payload: Dict) -> bool:
    """Whether this launch runs without a persistent volume.

    Honours the gate's explicit flag and independently forces it for a guest
    identity, whose wallet field has already been matched against the live
    allocation row -- so a demo cannot end up provisioning an ext4 image that
    would outlive it even if the flag were lost in transit. Used for the runtime
    digest as well as the mount, so both always describe the same topology.
    """
    if bool(payload.get("ephemeral_storage")):
        return True
    return _is_guest_identity(str(payload.get("wallet_address") or ""))

_FORBIDDEN_SESSION_ENV_NAMES = {
    "AXONOS_TEST_CREDIT_WALLETS",
    "AXONOS_WHITELISTED_WALLETS",
    "AXGT_ADMIN_SECRET",
    "AXGT_CHALLENGE_DB_URL",
    "AXGT_CONTRACT_ADDRESS",
    "AXGT_GATE_HEARTBEAT_URL",
    "AXGT_REVENUE_WALLET",
    "AXGT_RPC_URL",
    "AXGT_SESSION_FILES_KEY",
    "AXGT_SESSION_ID",
    "AXGT_SESSION_LAUNCHER_TOKEN",
    "AXGT_STORAGE_BILLING_FROM",
    "AXGT_STORAGE_MAINTENANCE_ENABLED",
    "AXGT_WALLET_ADDRESS",
    "AXGT_WEBRTC_AGENT_TOKEN",
    "CDP_API_KEY_ID",
    "CDP_API_KEY_SECRET",
    "DATABASE_URL",
    "PGDATABASE",
    "PGHOST",
    "PGPASSWORD",
    "PGPORT",
    "PGUSER",
    "WEBRTC_AGENT_INTERNAL_KEY",
    "WEBRTC_GATE_INTERNAL_URL",
    "X402_SETTLEMENT_PRIVATE_KEY",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "USDC_CONTRACT_ADDRESS",
    "USDC_RPC_URL",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "X_CAPI_ACCESS_TOKEN",
    "X_CAPI_ACCESS_TOKEN_FILE",
    "X_CAPI_ACCESS_TOKEN_HOST_FILE",
    "X_CAPI_ALLOW_TEST_DB_URL",
    "X_CAPI_ALLOW_TEST_CONFIG_GUARD_BYPASS",
    "X_CAPI_ALLOW_TEST_CONFIG_GUARD_FILE",
    "X_CAPI_ALLOW_TEST_PRIVACY_FENCE",
    "X_CAPI_ALLOW_TEST_RATE_FILE",
    "X_CAPI_ALLOW_TEST_SECRETS",
    "X_CAPI_ALLOW_TEST_SOCKET",
    "X_CAPI_ALLOWED_ORIGIN",
    "X_CAPI_ATTRIBUTION_TTL_DAYS",
    "X_CAPI_CONSENT_POLICY_VERSION",
    "X_CAPI_CONSENT_POLICY_EPOCH",
    "X_CAPI_CONSENT_SOCKET",
    "X_CAPI_CONTEXT_KEY",
    "X_CAPI_CONTEXT_KEY_FILE",
    "X_CAPI_CONTEXT_KEY_HOST_FILE",
    "X_CAPI_CONTEXT_LIMIT",
    "X_CAPI_CONFIG_GUARD_FILE",
    "X_CAPI_DEPLOYMENT_ID",
    "X_CAPI_DB_URL",
    "X_CAPI_DB_URL_FILE",
    "X_CAPI_DB_URL_HOST_FILE",
    "X_CAPI_EVENT_DEPOSIT_COMPLETED",
    "X_CAPI_EVENT_SESSION_STARTED",
    "X_CAPI_EVENT_WALLET_VERIFIED",
    "X_CAPI_MAX_EVENT_AGE_HOURS",
    "X_CAPI_MODE",
    "X_CAPI_OWNER_DB_ROLE",
    "X_CAPI_PIXEL_ID",
    "X_CAPI_POSTGRES_BOOTSTRAP_PASSWORD_HOST_FILE",
    "X_CAPI_POSTGRES_BOOTSTRAP_USER",
    "X_CAPI_POSTGRES_DB",
    "X_CAPI_POSTGRES_WORKER_PASSWORD_HOST_FILE",
    "X_CAPI_PRIVACY_RATE_LIMIT_PER_MIN",
    "X_CAPI_PRIVACY_GLOBAL_RATE_LIMIT_PER_MIN",
    "X_CAPI_PRIVACY_FENCE_DIR",
    "X_CAPI_PRODUCTION_CHAIN_IDS",
    "X_CAPI_QUEUE_LIMIT",
    "X_CAPI_RATE_LIMIT_PER_MIN",
    "X_CAPI_RUNTIME_HOST_DIR",
    "X_CAPI_SEND_VALUES",
    "X_CAPI_TEST_DB_URL",
    "X_CAPI_TEST_WALLET_BASELINE",
    "X_CAPI_TWCLID",
    "X_CAPI_TWCLID_CHARSET",
    "X_CAPI_TWCLID_CONTRACT_VERSION",
    "X_CAPI_TWCLID_MAX_LENGTH",
    "X_CAPI_TWCLID_MIN_LENGTH",
    "X_CAPI_EXCLUDED_WALLETS",
    "X_CAPI_HASH_KEY",
    "X_CAPI_HASH_KEY_FILE",
    "X_CAPI_HASH_KEY_HOST_FILE",
    "X_CAPI_GLOBAL_RATE_LIMIT_PER_MIN",
    "X_CAPI_INGEST_ALLOWED_UID",
    "X_CAPI_INGEST_SOCKET",
    "X_CAPI_TRUSTED_PROXY_CIDRS",
    "X_CAPI_TRUSTED_PROXY_HOPS",
    "X_CAPI_WORKER_UID",
    "X_CAPI_UNUSED_DB_SECRET_VALUE",
    "X_CAPI_UPGRADE_V1",
    "X_CAPI_WORKER_DB_ROLE",
}

# Keep inherited tenant configuration deliberately narrow. Every value here is
# required by the in-container media agent and is safe to share across sessions;
# identity and control-plane values are injected explicitly per session instead.
_ALLOWED_SESSION_PASSTHROUGH_NAMES = set(SESSION_MEDIA_ENV_NAMES)
_session_operation_locks: Dict[int, threading.RLock] = {}
_session_operation_locks_guard = threading.Lock()
# A bounded set of per-name locks coordinates history access with volume
# replacement and pruning. Docker otherwise creates missing named mounts.
_volume_locks = tuple(threading.Lock() for _ in range(256))


def _volume_lock(name):
    return _volume_locks[hash(name) % len(_volume_locks)]


def _prune_volume(conn, wallet, prefix, limit, created_at):
    if not _pruning_enabled():
        return
    name = prefix + wallet.lower()
    with _volume_lock(name):
        try:
            if prune_home(conn, wallet, prefix, limit, expected_created=created_at):
                logger.info("Retired over-limit home %s and its backing image", name)
        except Exception as exc:
            # A failed cleanup must not interrupt other wallets' billing.
            logger.warning("Could not retire %s, check volume and image before retry: %s", name, exc)


def _session_operation_lock(session_id: int) -> threading.RLock:
    """Serialize lifecycle mutations for one deterministic tenant runtime."""
    sid = int(session_id)
    with _session_operation_locks_guard:
        return _session_operation_locks.setdefault(sid, threading.RLock())


def _db_connect_timeout_seconds() -> int:
    raw = (os.getenv("AXGT_SESSION_DB_CONNECT_TIMEOUT_SECONDS") or "5").strip()
    try:
        return max(1, min(30, int(raw)))
    except ValueError:
        return 5


def _record_persistent_storage_capacity(
    wallet_address: str,
    volume_name: str,
    provisioned_bytes: int,
) -> Tuple[bool, Optional[int], Optional[str]]:
    """Persist capacity only after the host has read verified ext4 metadata."""
    db_url = (os.getenv("AXGT_CHALLENGE_DB_URL") or "").strip()
    wallet = (wallet_address or "").strip().lower()
    if not db_url:
        return False, None, "launcher control database is not configured"
    if not wallet or not volume_name or provisioned_bytes <= 0:
        return False, None, "invalid persistent storage capacity observation"
    conn = None
    try:
        import psycopg2

        conn = psycopg2.connect(
            db_url,
            connect_timeout=_db_connect_timeout_seconds(),
        )
        with conn.cursor() as cur:
            # The launcher may be upgraded/restarted before the gate process
            # runs its additive migration, so keep this creation idempotent here.
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {_STORAGE_VOLUME_TABLE} (
                    wallet_address TEXT PRIMARY KEY,
                    volume_name TEXT NOT NULL,
                    provisioned_bytes BIGINT NOT NULL CHECK (provisioned_bytes > 0),
                    observed_at DOUBLE PRECISION NOT NULL
                )
            """)
            cur.execute(
                f"""INSERT INTO {_STORAGE_VOLUME_TABLE}
                        (wallet_address, volume_name, provisioned_bytes, observed_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (wallet_address) DO UPDATE SET
                        volume_name = EXCLUDED.volume_name,
                        provisioned_bytes = GREATEST(
                            {_STORAGE_VOLUME_TABLE}.provisioned_bytes,
                            EXCLUDED.provisioned_bytes
                        ),
                        observed_at = CASE
                            WHEN EXCLUDED.provisioned_bytes >=
                                 {_STORAGE_VOLUME_TABLE}.provisioned_bytes
                            THEN EXCLUDED.observed_at
                            ELSE {_STORAGE_VOLUME_TABLE}.observed_at
                        END
                    RETURNING provisioned_bytes""",
                (wallet, volume_name, int(provisioned_bytes), time.time()),
            )
            row = cur.fetchone()
            recorded_bytes = int(row[0]) if row and row[0] is not None else 0
            if recorded_bytes <= 0:
                raise RuntimeError("capacity upsert returned no value")
        conn.commit()
        return True, recorded_bytes, None
    except Exception as exc:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        return False, None, f"could not record persistent storage capacity: {exc}"
    finally:
        if conn is not None:
            conn.close()


def _credit_grace_max_seconds() -> int:
    raw = (
        os.getenv("AXGT_SESSION_CREDIT_GRACE_MINUTES")
        or os.getenv("AXGT_SESSION_PAUSED_MAX_MINUTES")
        or ""
    ).strip()
    try:
        minutes = int(raw) if raw else 120
        if minutes > 0:
            return minutes * 60
    except ValueError:
        pass
    return 120 * 60


def _session_grace_seconds() -> int:
    raw = (os.getenv("AXGT_SESSION_GRACE_SECONDS") or "").strip()
    try:
        value = int(raw) if raw else 60
        if value >= 0:
            return value
    except ValueError:
        pass
    return 60


def _require_token() -> Optional[Tuple[object, int]]:
    expected = (os.getenv("AXGT_SESSION_LAUNCHER_TOKEN") or "").strip()
    if not expected:
        # Explicitly allow no-token mode for local development only.
        return None
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.startswith("Bearer "):
        return jsonify({"ok": False, "error": "missing bearer token"}), 401
    token = auth[len("Bearer ") :].strip()
    if not secrets.compare_digest(token, expected):
        return jsonify({"ok": False, "error": "invalid bearer token"}), 401
    return None


def _container_name(session_id: int) -> str:
    return f"axgt-session-{session_id}"


def _image_name() -> str:
    return (os.getenv("AXGT_HOST_SESSION_CONTAINER_IMAGE") or "").strip()


def _persistent_storage_enabled() -> bool:
    raw = (os.getenv("AXGT_PERSISTENT_STORAGE_ENABLED") or "").strip().lower()
    if not raw:
        return True
    return raw in ("1", "true", "yes", "on")


def _storage_maintenance_enabled() -> bool:
    """Operator policy for automatic maintenance, independent of home access."""
    raw = os.getenv("AXGT_STORAGE_MAINTENANCE_ENABLED")
    if raw is None:
        # Preserve legacy installs. A billing start alone must never opt a
        # launcher into capacity reconciliation or deletion.
        return not os.getenv("AXGT_STORAGE_BILLING_FROM")
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ValueError("AXGT_STORAGE_MAINTENANCE_ENABLED must be true or false")


def _pruning_enabled() -> bool:
    # Legacy implicit maintenance must never opt a host into destroying data.
    return "AXGT_STORAGE_MAINTENANCE_ENABLED" in os.environ and _storage_maintenance_enabled()


def _storage_billing_from() -> Optional[float]:
    """None disables billing. An explicit cutover never grants prune permission."""
    maintenance = _storage_maintenance_enabled()
    raw = os.getenv("AXGT_STORAGE_BILLING_FROM", "")
    if not raw:
        # Keep the existing policy for installations without a billing cutover.
        return 0.0 if maintenance else None
    try:
        start = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if start.tzinfo is not None and start.timestamp() > 0:
            return start.timestamp()
    except (ValueError, OverflowError):
        pass
    raise ValueError("AXGT_STORAGE_BILLING_FROM requires an ISO 8601 timestamp with a time zone")


def _persistent_storage_volume_prefix() -> str:
    raw = (os.getenv("AXGT_PERSISTENT_STORAGE_VOLUME_PREFIX") or "axgt-user-storage-").strip()
    return "".join(c for c in raw if c.isalnum() or c in ("-", "_"))


def _persistent_storage_mount_path() -> str:
    raw = (os.getenv("AXGT_PERSISTENT_STORAGE_MOUNT_PATH") or "/home/aXonian").strip()
    if not raw.startswith("/") or any(c in raw for c in (" ", "\t", ";", "&", "|", "$", "`")):
        return "/home/aXonian"
    return raw


def _get_or_attach_loop_device(img_path: str) -> Optional[str]:
    losetup_bin = _tool_path("losetup")
    try:
        out = subprocess.check_output([losetup_bin, "-j", img_path], text=True).strip()
        if out:
            line = out.splitlines()[0]
            dev = line.split(":")[0].strip()
            if dev.startswith("/dev/loop"):
                return dev
        out_attach = subprocess.check_output([losetup_bin, "-f", "--show", img_path], text=True).strip()
        if out_attach.startswith("/dev/loop"):
            return out_attach
    except Exception as exc:
        logger.warning("losetup failed for %s: %s", img_path, exc)
    return None


def _ext4_filesystem_size(img_or_device: str) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """Return ext4 byte size and block size, failing closed on unreadable metadata."""
    dumpe2fs_bin = _tool_path("dumpe2fs")
    try:
        dump_out = subprocess.check_output(
            [dumpe2fs_bin, "-h", img_or_device],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        block_count = block_size = 0
        for line in dump_out.splitlines():
            field, separator, raw_value = line.partition(":")
            if not separator:
                continue
            if field.strip() == "Block count":
                block_count = int(raw_value.strip())
            elif field.strip() == "Block size":
                block_size = int(raw_value.strip())
        if block_count <= 0 or block_size <= 0:
            return None, None, "dumpe2fs omitted ext4 size metadata"
        return block_count * block_size, block_size, None
    except Exception as exc:
        return None, None, f"could not read ext4 size metadata: {exc}"


def _sync_persistent_storage_capacity_records() -> int:
    """Backfill trusted capacity records for volumes created before this release."""
    if not _storage_maintenance_enabled():
        return 0
    storage_dir = os.getenv(
        "AXGT_PERSISTENT_STORAGE_DIR",
        "/var/lib/docker/axonos_storage",
    ).strip()
    prefix = _persistent_storage_volume_prefix()
    if not prefix:
        return 0
    try:
        entries = list(os.scandir(storage_dir))
    except OSError as exc:
        logger.warning("Could not scan persistent storage images: %s", exc)
        return 0

    recorded_count = 0
    failures: List[str] = []
    for entry in entries:
        filename = entry.name
        if not filename.startswith(prefix) or not filename.endswith(".ext4"):
            continue
        volume_name = filename[:-5]
        wallet = volume_name[len(prefix):].lower()
        if (
            len(wallet) != 42
            or not wallet.startswith("0x")
            or any(ch not in "0123456789abcdef" for ch in wallet[2:])
        ):
            logger.warning("Skipping storage image with invalid wallet suffix: %s", filename)
            continue
        fs_bytes, _block_size, fs_error = _ext4_filesystem_size(entry.path)
        if fs_error or fs_bytes is None:
            logger.warning("Could not inspect legacy storage image %s: %s", filename, fs_error)
            failures.append(filename)
            continue
        recorded, _recorded_bytes, record_error = _record_persistent_storage_capacity(
            wallet,
            volume_name,
            fs_bytes,
        )
        if recorded:
            recorded_count += 1
        else:
            logger.warning("Could not backfill capacity for %s: %s", filename, record_error)
            failures.append(filename)
    if failures:
        raise RuntimeError(
            "persistent storage capacity backfill failed for: "
            + ", ".join(failures[:10])
        )
    return recorded_count


def _volume_has_running_container(volume_name: str) -> Tuple[Optional[bool], Optional[str]]:
    """Ask Docker whether a running container currently mounts this volume."""
    try:
        output = subprocess.check_output(
            ["docker", "ps", "--filter", f"volume={volume_name}", "--quiet"],
            text=True,
            stderr=subprocess.STDOUT,
        )
        return bool(output.strip()), None
    except Exception as exc:
        return None, f"could not verify whether volume is in use: {exc}"


def _ensure_persistent_storage_volume(
    volume_name: str,
    requested_storage_gb: int,
    wallet_address: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    with _volume_lock(volume_name):
        return _ensure_persistent_storage_volume_locked(volume_name, requested_storage_gb, wallet_address)


def _ensure_persistent_storage_volume_locked(volume_name, requested_storage_gb, wallet_address):
    if "unittest" in sys.modules and os.getenv("AXGT_REAL_STORAGE_TEST") != "1":
        return True, None
    storage_dir = os.getenv("AXGT_PERSISTENT_STORAGE_DIR", "/var/lib/docker/axonos_storage").strip()
    try:
        os.makedirs(storage_dir, exist_ok=True)
    except Exception as exc:
        return False, f"Could not create storage dir {storage_dir}: {exc}"

    img_path = os.path.join(storage_dir, f"{volume_name}.ext4")
    target_bytes = requested_storage_gb * 1024 * 1024 * 1024
    truncate_bin = _tool_path("truncate")
    mkfs_bin = _tool_path("mkfs.ext4")
    resize_bin = _tool_path("resize2fs")
    e2fsck_bin = _tool_path("e2fsck")
    losetup_bin = _tool_path("losetup")
    loop_dev: Optional[str] = None
    fs_bytes: Optional[int] = None
    block_size: Optional[int] = None
    capacity_recorded = False

    if not os.path.exists(img_path):
        logger.info("Creating new %d GB loop volume image at %s", requested_storage_gb, img_path)
        try:
            subprocess.check_call([truncate_bin, "-s", f"{requested_storage_gb}G", img_path])
            # root_owner makes the filesystem root writable by the session user.
            # A default mkfs leaves it root:root and, because the fresh fs already
            # contains lost+found, Docker skips its image-skeleton copy-up — the
            # session user then cannot write $HOME and the desktop session cannot
            # start. Wallets onboarded before the loop-ext4 migration were
            # populated in the plain-volume era and never hit this.
            subprocess.check_call([mkfs_bin, "-F", "-E", "root_owner=1000:1000", img_path])
        except Exception as exc:
            return False, f"Failed to initialize image file {img_path}: {exc}"
    else:
        curr_bytes = os.path.getsize(img_path)
        loop_dev = _get_or_attach_loop_device(img_path)
        if not loop_dev:
            return False, f"Could not bind loop device for {img_path}"
        fs_bytes, block_size, fs_error = _ext4_filesystem_size(loop_dev)
        if fs_error or fs_bytes is None or block_size is None:
            return False, f"Could not inspect volume {volume_name}: {fs_error or 'unknown ext4 metadata error'}"

        capacity_floor_bytes = fs_bytes
        if wallet_address:
            recorded, recorded_bytes, record_error = _record_persistent_storage_capacity(
                wallet_address, volume_name, fs_bytes
            )
            if not recorded or recorded_bytes is None:
                return False, record_error or "could not record persistent storage capacity"
            capacity_floor_bytes = max(capacity_floor_bytes, recorded_bytes)
            capacity_recorded = True

        if target_bytes < capacity_floor_bytes:
            gib = 1024**3
            provisioned_gb = (capacity_floor_bytes + gib - 1) // gib
            return False, (
                f"Persistent storage cannot be reduced from {provisioned_gb} GB "
                f"to {requested_storage_gb} GB. Existing volumes are growth-only; "
                f"choose at least {provisioned_gb} GB."
            )

        needs_truncate = target_bytes > curr_bytes
        needs_resize = target_bytes > fs_bytes
        if needs_truncate or needs_resize:
            logger.info(
                "Expanding volume %s: file %d GB -> %d GB, fs %d GB -> %d GB",
                volume_name, curr_bytes // (1024**3), requested_storage_gb,
                fs_bytes // (1024**3), requested_storage_gb,
            )
            in_use, usage_error = _volume_has_running_container(volume_name)
            if usage_error or in_use is None:
                return False, f"Could not safely expand volume {volume_name}: {usage_error or 'unknown Docker usage state'}"
            if in_use:
                return False, f"Cannot expand volume {volume_name} while a container is using it"
            try:
                if needs_truncate:
                    subprocess.check_call([truncate_bin, "-s", f"{requested_storage_gb}G", img_path])
                subprocess.check_call([losetup_bin, "-c", loop_dev])
                # resize2fs requires a forced check after some interrupted or
                # legacy growth attempts, even when the ext4 superblock says
                # the filesystem is clean.  The Docker usage check above is
                # the authoritative guard here because the launcher and Docker
                # daemon have different mount namespaces.
                fsck_result = subprocess.run(
                    [e2fsck_bin, "-f", "-p", loop_dev],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                if fsck_result.returncode not in (0, 1):
                    fsck_detail = (fsck_result.stdout or "").strip()[-1000:]
                    raise RuntimeError(
                        f"e2fsck could not safely prepare {loop_dev} "
                        f"(exit {fsck_result.returncode})"
                        + (f": {fsck_detail}" if fsck_detail else "")
                    )
                # An image may already be larger than this particular request
                # (for example, a legacy 500 GB image with a 100 GB filesystem
                # and a new 200 GB request).  Bare resize2fs would consume the
                # whole device, so pass the requested ext4 block count exactly.
                target_blocks = target_bytes // block_size
                subprocess.check_call([resize_bin, loop_dev, str(target_blocks)])
                resized_bytes, resized_block_size, resized_error = _ext4_filesystem_size(loop_dev)
                if (
                    resized_error
                    or resized_bytes is None
                    or resized_block_size is None
                    or resized_bytes + resized_block_size < target_bytes
                ):
                    raise RuntimeError(resized_error or "ext4 filesystem did not reach requested size")
                fs_bytes = resized_bytes
                block_size = resized_block_size
                if wallet_address:
                    recorded, recorded_bytes, record_error = _record_persistent_storage_capacity(
                        wallet_address, volume_name, fs_bytes
                    )
                    if not recorded or recorded_bytes is None:
                        raise RuntimeError(
                            record_error or "could not record resized storage capacity"
                        )
                    capacity_recorded = True
            except Exception as exc:
                return False, f"Failed to expand volume {volume_name}: {exc}"

    loop_dev = loop_dev or _get_or_attach_loop_device(img_path)
    if not loop_dev:
        return False, f"Could not bind loop device for {img_path}"

    if fs_bytes is None or block_size is None:
        fs_bytes, block_size, fs_error = _ext4_filesystem_size(loop_dev)
        if fs_error or fs_bytes is None or block_size is None:
            return False, f"Could not inspect volume {volume_name}: {fs_error or 'unknown ext4 metadata error'}"

    if wallet_address and not capacity_recorded:
        recorded, _recorded_bytes, record_error = _record_persistent_storage_capacity(
            wallet_address, volume_name, fs_bytes
        )
        if not recorded:
            return False, record_error

    try:
        inspect_out = subprocess.check_output(
            ["docker", "volume", "inspect", volume_name],
            stderr=subprocess.STDOUT,
            text=True
        )
        vol_data = json.loads(inspect_out)
        if vol_data and isinstance(vol_data, list):
            options = vol_data[0].get("Options") or {}
            if options.get("type") == "ext4" and options.get("device") == loop_dev:
                return True, None
            subprocess.run(["docker", "volume", "rm", "-f", volume_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, Exception):
        pass

    try:
        subprocess.check_call([
            "docker", "volume", "create",
            "--driver", "local",
            "--opt", "type=ext4",
            "--opt", f"device={loop_dev}",
            volume_name
        ])
        return True, None
    except Exception as exc:
        return False, f"Failed to create docker volume {volume_name}: {exc}"


# lxcfs (https://linuxcontainers.org/lxcfs) serves cgroup-aware procfs views.
# Session containers run without CPU/RAM ceilings by design (compute is shared
# across tenants), so meminfo/cpuinfo still show host totals; the views that
# do change are uptime (container age, not host boot) and loadavg (container
# scoped), which keeps in-session tooling from reporting the host's lifetime.
_LXCFS_PROC_FILES = (
    "cpuinfo",
    "diskstats",
    "loadavg",
    "meminfo",
    "stat",
    "swaps",
    "uptime",
)


def _lxcfs_mount_args() -> List[str]:
    """Bind lxcfs procfs views into the session when the host opts in.

    ``AXGT_HOST_SESSION_LXCFS_DIR`` names the lxcfs mountpoint on the host
    (typically ``/var/lib/lxcfs``); empty/unset disables the mounts. The path
    is a host path used by dockerd, so it need not be visible inside the
    launcher container. When it is visible, missing proc views are skipped so
    a half-started lxcfs cannot break launches.
    """
    root = (os.getenv("AXGT_HOST_SESSION_LXCFS_DIR") or "").strip().rstrip("/")
    if not root:
        return []
    args: List[str] = []
    for name in _LXCFS_PROC_FILES:
        host_path = f"{root}/proc/{name}"
        if os.path.isdir(root) and not os.path.exists(host_path):
            logger.warning("launcher: lxcfs view missing, skipping %s", host_path)
            continue
        args.extend(["-v", f"{host_path}:/proc/{name}:ro"])
    return args


def _default_command_tokens() -> List[str]:
    raw = (os.getenv("AXGT_HOST_SESSION_CONTAINER_COMMAND") or "").strip()
    if not raw:
        return []
    return shlex.split(raw)


def _extra_args_tokens() -> List[str]:
    raw = (os.getenv("AXGT_HOST_SESSION_CONTAINER_EXTRA_ARGS") or "").strip()
    if not raw:
        return []
    tokens = strip_conflicting_gpu_run_flags(shlex.split(raw))
    safe = strip_unsafe_session_run_flags(tokens)
    if len(safe) != len(tokens):
        logger.warning(
            "Ignored session-container extra args that could bypass launcher isolation"
        )
    return safe


def _enumerate_image_name() -> str:
    """Image that includes `nvidia-smi` on PATH; reuse session desktop image by default."""
    for key in ("AXGT_LAUNCHER_GPU_ENUMERATE_IMAGE", "AXGT_HOST_SESSION_CONTAINER_IMAGE"):
        img = (os.getenv(key) or "").strip()
        if img:
            return img
    return ""


def _parse_nvidia_index_csv(text: str) -> List[int]:
    ids: List[int] = []
    for line in (text or "").splitlines():
        part = line.strip().split(",")[0].strip()
        if not part:
            continue
        try:
            ids.append(int(float(part)))
        except ValueError:
            continue
    return sorted(set(ids))


def _shm_size_for_run() -> Optional[str]:
    """
    Docker default /dev/shm is tiny; GLX and many GPU apps need more (matches main axonos shm_size).
    Unset env -> 32g. Explicit empty string -> omit --shm-size (not recommended).
    """
    key = "AXGT_HOST_SESSION_CONTAINER_SHM_SIZE"
    if key not in os.environ:
        return "32g"
    raw = (os.getenv(key) or "").strip()
    return raw or None


def _isolated_networks_enabled() -> bool:
    raw = (os.getenv("AXGT_HOST_SESSION_NETWORK_ISOLATION") or "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _isolated_session_network_name(session_id: int) -> str:
    """Deterministic private network name, independent of current mode."""
    return f"axgt-session-net-{int(session_id)}"


def _session_network_name(session_id: int) -> str:
    if _isolated_networks_enabled():
        return _isolated_session_network_name(session_id)
    return (os.getenv("AXGT_HOST_SESSION_CONTAINER_NETWORK") or "").strip()


def _central_gate_container() -> str:
    raw = (os.getenv("AXGT_HOST_CENTRAL_GATE_CONTAINER") or "axonos").strip()
    return raw if raw and all(c.isalnum() or c in "-_." for c in raw) else "axonos"


def _central_gate_network_alias() -> str:
    """Collision-proof DNS name used only inside isolated tenant networks."""
    return "axonos-gate"


def _inspect_central_gate_container_id() -> Tuple[str, Optional[str], str]:
    ok, output = _run_cmd(
        ["docker", "inspect", "--format", "{{.Id}}", _central_gate_container()]
    )
    if not ok:
        if _docker_object_is_absent(output):
            return "absent", None, ""
        return "error", None, output or "could not inspect central gate container"
    container_id = output.strip()
    if not container_id:
        return "error", None, "central gate inspection omitted its id"
    return "present", container_id[:64], ""


def _env_passthrough_names() -> List[str]:
    raw = (os.getenv("AXGT_HOST_SESSION_ENV_PASSTHROUGH") or "").strip()
    if not raw:
        return []
    requested = [tok.strip() for tok in raw.split(",") if tok.strip()]
    rejected = sorted(
        {
            name
            for name in requested
            if name in _FORBIDDEN_SESSION_ENV_NAMES
            or name not in _ALLOWED_SESSION_PASSTHROUGH_NAMES
        }
    )
    if rejected:
        logger.warning(
            "Refusing non-media/control-plane env passthrough to tenant sessions: %s",
            ", ".join(rejected),
        )
    return [
        name
        for name in requested
        if name in _ALLOWED_SESSION_PASSTHROUGH_NAMES
        and name not in _FORBIDDEN_SESSION_ENV_NAMES
    ]


# Per-session port scheme — must match axonos_gate/session_launcher.py and
# session_manager._ssh_port_for_session so the gate-advertised connect-string
# matches the port actually published here.
_WEBRTC_BASE_PORT = 40000
_WEBRTC_BLOCK_SIZE = 10
_SSH_BASE_PORT = 42000
_MAX_SESSIONS = 50


def _webrtc_port_range(session_id: int) -> str:
    start_port = _WEBRTC_BASE_PORT + (session_id % _MAX_SESSIONS) * _WEBRTC_BLOCK_SIZE
    end_port = start_port + _WEBRTC_BLOCK_SIZE - 1
    return f"{start_port}-{end_port}"


def _ssh_port(session_id: int) -> int:
    return _SSH_BASE_PORT + (session_id % _MAX_SESSIONS)


def _coerce_ssh_port(raw: object) -> Optional[int]:
    """Gate-allocated host SSH port from the launch payload, else None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return None
    return port if 1024 < port < 65536 else None


def _publish_args_for_session(
    session_id: int, ssh_enabled: bool, ssh_port: Optional[int] = None
) -> List[str]:
    if ssh_enabled:
        port = ssh_port if ssh_port else _ssh_port(session_id)
        return ["-p", f"{port}:22/tcp"]
    port_range = _webrtc_port_range(session_id)
    return ["-p", f"{port_range}:{port_range}/udp"]


def _mode_env_args(session_id: int, ssh_enabled: bool, ssh_pubkey: str) -> List[str]:
    """Runtime-selecting env: headless SSH shell vs. WebRTC desktop."""
    if ssh_enabled:
        args = [
            "-e", "AXGT_DESKTOP_ENABLED=false",
            "-e", "WEBRTC_AGENT_ENABLED=false",
            "-e", "AXGT_SSH_ENABLED=true",
        ]
        if ssh_pubkey:
            args.extend(["-e", f"AXGT_SSH_PUBKEY={ssh_pubkey}"])
        return args
    return [
        "-e", "AXGT_DESKTOP_ENABLED=true",
        "-e", "WEBRTC_ENABLED=true",
        "-e", "WEBRTC_AGENT_ENABLED=true",
        "-e", f"WEBRTC_PORT_RANGE={_webrtc_port_range(session_id)}",
    ]


def _run_cmd(cmd: List[str]) -> Tuple[bool, str]:
    env = subprocess_env_for_nested_docker()
    try:
        out = subprocess.check_output(
            cmd,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        ).strip()
        return True, out
    except subprocess.CalledProcessError as exc:
        return False, (exc.output or "").strip() or str(exc)
    except Exception as exc:
        return False, str(exc)


def _session_network_label_value(session_id: int) -> str:
    return f"true|{int(session_id)}"


def _docker_object_is_absent(output: str) -> bool:
    message = str(output or "").strip().lower()
    return any(
        marker in message
        for marker in (
            "no such object",
            "no such container",
            "no such network",
        )
    )


def _docker_network_is_absent(output: str, network: str) -> bool:
    message = str(output or "").strip().lower()
    expected = str(network or "").strip().lower()
    return _docker_object_is_absent(output) or (
        bool(expected) and f"network {expected} not found" in message
    )


def _inspect_session_network_contract(
    session_id: int,
) -> Tuple[str, Dict[str, str], str]:
    """Return ``owned``/``absent``/``unmanaged``/``error`` plus endpoints."""
    network = _isolated_session_network_name(session_id)
    ok, output = _run_cmd(
        [
            "docker",
            "network",
            "inspect",
            "--format",
            '{{ index .Labels "com.axonos.session-network" }}|'
            '{{ index .Labels "com.axonos.session-id" }}|{{json .Containers}}',
            network,
        ]
    )
    if not ok:
        if _docker_network_is_absent(output, network):
            return "absent", {}, ""
        return "error", {}, output or "could not inspect session network"
    parts = output.strip().split("|", 2)
    if len(parts) != 3:
        return "error", {}, "malformed session network inspection"
    if f"{parts[0].strip().lower()}|{parts[1].strip()}" != _session_network_label_value(
        session_id
    ):
        return "unmanaged", {}, "refusing unmanaged or mismatched session network"
    try:
        containers = json.loads(parts[2])
    except (TypeError, json.JSONDecodeError):
        return "error", {}, "malformed session network endpoint inspection"
    if not isinstance(containers, dict):
        return "error", {}, "malformed session network endpoint inspection"
    endpoints: Dict[str, str] = {}
    for raw_id, value in containers.items():
        container_id = str(raw_id or "").strip()
        name = (
            str(value.get("Name") or "").strip()
            if isinstance(value, dict)
            else ""
        )
        if not container_id or not name or name in endpoints:
            return "error", {}, "malformed session network endpoint inspection"
        endpoints[name] = container_id
    return "owned", endpoints, ""


def _validate_session_network_endpoints(
    session_id: int,
    endpoints: Dict[str, str],
    *,
    allow_tenant: bool,
    expected_tenant_id: Optional[str],
) -> Tuple[bool, str]:
    allowed = {_central_gate_container()}
    if allow_tenant:
        allowed.add(_container_name(session_id))
    unexpected = set(endpoints) - allowed
    if unexpected:
        return (
            False,
            "refusing session network with unexpected endpoint(s): "
            + ", ".join(sorted(unexpected)),
        )
    if allow_tenant:
        tenant_name = _container_name(session_id)
        actual_tenant_id = endpoints.get(tenant_name)
        expected_id = str(expected_tenant_id or "").strip()
        if actual_tenant_id and (
            not expected_id
            or not secrets.compare_digest(actual_tenant_id, expected_id)
        ):
            return False, "session network tenant endpoint identity mismatch"
    return True, ""


def _ensure_session_network(
    session_id: int,
    *,
    allow_tenant: bool = False,
    expected_tenant_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """Create a tenant-isolated bridge and enforce its endpoint allowlist."""
    if not _isolated_networks_enabled():
        return True, ""
    network = _isolated_session_network_name(session_id)
    state, endpoints, error = _inspect_session_network_contract(session_id)
    if state == "error":
        return False, error
    if state == "unmanaged":
        return False, error
    if state == "owned":
        valid, endpoint_error = _validate_session_network_endpoints(
            session_id,
            endpoints,
            allow_tenant=allow_tenant,
            expected_tenant_id=expected_tenant_id,
        )
        if not valid:
            return False, endpoint_error
    else:
        ok, out = _run_cmd(
            [
                "docker",
                "network",
                "create",
                "--driver",
                "bridge",
                "--label",
                "com.axonos.session-network=true",
                "--label",
                f"com.axonos.session-id={int(session_id)}",
                network,
            ]
        )
        if not ok:
            return False, out or "could not create isolated session network"

    ok, out = _run_cmd(
        [
            "docker",
            "network",
            "connect",
            "--alias",
            _central_gate_network_alias(),
            network,
            _central_gate_container(),
        ]
    )
    if not ok and not any(
        marker in out.lower() for marker in ("already exists", "already connected")
    ):
        return False, out or "could not attach central gate to session network"

    state, endpoints, error = _inspect_session_network_contract(session_id)
    if state != "owned":
        return False, error or "session network disappeared during setup"
    valid, endpoint_error = _validate_session_network_endpoints(
        session_id,
        endpoints,
        allow_tenant=allow_tenant,
        expected_tenant_id=expected_tenant_id,
    )
    if not valid:
        return False, endpoint_error
    expected_endpoints = {_central_gate_container()}
    if allow_tenant:
        expected_endpoints.add(_container_name(session_id))
    if set(endpoints) != expected_endpoints:
        return False, "session network is missing an expected endpoint"
    return True, ""


def _cleanup_session_network(session_id: int) -> Tuple[bool, str]:
    """Remove the exact owned private network, even after switching modes."""
    state, endpoints, error = _inspect_session_network_contract(session_id)
    if state == "absent":
        return True, ""
    if state != "owned":
        return False, error or "refusing to clean an unowned session network"
    allowed = {_central_gate_container()}
    unexpected = set(endpoints) - allowed
    central_name = _central_gate_container()
    network = _isolated_session_network_name(session_id)
    central_endpoint_id = endpoints.get(central_name)
    if central_endpoint_id:
        central_state, central_id, central_error = _inspect_central_gate_container_id()
        if (
            central_state != "present"
            or not central_id
            or not secrets.compare_digest(central_endpoint_id, central_id)
        ):
            return False, central_error or "session network central endpoint identity mismatch"
        ok, output = _run_cmd(
            ["docker", "network", "disconnect", "-f", network, central_name]
        )
        if not ok and not _docker_object_is_absent(output) and "not connected" not in output.lower():
            return False, output or "could not disconnect central gate from session network"
    if unexpected:
        return (
            False,
            "refusing cleanup of session network with unexpected endpoint(s): "
            + ", ".join(sorted(unexpected)),
        )
    ok, output = _run_cmd(["docker", "network", "rm", network])
    if ok or _docker_network_is_absent(output, network):
        return True, ""
    return False, output or "could not remove session network"


def _managed_container_id(
    session_id: int,
    *,
    require_running: bool,
) -> Optional[str]:
    """Return the ID only for our exactly labeled deterministic container."""
    state, container_id, _error = _inspect_managed_container_ownership(session_id)
    if state not in ("owned_running", "owned_stopped"):
        return None
    if require_running and state != "owned_running":
        return None
    return container_id


def _inspect_managed_container_ownership(
    session_id: int,
) -> Tuple[str, Optional[str], str]:
    """Classify ownership without conflating Docker errors with absence."""
    name = _container_name(session_id)
    ok, output = _run_cmd(
        [
            "docker",
            "inspect",
            "--format",
            '{{.State.Running}}|{{index .Config.Labels "com.axonos.session-container"}}|'
            '{{index .Config.Labels "com.axonos.session-id"}}|'
            '{{index .Config.Labels "com.axonos.session-config-sha256"}}|{{.Id}}',
            name,
        ]
    )
    if not ok:
        if _docker_object_is_absent(output):
            return "absent", None, ""
        return "error", None, output or "could not inspect session container"
    parts = output.strip().split("|", 4)
    if len(parts) != 5:
        return "error", None, "malformed session container inspection"
    running = parts[0].strip().lower()
    config_digest = parts[3].strip()
    container_id = parts[4].strip()
    if not container_id:
        return "error", None, "session container inspection omitted its id"
    container_id = container_id[:64]
    valid_digest = len(config_digest) == 64 and all(
        character in "0123456789abcdef" for character in config_digest
    )
    if (
        parts[1].strip().lower() != "true"
        or parts[2].strip() != str(int(session_id))
        or not valid_digest
    ):
        return "unmanaged", container_id, "refusing unowned same-name session container"
    if running == "true":
        return "owned_running", container_id, ""
    if running == "false":
        return "owned_stopped", container_id, ""
    return "error", container_id, "invalid session container running state"


def _managed_running_container_id(session_id: int) -> Optional[str]:
    return _managed_container_id(session_id, require_running=True)


def _runtime_contract_for_payload(payload: Dict[str, object]) -> Tuple[str, str]:
    network = _session_network_name(int(payload.get("session_id")))
    requested_template = normalize_session_template(payload.get("requested_template"))
    digest = session_runtime_config_digest(
        session_id=int(payload.get("session_id")),
        wallet=str(payload.get("wallet_address") or ""),
        profile=str(payload.get("requested_profile") or "small"),
        gpu_ids=[int(value) for value in (payload.get("assigned_gpu_ids") or [])],
        files_key=str(payload.get("files_key") or ""),
        ssh_enabled=bool(payload.get("ssh_enabled")),
        network_name=network,
        image_name=_image_name(),
        requested_template=requested_template or "",
        ssh_pubkey=str(payload.get("ssh_pubkey") or ""),
        ephemeral_storage=_ephemeral_storage_for_payload(payload),
    )
    return digest, network


def _managed_container_runtime_matches(
    session_id: int,
    expected_digest: str,
    expected_network: str,
) -> bool:
    """Compatibility wrapper around the atomic launch-contract inspection."""
    state, _container_id, _error = _inspect_managed_container_contract(
        session_id,
        expected_digest,
        expected_network,
    )
    return state == "match_running"


def _inspect_managed_container_contract(
    session_id: int,
    expected_digest: str,
    expected_network: str,
) -> Tuple[str, Optional[str], str]:
    """Atomically classify a deterministic tenant container.

    Docker/JSON uncertainty is deliberately distinct from absence and a
    definite owned-contract mismatch. Only the latter two states authorize a
    replacement; an inspection error or unowned same-name container is never
    mutated.
    """
    ok, output = _run_cmd(
        [
            "docker",
            "inspect",
            "--format",
            '{{.State.Running}}|{{index .Config.Labels "com.axonos.session-container"}}|'
            '{{index .Config.Labels "com.axonos.session-id"}}|'
            '{{index .Config.Labels "com.axonos.session-config-sha256"}}|'
            '{{json .NetworkSettings.Networks}}|{{.Id}}',
            _container_name(session_id),
        ]
    )
    if not ok:
        if _docker_object_is_absent(output):
            return "absent", None, ""
        return "error", None, output or "could not inspect session container"
    parts = output.split("|", 5)
    if len(parts) != 6:
        return "error", None, "malformed session container inspection"
    running, managed, labeled_id, digest, networks_json, container_id = (
        part.strip() for part in parts
    )
    container_id = container_id[:64]
    if not container_id:
        return "error", None, "session container inspection omitted its id"
    if managed.lower() != "true" or labeled_id != str(int(session_id)):
        return "unmanaged", container_id, "refusing unowned same-name session container"
    if running.lower() not in ("true", "false"):
        return "error", container_id, "invalid session container running state"
    try:
        networks = json.loads(networks_json)
    except (TypeError, json.JSONDecodeError):
        return "error", container_id, "malformed session container network inspection"
    if not isinstance(networks, dict):
        return "error", container_id, "malformed session container network inspection"
    runtime_matches = secrets.compare_digest(digest, expected_digest) and set(
        networks
    ) == {expected_network}
    if not runtime_matches:
        return "mismatch", container_id, "session container runtime contract mismatch"
    if running.lower() == "true":
        return "match_running", container_id, ""
    return "match_stopped", container_id, ""


def _inspect_managed_allocation(
    session_id: int,
    expected_key_digest: str,
    expected_network: str,
) -> Tuple[str, Optional[str], str]:
    """Atomically prove that a runtime belongs to one DB reservation."""
    ok, output = _run_cmd(
        [
            "docker",
            "inspect",
            "--format",
            '{{.State.Running}}|{{index .Config.Labels "com.axonos.session-container"}}|'
            '{{index .Config.Labels "com.axonos.session-id"}}|'
            '{{index .Config.Labels "com.axonos.session-config-sha256"}}|'
            f'{{{{index .Config.Labels "{_ALLOCATION_KEY_LABEL}"}}}}|'
            '{{json .NetworkSettings.Networks}}|{{.Id}}',
            _container_name(session_id),
        ]
    )
    if not ok:
        if _docker_object_is_absent(output):
            return "absent", None, ""
        return "error", None, output or "could not inspect session container"
    parts = output.split("|", 6)
    if len(parts) != 7:
        return "error", None, "malformed session container inspection"
    running, managed, labeled_id, config_digest, key_digest, networks_json, container_id = (
        part.strip() for part in parts
    )
    container_id = container_id[:64]
    if not container_id:
        return "error", None, "session container inspection omitted its id"
    valid_config_digest = len(config_digest) == 64 and all(
        character in "0123456789abcdef" for character in config_digest
    )
    if (
        managed.lower() != "true"
        or labeled_id != str(int(session_id))
        or not valid_config_digest
    ):
        return "unmanaged", container_id, "refusing unowned same-name session container"
    if running.lower() not in ("true", "false"):
        return "error", container_id, "invalid session container running state"
    try:
        networks = json.loads(networks_json)
    except (TypeError, json.JSONDecodeError):
        return "error", container_id, "malformed session container network inspection"
    if not isinstance(networks, dict):
        return "error", container_id, "malformed session container network inspection"
    if not secrets.compare_digest(key_digest, expected_key_digest) or set(networks) != {
        expected_network
    }:
        return "mismatch", container_id, "session allocation identity mismatch"
    if running.lower() == "true":
        return "match_running", container_id, ""
    return "match_stopped", container_id, ""


def _launch_row_authorized(payload: Dict[str, object]) -> Tuple[bool, str]:
    """Authorize launch input against the exact live scheduler allocation."""
    db_url = (os.getenv("AXGT_CHALLENGE_DB_URL") or "").strip()
    if not db_url:
        return False, "launcher control database is not configured"
    try:
        session_id = int(payload.get("session_id"))
        wallet = str(payload.get("wallet_address") or "").strip().lower()
        requested_gpus = sorted(int(value) for value in (payload.get("assigned_gpu_ids") or []))
        files_key = str(payload.get("files_key") or "").strip()
        ssh_enabled = bool(payload.get("ssh_enabled"))
        requested_profile = str(payload.get("requested_profile") or "small").strip().lower()
        raw_storage_gb = payload.get("requested_storage_gb")
        requested_storage_gb = int(raw_storage_gb) if raw_storage_gb is not None else None
        if requested_storage_gb is not None and (requested_storage_gb < 10 or requested_storage_gb > 500):
            raise ValueError("requested storage is outside supported bounds")
    except (TypeError, ValueError):
        return False, "invalid launch allocation identity"
    conn = None
    try:
        import psycopg2

        conn = psycopg2.connect(
            db_url,
            connect_timeout=_db_connect_timeout_seconds(),
        )
        with conn.cursor() as cur:
            cur.execute(
                """SELECT gpu_ids, files_key, ssh_enabled, requested_profile, requested_storage_gb
                   FROM axgt_sessions
                   WHERE id = %s
                     AND wallet_address = %s
                     AND status = 'active'
                     AND allocation_status IN ('allocating', 'allocated')
                     AND expires_at > %s
                   LIMIT 1""",
                (session_id, wallet, time.time()),
            )
            row = cur.fetchone()
    except Exception as exc:
        logger.warning("Could not authorize session %s launch: %s", session_id, exc)
        return False, "launcher could not authorize allocation"
    finally:
        if conn is not None:
            conn.close()
    if not row:
        return False, "allocation is no longer active"
    try:
        stored_gpus = sorted(
            int(value.strip())
            for value in str(row[0] or "").split(",")
            if value.strip()
        )
    except ValueError:
        return False, "allocation GPU identity is invalid"
    stored_key = row[1] if isinstance(row[1], str) else ""
    try:
        stored_storage_gb = int(row[4])
    except (TypeError, ValueError):
        return False, "allocation storage identity is invalid"
    if requested_storage_gb is None:
        # Older gate versions omitted this field. Keep the database authoritative
        # instead of silently falling back to a potentially divergent 100 GB.
        requested_storage_gb = stored_storage_gb
        payload["requested_storage_gb"] = stored_storage_gb
    if (
        stored_gpus != requested_gpus
        or not stored_key
        or not files_key
        or not secrets.compare_digest(stored_key, files_key)
        or bool(row[2]) != ssh_enabled
        or str(row[3] or "small").strip().lower() != requested_profile
        or stored_storage_gb != requested_storage_gb
    ):
        return False, "launch allocation identity mismatch"
    return True, ""


def _reconcile_session_networks() -> None:
    """Reattach a recreated central gate only to live DB-backed tenants."""
    if not _isolated_networks_enabled():
        return
    unmanaged = _unmanaged_session_container_names()
    if unmanaged is None:
        logger.warning("Skipping network reconciliation: container preflight failed")
        return
    if unmanaged:
        logger.error(
            "Skipping network reconciliation until legacy/unmanaged containers are drained: %s",
            ", ".join(unmanaged),
        )
        return
    ok, output = _run_cmd(
        [
            "docker",
            "network",
            "ls",
            "--filter",
            "label=com.axonos.session-network=true",
            "--format",
            '{{.Name}}\t{{.Label "com.axonos.session-id"}}',
        ]
    )
    if not ok:
        logger.warning("Could not enumerate managed session networks: %s", output)
        return
    managed: List[Tuple[str, int]] = []
    for line in output.splitlines():
        parts = line.strip().split("\t", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            continue
        session_id = int(parts[1])
        network = parts[0]
        if session_id <= 0 or network != _session_network_name(session_id):
            continue
        managed.append((network, session_id))
    if not managed:
        return

    db_url = (os.getenv("AXGT_CHALLENGE_DB_URL") or "").strip()
    if not db_url:
        logger.warning("Cannot reconcile session networks without the control database")
        return
    conn = None
    try:
        import psycopg2

        conn = psycopg2.connect(
            db_url,
            connect_timeout=_db_connect_timeout_seconds(),
        )
        now = time.time()
        credit_grace_cutoff = now - _credit_grace_max_seconds()
        grace_seconds = _session_grace_seconds()
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id FROM axgt_sessions
                   WHERE allocation_status IN ('allocating', 'allocated')
                     AND (
                         (
                             status = 'active'
                             AND expires_at > %s
                             AND (
                                 hard_expires_at IS NULL
                                 OR hard_expires_at + %s > %s
                             )
                         )
                         OR (
                             status IN ('credit_grace', 'paused')
                             AND last_heartbeat >= %s
                         )
                     )""",
                (now, grace_seconds, now, credit_grace_cutoff),
            )
            authorized_ids = {int(row[0]) for row in (cur.fetchall() or [])}
    except Exception as exc:
        logger.warning("Could not authorize managed session networks: %s", exc)
        return
    finally:
        if conn is not None:
            conn.close()

    for network, session_id in managed:
        with _session_operation_lock(session_id):
            if session_id not in authorized_ids:
                # Do not re-expose a tenant whose row has ended. Cleanup is label-
                # guarded and leaves unrelated same-named networks untouched.
                cleanup_ok, cleanup_error = _cleanup_session_network(session_id)
                if not cleanup_ok:
                    logger.warning(
                        "Could not clean unauthorized session network %s: %s",
                        network,
                        cleanup_error,
                    )
                continue
            ownership_state, tenant_id, ownership_error = (
                _inspect_managed_container_ownership(session_id)
            )
            if ownership_state == "error" or (
                ownership_state == "owned_running" and not tenant_id
            ):
                # Inspection uncertainty is not authority to detach a
                # potentially valid live session. Leave it unchanged and retry.
                logger.warning(
                    "Tenant endpoint inspection uncertain on %s: %s",
                    network,
                    ownership_error or "missing container identity",
                )
                continue
            if ownership_state != "owned_running" or not tenant_id:
                logger.warning(
                    "Could not authorize tenant endpoint on %s: %s",
                    network,
                    ownership_error or ownership_state,
                )
                # Revoke the exactly verified central endpoint even when a
                # partial/legacy upgrade left an untrusted same-named tenant on
                # this labeled bridge. Cleanup deliberately leaves that unknown
                # endpoint and its network untouched after central detachment.
                cleanup_ok, cleanup_error = _cleanup_session_network(session_id)
                if not cleanup_ok:
                    logger.warning(
                        "Could not revoke central endpoint from %s: %s",
                        network,
                        cleanup_error,
                    )
                continue
            attached, attach_output = _ensure_session_network(
                session_id,
                allow_tenant=True,
                expected_tenant_id=tenant_id,
            )
            if not attached:
                logger.warning(
                    "Could not validate/reattach central gate to %s: %s",
                    network,
                    attach_output,
                )


def _reconcile_session_networks_loop() -> None:
    # The launcher becomes healthy before Compose creates the central gate, so
    # retry throughout the process lifetime rather than relying on one startup
    # attempt. This also repairs endpoints after a central-container redeploy.
    time.sleep(3)
    while True:
        try:
            _reconcile_session_networks()
        except Exception as exc:
            logger.warning("Session-network reconciliation failed: %s", exc)
        raw = (os.getenv("AXGT_SESSION_NETWORK_RECONCILE_SECONDS") or "10").strip()
        try:
            interval = max(5, int(raw))
        except ValueError:
            interval = 10
        time.sleep(interval)


def _build_launch_cmd(payload: Dict[str, object]) -> Tuple[Optional[List[str]], Optional[str]]:
    # This helper is called directly in tests and operational tooling as well as
    # from /launch, so it enforces the template contract independently.  Work on
    # a copy so callers do not observe normalization as a side effect.
    payload = dict(payload)
    try:
        payload["requested_template"] = (
            normalize_session_template(payload.get("requested_template")) or ""
        )
    except (TypeError, ValueError) as exc:
        return None, str(exc)
    image = _image_name()
    if not image:
        return None, "AXGT_HOST_SESSION_CONTAINER_IMAGE is required"

    session_id = int(payload.get("session_id"))
    wallet = str(payload.get("wallet_address") or "").strip().lower()
    profile = str(payload.get("requested_profile") or "small").strip().lower()
    assigned_gpu_ids = payload.get("assigned_gpu_ids") or []

    if not wallet:
        return None, "wallet_address is required"
    if not isinstance(assigned_gpu_ids, list) or not assigned_gpu_ids:
        return None, "assigned_gpu_ids must be a non-empty list"
    try:
        gpu_ids = [int(v) for v in assigned_gpu_ids]
    except (TypeError, ValueError):
        return None, "assigned_gpu_ids must contain integers"

    gpu_spec = ",".join(str(i) for i in gpu_ids)
    name = _container_name(session_id)
    runtime_digest, _runtime_network = _runtime_contract_for_payload(payload)

    ssh_enabled = bool(payload.get("ssh_enabled"))
    ssh_pubkey = str(payload.get("ssh_pubkey") or "").strip()
    webrtc_agent_token = str(payload.get("webrtc_agent_token") or "").strip()
    if not ssh_enabled and not webrtc_agent_token:
        return None, "webrtc_agent_token is required for a desktop session"

    cmd: List[str] = [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--label",
        "com.axonos.session-container=true",
        "--label",
        f"com.axonos.session-id={session_id}",
        "--label",
        f"com.axonos.session-config-sha256={runtime_digest}",
        "--label",
        f"{_ALLOCATION_KEY_LABEL}={_allocation_key_digest(str(payload.get('files_key') or ''))}",
        "--cap-drop",
        "NET_RAW",
    ]
    cmd.extend(_publish_args_for_session(
        session_id, ssh_enabled, _coerce_ssh_port(payload.get("ssh_port"))
    ))
    if _persistent_storage_enabled() and not _ephemeral_storage_for_payload(payload):
        safe_wallet = "".join(c for c in wallet if c.isalnum() or c in ("-", "_")).lower()
        volume_name = f"{_persistent_storage_volume_prefix()}{safe_wallet}"
        mount_path = _persistent_storage_mount_path()
        raw_storage_gb = payload.get("requested_storage_gb")
        requested_storage_gb = 100
        if raw_storage_gb is not None:
            try:
                requested_storage_gb = max(10, min(500, int(raw_storage_gb)))
            except (TypeError, ValueError):
                requested_storage_gb = 100
        ok_vol, vol_err = _ensure_persistent_storage_volume(
            volume_name,
            requested_storage_gb,
            wallet,
        )
        if not ok_vol:
            return None, f"Failed to provision user storage volume: {vol_err}"
        cmd.extend(["-v", f"{volume_name}:{mount_path}"])

    shm = _shm_size_for_run()
    if shm:
        cmd.extend(["--shm-size", shm])
    cmd.extend(_lxcfs_mount_args())
    cmd.extend(
        [
            "--gpus",
            docker_run_gpus_device_value(gpu_ids),
            "-e",
            f"AXGT_SESSION_ID={session_id}",
            "-e",
            f"AXGT_WALLET_ADDRESS={wallet}",
            "-e",
            f"AXGT_REQUESTED_PROFILE={profile}",
            "-e",
            f"AXGT_ASSIGNED_GPU_IDS={gpu_spec}",
            "-e",
            "WEBRTC_GATE_INTERNAL_URL=http://axonos-gate:8890",
            "-e",
            "AXGT_GATE_HEARTBEAT_URL=http://axonos-gate:8889",
        ]
    )
    cmd.extend(_mode_env_args(session_id, ssh_enabled, ssh_pubkey))
    heartbeat_interval = (
        os.getenv("AXGT_HEARTBEAT_INTERVAL_SECONDS") or ""
    ).strip()
    if heartbeat_interval:
        cmd.extend([
            "-e",
            f"AXGT_HEARTBEAT_INTERVAL_SECONDS={heartbeat_interval}",
        ])

    requested_template = str(payload.get("requested_template") or "")
    if requested_template:
        cmd.extend(["-e", f"AXONOS_SELECTED_TEMPLATE={requested_template}"])

    files_key = str(payload.get("files_key") or "").strip()
    if files_key:
        cmd.extend(["-e", f"AXGT_SESSION_FILES_KEY={files_key}"])

    if webrtc_agent_token:
        cmd.extend(["-e", f"AXGT_WEBRTC_AGENT_TOKEN={webrtc_agent_token}"])

    for env_name in _env_passthrough_names():
        if env_name in (
            "AXGT_DESKTOP_ENABLED",
            "WEBRTC_AGENT_ENABLED",
            "WEBRTC_ENABLED",
        ):
            continue
        env_value = os.getenv(env_name)
        if env_value is not None:
            cmd.extend(["-e", f"{env_name}={env_value}"])

    cmd.extend(session_container_ompi_mca_env_flags())

    network = _session_network_name(session_id)
    if network:
        cmd.extend(["--network", network])

    cmd.extend(_extra_args_tokens())
    cmd.append(image)
    cmd.extend(_default_command_tokens())
    return cmd, None


def _unmanaged_session_container_names() -> Optional[List[str]]:
    """Find pre-boundary session containers that must be drained, never adopted."""
    ok, output = _run_cmd(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            "name=axgt-session-",
            "--format",
            '{{.Names}}|{{.Label "com.axonos.session-container"}}|'
            '{{.Label "com.axonos.session-id"}}|'
            '{{.Label "com.axonos.session-config-sha256"}}',
        ]
    )
    if not ok:
        return None
    unmanaged: List[str] = []
    for line in output.splitlines():
        parts = line.strip().split("|", 3)
        if len(parts) != 4:
            continue
        name, managed, labeled_id, config_digest = (
            part.strip() for part in parts
        )
        prefix = "axgt-session-"
        suffix = name[len(prefix) :] if name.startswith(prefix) else ""
        if not suffix.isdigit():
            continue
        valid_digest = len(config_digest) == 64 and all(
            char in "0123456789abcdef" for char in config_digest
        )
        if (
            managed.lower() != "true"
            or labeled_id != suffix
            or not valid_digest
        ):
            unmanaged.append(name)
    return sorted(set(unmanaged))


def _configuration_errors() -> List[str]:
    errors: List[str] = []
    try:
        _storage_billing_from()
    except ValueError as exc:
        errors.append(str(exc))
    if not _image_name():
        errors.append("AXGT_HOST_SESSION_CONTAINER_IMAGE is required")
    if not _isolated_networks_enabled() and not (
        os.getenv("AXGT_HOST_SESSION_CONTAINER_NETWORK") or ""
    ).strip():
        errors.append(
            "AXGT_HOST_SESSION_CONTAINER_NETWORK is required when session "
            "network isolation is disabled"
        )
    if not (os.getenv("AXGT_CHALLENGE_DB_URL") or "").strip():
        errors.append(
            "AXGT_CHALLENGE_DB_URL is required for launch authorization"
        )
    unmanaged = _unmanaged_session_container_names()
    if unmanaged is None:
        errors.append("Docker session-container preflight failed")
    elif unmanaged:
        errors.append(
            "Drain and remove legacy unlabeled session containers before upgrade: "
            + ", ".join(unmanaged)
        )
    return errors


@app.post("/intelligence/storage")
def intelligence_storage():
    # This route mounts a wallet home. Local unauthenticated launcher mode
    # is suitable for disposable sessions only.
    if (os.getenv("AXGT_SESSION_LAUNCHER_TOKEN") or "").strip() in ("", "change-me-launcher-token"):
        return jsonify(error="Wallet storage authentication is unavailable."), 503
    auth_error = _require_token()
    if auth_error:
        return auth_error
    if request.content_length is None or request.content_length > 8 * 1024 * 1024:
        return jsonify(error="Invalid storage request size."), 413
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"wallet", "operation", "data"}:
        return jsonify(error="Invalid wallet storage request."), 400
    try:
        from . import intelligence_volume
    except ImportError:
        import intelligence_volume
    wallet = body["wallet"]
    if not isinstance(wallet, str) or not intelligence_volume.WALLET.fullmatch(wallet):
        return jsonify(error="Invalid wallet storage request."), 400
    prefix = _persistent_storage_volume_prefix()
    lock = _volume_lock(prefix + wallet)
    if not lock.acquire(timeout=4):
        return jsonify(error="Wallet storage is busy. Try again shortly."), 503
    try:
        payload, status = intelligence_volume.run(
            wallet, body["operation"], body["data"], prefix,
            _persistent_storage_enabled(), _image_name(),
        )
        return jsonify(payload), status
    finally:
        lock.release()


@app.route("/healthz", methods=["GET"])
def healthz():
    errors = _configuration_errors()
    if errors:
        return jsonify({"ok": False, "errors": errors}), 503
    return jsonify({"ok": True})


@app.route("/enumerate-gpus", methods=["GET"])
def enumerate_gpus():
    """Run a one-shot privileged container so the gate (GPU-less) can size the host pool."""
    auth_err = _require_token()
    if auth_err:
        return auth_err
    image = _enumerate_image_name()
    if not image:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Set AXGT_HOST_SESSION_CONTAINER_IMAGE or AXGT_LAUNCHER_GPU_ENUMERATE_IMAGE",
                }
            ),
            503,
        )
    cmd = [
        "docker",
        "run",
        "--rm",
        "--gpus",
        "all",
        "--entrypoint",
        "nvidia-smi",
        image,
        "--query-gpu=index",
        "--format=csv,noheader,nounits",
    ]
    ok, out = _run_cmd(cmd)
    if not ok:
        logger.warning("launcher: enumerate-gpus failed: %s", out[:800] if out else "")
        return jsonify({"ok": False, "error": out or "docker run enumerate failed"}), 500
    indices = _parse_nvidia_index_csv(out)
    if not indices:
        return jsonify({"ok": False, "error": "nvidia-smi returned no GPUs", "raw": out}), 500
    logger.info("launcher: enumerated %d GPU(s): %s", len(indices), indices)
    return jsonify({"ok": True, "indices": indices})


@app.route("/launch", methods=["POST"])
def launch():
    auth_err = _require_token()
    if auth_err:
        return auth_err
    configuration_errors = _configuration_errors()
    if configuration_errors:
        return jsonify({"ok": False, "errors": configuration_errors}), 503
    payload = request.get_json(silent=True) or {}
    required = ("session_id", "wallet_address", "assigned_gpu_ids")
    missing = [k for k in required if k not in payload]
    if missing:
        return jsonify({"ok": False, "error": f"missing required fields: {', '.join(missing)}"}), 400

    # Validate before contract inspection.  An invalid value must never change
    # the expected digest and cause a healthy managed container to be removed as
    # a supposed runtime mismatch.
    try:
        requested_template = normalize_session_template(payload.get("requested_template"))
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    payload = dict(payload)
    payload["requested_template"] = requested_template or ""

    try:
        session_id = int(payload.get("session_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "session_id must be an integer"}), 400
    if session_id <= 0:
        return jsonify({"ok": False, "error": "session_id must be positive"}), 400
    name = _container_name(session_id)
    with _session_operation_lock(session_id):
        authorized, authorization_error = _launch_row_authorized(payload)
        if not authorized:
            return jsonify({"ok": False, "error": authorization_error}), 409
        runtime_digest, runtime_network = _runtime_contract_for_payload(payload)

        contract_state, existing_id, contract_error = _inspect_managed_container_contract(
            session_id,
            runtime_digest,
            runtime_network,
        )
        if contract_state == "error":
            logger.warning("launcher: container inspection failed for %s: %s", name, contract_error)
            return jsonify({"ok": False, "error": "could not inspect session container"}), 503
        if contract_state == "unmanaged":
            return jsonify({"ok": False, "error": contract_error}), 409
        if contract_state == "match_running" and existing_id:
            if not _isolated_networks_enabled():
                cleanup_ok, cleanup_error = _cleanup_session_network(session_id)
                if not cleanup_ok:
                    logger.warning(
                        "launcher: stale private network cleanup failed for %s: %s",
                        name,
                        cleanup_error,
                    )
                    return jsonify({"ok": False, "error": "session network cleanup failed"}), 500
            network_ok, network_error = _ensure_session_network(
                session_id,
                allow_tenant=True,
                expected_tenant_id=existing_id,
            )
            if not network_ok:
                logger.warning(
                    "launcher: existing %s network repair failed: %s",
                    name,
                    network_error,
                )
                return jsonify({"ok": False, "error": "isolated session network setup failed"}), 500
            logger.info("launcher: reusing active %s -> %s", name, existing_id[:12])
            return jsonify(
                {
                    "ok": True,
                    "container_id": existing_id,
                    "container_name": name,
                    "reused": True,
                }
            )

        if contract_state in ("match_stopped", "mismatch") and existing_id:
            remove_result = subprocess.run(
                ["docker", "rm", "-f", existing_id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if remove_result.returncode != 0:
                return jsonify(
                    {
                        "ok": False,
                        "error": "could not remove stale managed session container",
                    }
                ), 500
        try:
            cmd, build_err = _build_launch_cmd(payload)
        except ValueError as exc:
            return jsonify({"ok": False, "error": f"invalid launcher arguments: {exc}"}), 400
        if build_err:
            return jsonify({"ok": False, "error": build_err}), 400
        cleanup_ok, cleanup_error = _cleanup_session_network(session_id)
        if not cleanup_ok:
            logger.warning(
                "launcher: isolated network cleanup failed for %s: %s",
                name,
                cleanup_error,
            )
            return jsonify({"ok": False, "error": "session network cleanup failed"}), 500
        network_ok, network_error = _ensure_session_network(
            session_id,
            allow_tenant=False,
        )
        if not network_ok:
            logger.warning("launcher: isolated network setup failed for %s: %s", name, network_error)
            return jsonify({"ok": False, "error": "isolated session network setup failed"}), 500

        ok, out = _run_cmd(cmd)
        if not ok:
            logger.warning("launcher: launch failed for %s: %s", name, out)
            retry_state, retry_id, retry_error = _inspect_managed_container_contract(
                session_id,
                runtime_digest,
                runtime_network,
            )
            if retry_state == "match_running" and retry_id:
                network_ok, network_error = _ensure_session_network(
                    session_id,
                    allow_tenant=True,
                    expected_tenant_id=retry_id,
                )
                if not network_ok:
                    logger.warning(
                        "launcher: raced %s network validation failed: %s",
                        name,
                        network_error,
                    )
                    return jsonify({"ok": False, "error": "isolated session network setup failed"}), 500
                return jsonify(
                    {
                        "ok": True,
                        "container_id": retry_id,
                        "container_name": name,
                        "reused": True,
                    }
                )
            if retry_state in ("error", "unmanaged"):
                logger.warning(
                    "launcher: post-failure inspection for %s was inconclusive: %s",
                    name,
                    retry_error,
                )
            return jsonify({"ok": False, "error": out}), 500

        container_id = (out.splitlines()[-1] if out else "").strip()[:64] or name
        logger.info("launcher: started %s -> %s", name, container_id[:12])
        return jsonify({"ok": True, "container_id": container_id, "container_name": name})


@app.route("/inspect-allocation", methods=["POST"])
def inspect_allocation():
    """Classify one reserved runtime without mutating Docker or PostgreSQL."""
    # Unlike the mutation endpoints' explicit local-development compatibility,
    # recovery evidence must always come from an authenticated inspector.  With
    # no shared secret configured the gate keeps the reservation fail-safe.
    if not (os.getenv("AXGT_SESSION_LAUNCHER_TOKEN") or "").strip():
        return jsonify({"ok": False, "error": "launcher bearer token is required"}), 503
    auth_err = _require_token()
    if auth_err:
        return auth_err
    payload = request.get_json(silent=True) or {}
    try:
        session_id = int(payload.get("session_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "session_id must be an integer"}), 400
    expected_key_digest = str(payload.get("allocation_key_sha256") or "").strip()
    if session_id <= 0:
        return jsonify({"ok": False, "error": "session_id must be positive"}), 400
    if len(expected_key_digest) != 64 or any(
        character not in "0123456789abcdef" for character in expected_key_digest
    ):
        return jsonify({"ok": False, "error": "invalid allocation identity"}), 400
    with _session_operation_lock(session_id):
        state, container_id, inspection_error = _inspect_managed_allocation(
            session_id,
            expected_key_digest,
            _session_network_name(session_id),
        )
    response = {
        "ok": True,
        "state": state,
        "container_id": container_id,
    }
    if inspection_error:
        response["error"] = inspection_error
    return jsonify(response)


@app.route("/stop", methods=["POST"])
def stop():
    auth_err = _require_token()
    if auth_err:
        return auth_err
    payload = request.get_json(silent=True) or {}
    if "session_id" not in payload:
        return jsonify({"ok": False, "error": "session_id is required"}), 400
    try:
        session_id = int(payload.get("session_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "session_id must be an integer"}), 400

    if session_id <= 0:
        return jsonify({"ok": False, "error": "session_id must be positive"}), 400
    with _session_operation_lock(session_id):
        ownership_state, target, ownership_error = _inspect_managed_container_ownership(
            session_id
        )
        if ownership_state == "error":
            return jsonify({"ok": False, "error": ownership_error}), 503
        if ownership_state == "unmanaged":
            return jsonify({"ok": False, "error": ownership_error}), 409
        removed = ownership_state == "absent"
        if target and ownership_state in ("owned_running", "owned_stopped"):
            result = subprocess.run(["docker", "rm", "-f", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            removed = result.returncode == 0
            if not removed:
                return jsonify({"ok": False, "error": "could not remove managed session container"}), 500
        cleanup_ok, cleanup_error = _cleanup_session_network(session_id)
        if not cleanup_ok:
            return jsonify({"ok": False, "error": cleanup_error or "session network cleanup failed"}), 500
    stopped = target if removed else None
    logger.info("launcher: stopped managed session=%s target=%s", session_id, stopped or "absent")
    return jsonify({"ok": True, "stopped": stopped})


@app.route("/list-containers", methods=["GET"])
def list_containers():
    auth_err = _require_token()
    if auth_err:
        return auth_err
    ok, out = _run_cmd([
        "docker", "ps",
        "--filter", "name=axgt-session",
        "--filter", "label=com.axonos.session-container=true",
        "--format", "{{.Names}}\t{{.ID}}\t{{.Status}}\t{{.CreatedAt}}"
    ])
    if not ok:
        return jsonify({"ok": False, "error": out}), 500
    containers = []
    for line in (out or "").strip().split("\n"):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 4:
            containers.append({
                "name": parts[0],
                "short_id": parts[1][:12],
                "status": parts[2],
                "created_at": parts[3],
            })
    return jsonify({"ok": True, "containers": containers})


def _get_volume_size_kb(volume_name: str) -> float:
    start = _storage_billing_from()
    if not _persistent_storage_enabled() or start is None or time.time() < start:
        return 0.0
    cmd = [
        "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
        "--mount", f"type=volume,source={volume_name},target=/volume-data,readonly,volume-nocopy",
        "alpine", "du", "-sk", "/volume-data",
    ]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.PIPE, text=True, timeout=15)
        return int(out.split()[0])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError) as exc:
        logger.warning("Failed to get volume size for %s: %s", volume_name, exc)
        return 0.0


def _volume_created_at_epoch(volume_name: str) -> Optional[float]:
    """Verify the existing local volume before mounting it for measurement."""
    try:
        out = subprocess.check_output(
            ["docker", "volume", "inspect", volume_name],
            stderr=subprocess.PIPE, text=True, timeout=10,
        )
        volume, = json.loads(out)
        if volume["Name"] != volume_name or volume["Driver"] != "local":
            raise ValueError("unexpected volume identity or driver")
        options = volume.get("Options")
        if options:
            # Loop numbers can be reused after a reboot. Never attach a new
            # loop device or measure a different wallet's image during billing.
            directory = os.getenv("AXGT_PERSISTENT_STORAGE_DIR", "/var/lib/docker/axonos_storage")
            image = os.path.join(directory.strip(), volume_name + ".ext4")
            device = options.get("device", "")
            if options.get("type") != "ext4" or not device.startswith("/dev/loop"):
                raise ValueError("unsupported volume options")
            devices = subprocess.check_output(
                [_tool_path("losetup"), "-j", image], stderr=subprocess.PIPE, text=True, timeout=5,
            )
            if device not in {line.partition(":")[0] for line in devices.splitlines()}:
                raise ValueError("loop device does not match the wallet image")
        created = datetime.fromisoformat(volume["CreatedAt"].replace("Z", "+00:00"))
        if created.tzinfo is None:
            raise ValueError("missing volume creation time zone")
        return created.timestamp()
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
        logger.warning("Skipping unverified storage volume %s: %s", volume_name, exc)
        return None


def _sync_storage_exemptions(cur) -> None:
    """Remember transitions independently of Docker availability and wallet debt."""
    # Serialize first-time table creation and list changes across launchers.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('axgt_storage_exemptions'))")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS axgt_storage_exemptions (
            wallet_address TEXT PRIMARY KEY,
            exempt BOOLEAN NOT NULL,
            changed_at DOUBLE PRECISION NOT NULL
        )
    """)
    wallets = sorted(configured_wallets())
    now = time.time()
    # Only wallets that have been exempt need a record. An unchanged list
    # must never advance the billing start, including after a restart.
    cur.execute(
        """INSERT INTO axgt_storage_exemptions (wallet_address, exempt, changed_at)
           SELECT unnest(%s::text[]), TRUE, %s
           ON CONFLICT (wallet_address) DO UPDATE
           SET exempt = TRUE, changed_at = EXCLUDED.changed_at
           WHERE NOT axgt_storage_exemptions.exempt""",
        (wallets, now),
    )
    cur.execute(
        """UPDATE axgt_storage_exemptions SET exempt = FALSE, changed_at = %s
           WHERE exempt AND NOT (wallet_address = ANY(%s::text[]))""",
        (now, wallets),
    )


def _bill_storage_usage(
    cur, wallet: str, size_kb: float, start: float, now: float,
    rate: float, prune_below: Optional[float],
) -> bool:
    """Debit one wallet in its own transaction. Return whether pruning is due."""
    if storage_billing_exempt(wallet):
        return False
    # Measure before locking. Read both balance and billing history under the
    # wallet lock so a top-up, heartbeat or overlapping sweep cannot be lost.
    cur.execute("SELECT pg_advisory_xact_lock_shared(hashtext('axgt_storage_exemptions'))")
    cur.execute(
        """SELECT d.remaining_minutes, e.exempt, e.changed_at
           FROM axgt_deposits d LEFT JOIN axgt_storage_exemptions e
             ON e.wallet_address = lower(d.wallet_address)
           WHERE d.wallet_address = %s FOR UPDATE OF d""",
        (wallet,),
    )
    row = cur.fetchone()
    if row is None or row[1]:
        return False
    if row[2] is not None:
        # The latest removal starts a new period for this wallet only.
        start = max(start, float(row[2]))
        if now - start < 60:
            return False
    remaining = float(row[0])
    if not math.isfinite(size_kb) or size_kb <= 0:
        return False
    if prune_below is not None and remaining < prune_below:
        return True
    if rate <= 0:
        return False

    cur.execute(
        """SELECT MAX(created_at) FROM axgt_ledger
           WHERE wallet_address = %s AND created_by = 'volume_billing_daemon'""",
        (wallet,),
    )
    last_charge = cur.fetchone()[0]
    if last_charge is not None:
        start = max(start, float(last_charge))
    if now - start < 60:
        return False
    elapsed_hours = min((now - start) / 3600.0, 168.0)
    size_gb = size_kb / (1024.0 * 1024.0)
    charge = size_gb * rate * elapsed_hours
    if not math.isfinite(charge) or charge <= 0:
        return False
    remaining -= charge
    cur.execute(
        """UPDATE axgt_deposits
           SET remaining_minutes = %s, consumed_minutes_total = consumed_minutes_total + %s,
               updated_at = %s WHERE wallet_address = %s""",
        (remaining, charge, now, wallet),
    )
    cur.execute(
        """INSERT INTO axgt_ledger
           (wallet_address, event_type, minutes_delta, axgt_delta, balance_after_minutes,
            notes, created_at, created_by)
           VALUES (%s, 'usage_deduction', %s, 0, %s, %s, %s, 'volume_billing_daemon')""",
        (wallet, -charge, remaining, f"Storage charge: {size_gb:.4f} GB x {elapsed_hours:.3f} h", now),
    )
    return prune_below is not None and remaining < prune_below


def _run_volume_cleanup() -> None:
    start = _storage_billing_from()
    if not _persistent_storage_enabled() or start is None or time.time() < start:
        return
    db_url = os.getenv("AXGT_CHALLENGE_DB_URL")
    prefix = _persistent_storage_volume_prefix()
    if not db_url or not prefix:
        logger.warning("Storage sweep requires a database and a nonempty volume prefix")
        return

    try:
        import psycopg2
        rate = float(os.getenv("AXGT_PERSISTENT_STORAGE_GB_HOUR_COST_MINUTES") or "0.05")
        if not math.isfinite(rate) or rate < 0:
            raise ValueError("invalid storage rate")
        prune_below = None
        if _pruning_enabled():
            try:
                threshold = float(os.getenv("AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES", "-1440"))
                if not math.isfinite(threshold) or threshold >= 0:
                    raise ValueError
                prune_below = threshold
            except ValueError:
                logger.error("Invalid storage debt threshold, skipping deletion this sweep")
        conn = psycopg2.connect(db_url, connect_timeout=_db_connect_timeout_seconds())
    except Exception as exc:
        logger.warning("Could not start storage sweep: %s", exc)
        return

    try:
        # Commit policy changes even when no volume is listed or a probe fails.
        with conn, conn.cursor() as cur:
            _sync_storage_exemptions(cur)
        out = subprocess.check_output(
            ["docker", "volume", "ls", "--filter", f"name={prefix}", "--format", "{{.Name}}"],
            stderr=subprocess.PIPE, text=True, timeout=15,
        )
        owners = [name[len(prefix):] for name in out.splitlines() if name.startswith(prefix) and name != prefix]
        if not owners:
            return
        with conn, conn.cursor() as cur:
            # Never debit two case variants for the same Docker volume.
            cur.execute(
                """SELECT MIN(wallet_address) FROM axgt_deposits
                   WHERE lower(wallet_address) = ANY(%s)
                   GROUP BY lower(wallet_address) HAVING COUNT(*) = 1""",
                (owners,),
            )
            wallets = cur.fetchall()
        for (wallet,) in wallets:
            if storage_billing_exempt(wallet):
                continue
            name = prefix + wallet.lower()
            with _volume_lock(name):
                created_at = _volume_created_at_epoch(name)
                if created_at is None:
                    continue
                size_kb = _get_volume_size_kb(name)
                with conn, conn.cursor() as cur:
                    prune = _bill_storage_usage(
                        cur, wallet, size_kb, max(start, created_at), time.time(), rate, prune_below,
                    )
            if prune and prune_below is not None:
                _prune_volume(conn, wallet, prefix, prune_below, created_at)
    except Exception as exc:
        logger.warning("Storage sweep failed: %s", exc)
    finally:
        conn.close()


def _prune_inactive_volumes_loop() -> None:
    if _storage_billing_from() is None:
        return
    # Wait for the service to warm up
    time.sleep(30)
    while _storage_billing_from() is not None:
        try:
            if _persistent_storage_enabled():
                _run_volume_cleanup()
        except Exception as exc:
            logger.warning("Storage sweep encountered an error: %s", exc)

        interval_raw = os.getenv("AXGT_PERSISTENT_STORAGE_CLEANUP_INTERVAL_SECONDS")
        try:
            interval = int(interval_raw) if interval_raw else 3600
        except ValueError:
            interval = 3600
        time.sleep(max(60, interval))


def main():
    # Validate before any startup reconciliation, background worker or listener.
    billing_from = _storage_billing_from()
    host = (os.getenv("AXGT_SESSION_LAUNCHER_BIND_HOST") or "127.0.0.1").strip()
    port_raw = (os.getenv("AXGT_SESSION_LAUNCHER_BIND_PORT") or "8090").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 8090

    if _persistent_storage_enabled() and billing_from is not None:
        maintenance = _storage_maintenance_enabled()
        if maintenance:
            synced = _sync_persistent_storage_capacity_records()
            logger.info("Synchronized %d persistent storage capacity record(s)", synced)
        threading.Thread(target=_prune_inactive_volumes_loop, daemon=True).start()
        logger.info("Storage billing worker started (from=%s, pruning=%s)", billing_from, _pruning_enabled())
    else:
        logger.info("Automatic storage billing and pruning disabled")

    if _isolated_networks_enabled():
        network_thread = threading.Thread(
            target=_reconcile_session_networks_loop,
            daemon=True,
        )
        network_thread.start()
        logger.info("Started isolated session-network reconciliation thread")

    logger.info("starting host launcher on %s:%s", host, port)
    # threaded=True so a slow /launch (cold `docker run`) or the volume-prune /
    # enumerate `docker run`s don't head-of-line block concurrent launch
    # requests — serialized handling was a source of gate-side launch timeouts.
    app.run(host=host, port=port, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
