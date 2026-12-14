#!/usr/bin/env python3
"""
Websockify Gate Wrapper

Wraps websockify to add AXGT wallet verification and signed auth flow.
This script is called by supervisord instead of websockify directly.
"""

import os
import re
import sys
import logging
import json
import math
import time
import secrets
import select
import socket
import http.client
from http.cookies import SimpleCookie
from threading import Lock
from urllib.parse import parse_qs, urlparse, urlsplit

import vault_proxy

# Local security helpers (same directory)
try:
    from . import gpu_credit_grants
except ImportError:
    import gpu_credit_grants

from security_utils import (
    SimpleRateLimiter,
    client_ip_for_rate_limit,
    cors_origin_for_request,
    gpc_signal_active,
    get_rate_limiter_from_env,
    get_x_capi_global_rate_limiter,
    get_x_capi_privacy_rate_limiter,
    get_x_capi_rate_limiter,
    parse_cors_allowlist,
    redact_terminal_websocket_query,
    request_is_effectively_https,
)

# Handoff owns no wallet credentials or CAPI database connection.
try:
    from axonos_gate import x_capi_handoff_http as handoff_http, x_capi_human
except ImportError:
    import x_capi_handoff_http as handoff_http
    import x_capi_human

# Add system Python path for Ubuntu 22.04 packages (websockify) FIRST
if '/usr/lib/python3/dist-packages' not in sys.path:
    sys.path.insert(0, '/usr/lib/python3/dist-packages')

# Import websockify early
try:
    import websockify
    from websockify import websockifyserver as _websockifyserver
    # Check if WebSocketProxy is available
    if not hasattr(websockify, 'WebSocketProxy'):
        # Try importing from websockifyserver
        from websockify import websockifyserver
        websockify.WebSocketProxy = websockifyserver.WebSocketProxy
except (ImportError, AttributeError) as e:
    # Can't use logger yet, print to stderr
    print(f"ERROR: websockify not available: {e}. Install with: apt install python3-websockify", file=sys.stderr)
    import traceback
    traceback.print_exc()
    sys.exit(1)

# Add parent directory to path for imports
_script_dir = os.path.dirname(os.path.abspath(__file__))
if '/axonos_gate' not in sys.path:
    sys.path.insert(0, '/axonos_gate')

# Import our modules
try:
    from axgt_verifier import (
        get_challenge_message,
        get_challenge_ttl_seconds,
        get_credit_policy,
        get_wallet_access_status,
        grant_test_credit,
        mask_wallet_address,
        test_credit_http_status,
        validate_ssh_public_key,
        validate_wallet_address,
        verify_signed_challenge,
    )
except ImportError:
    # Fallback to package import
    try:
        from axonos_gate.axgt_verifier import (
            get_challenge_message,
            get_challenge_ttl_seconds,
            get_credit_policy,
            get_wallet_access_status,
            grant_test_credit,
            mask_wallet_address,
            test_credit_http_status,
            validate_ssh_public_key,
            validate_wallet_address,
            verify_signed_challenge,
        )
    except ImportError as e:
        print(f"ERROR: Cannot import axgt_verifier: {e}", file=sys.stderr)
        sys.exit(1)

try:
    from deposit_verifier import verify_deposit, verify_deposit_is_pending
except ImportError:
    try:
        from axonos_gate.deposit_verifier import verify_deposit, verify_deposit_is_pending
    except ImportError:
        verify_deposit = None
        verify_deposit_is_pending = None

try:
    from x402_verifier import (
        verify_usdc_deposit,
        verify_usdc_deposit_is_pending,
        payment_required_body,
        payment_required_for_version,
        resolve_x402_body_version,
        settle_x402_payment,
        discovery_document,
        openapi_document,
        wallet_from_x_payment,
        unpaid_session_requires_402,
    )
except ImportError:
    try:
        from axonos_gate.x402_verifier import (
            verify_usdc_deposit,
            verify_usdc_deposit_is_pending,
            payment_required_body,
            payment_required_for_version,
            resolve_x402_body_version,
            settle_x402_payment,
            discovery_document,
            openapi_document,
            wallet_from_x_payment,
            unpaid_session_requires_402,
        )
    except ImportError:
        verify_usdc_deposit = None
        verify_usdc_deposit_is_pending = None
        payment_required_body = None
        payment_required_for_version = None
        resolve_x402_body_version = None
        settle_x402_payment = None
        discovery_document = None
        openapi_document = None
        wallet_from_x_payment = None
        unpaid_session_requires_402 = None

try:
    from deposit_router import verify_deposit_auto
except ImportError:
    try:
        from axonos_gate.deposit_router import verify_deposit_auto
    except ImportError:
        verify_deposit_auto = None

try:
    import stripe_payments
except ImportError:
    try:
        from axonos_gate import stripe_payments
    except ImportError:
        stripe_payments = None

try:
    import guest_mode
except ImportError:
    try:
        from axonos_gate import guest_mode
    except ImportError:
        guest_mode = None

# The reserved guest-address prefix, mirrored so the SIWE namespace stays closed
# even if guest_mode is unimportable. That guard is load-bearing, not
# defence-in-depth: 10 hex nibbles is only 40 bits, so the prefix is within reach
# of vanity mining, and the only thing stopping a mined address from signing in
# is this refusal. It must therefore fail CLOSED rather than depend on an import.
_GUEST_ADDRESS_RE_FALLBACK = re.compile(r"^0x6775657374[0-9a-f]{30}$")


def _is_guest_shaped(address) -> bool:
    """True for the reserved guest namespace; never raises, never fails open."""
    if guest_mode is not None:
        try:
            return guest_mode.is_guest_identity(address)
        except Exception:
            pass
    return bool(_GUEST_ADDRESS_RE_FALLBACK.match(str(address or "").strip().lower()))


def _emit_wallet_verified_nonblocking(context_token, wallet_address) -> bool:
    """Notify the local worker only after ownership proof and auth commit."""
    try:
        if (
            x_capi is None
            or not context_token
            or not x_capi.wallet_is_campaign_eligible(wallet_address)
        ):
            return False
        return bool(x_capi.emit_event_nonblocking(
            context_token=context_token,
            wallet_address=wallet_address,
            milestone=x_capi.MILESTONE_WALLET_VERIFIED,
            source_key=str(wallet_address or "").strip().lower(),
            event_timestamp_ms=int(time.time() * 1000),
            allow_context_binding=True,
        ))
    except Exception:
        return False


def _bind_attribution_nonblocking(context_token, wallet_address) -> bool:
    """Bind an authenticated wallet without fabricating an auth milestone."""
    try:
        if (
            x_capi is None
            or not context_token
            or not x_capi.wallet_is_campaign_eligible(wallet_address)
        ):
            return False
        return bool(x_capi.emit_binding_nonblocking(
            context_token=context_token,
            wallet_address=wallet_address,
            event_timestamp_ms=int(time.time() * 1000),
        ))
    except Exception:
        return False


def _authenticated_attribution_context(context_token, wallet_address, original_token, request_headers=None, request_method="POST"):
    """Capture exact bearer and browser owner without changing authentication."""
    try:
        if x_capi is None or not x_capi.load_config().producer_ready or not context_token or _is_guest_shaped(wallet_address):
            return None
        wallet = str(wallet_address or '').strip().lower()
        owner = handoff_http.trusted_browser_owner_hash(request_headers or {}, request_method)
        return x_capi.authenticated_context(context_token, wallet,
            lambda: x_capi_human.authorize_exact_bearer(original_token, wallet, _auth_pg_get_connection),
            browser_owner_hash=owner)
    except Exception:
        return None


def _request_attribution_context(headers):
    """Return a bounded context unless this request carries authoritative GPC."""
    try:
        if x_capi is None:
            return None
        gpc = gpc_signal_active(headers.get("Sec-GPC"))
        if gpc and getattr(headers, "_axonos_x_capi_gpc_observed", False):
            return None
        return x_capi.business_context_or_none(
            headers.get("X-AxonOS-Attribution"),
            gpc=gpc,
        )
    except Exception:
        return None

try:
    from session_manager import (
        get_active_session,
        get_active_desktop_session_for_wallet,
        heartbeat as session_heartbeat,
        gate_liveness_interval_seconds,
        prime_gate_liveness,
        stamp_gate_liveness,
        is_session_owner,
        release_session,
        restart_desktop_session,
        session_status,
        session_id_for_files_key,
        annotate_session,
        set_session_deadline,
        try_claim_session,
        validate_launch_request_id,
        validate_session_files_key,
    )
    _session_mgr_available = True
except ImportError:
    try:
        from axonos_gate.session_manager import (
            get_active_session,
            get_active_desktop_session_for_wallet,
            heartbeat as session_heartbeat,
            gate_liveness_interval_seconds,
            prime_gate_liveness,
            stamp_gate_liveness,
            is_session_owner,
            release_session,
            restart_desktop_session,
            session_status,
            session_id_for_files_key,
            annotate_session,
            set_session_deadline,
            try_claim_session,
            validate_launch_request_id,
            validate_session_files_key,
        )
        _session_mgr_available = True
    except ImportError:
        _session_mgr_available = False
        get_active_desktop_session_for_wallet = None
        validate_session_files_key = None
        session_id_for_files_key = None

try:
    from webrtc import config as webrtc_config
    from webrtc import service as webrtc_service
except ImportError:
    try:
        from axonos_gate.webrtc import config as webrtc_config
        from axonos_gate.webrtc import service as webrtc_service
    except ImportError:
        webrtc_config = None
        webrtc_service = None

try:
    import file_transfer as _file_transfer
except ImportError:
    try:
        from axonos_gate import file_transfer as _file_transfer
    except ImportError:
        _file_transfer = None

try:
    import terminal_gateway as _terminal_gateway
except ImportError:
    try:
        from axonos_gate import terminal_gateway as _terminal_gateway
    except ImportError:
        _terminal_gateway = None

try:
    from axonos_gate import x_capi
except ImportError:
    try:
        import x_capi
    except Exception:
        x_capi = None
except Exception:
    x_capi = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

_allow_any, _allowlist = parse_cors_allowlist(os.getenv("AXGT_CORS_ORIGINS"))
_rate_limiter = get_rate_limiter_from_env()
_x_capi_rate_limiter = get_x_capi_rate_limiter()
_x_capi_status_global_limiter = get_x_capi_global_rate_limiter("status")
_x_capi_consent_global_limiter = get_x_capi_global_rate_limiter("consent")
_x_capi_privacy_rate_limiter = get_x_capi_privacy_rate_limiter()
if x_capi is not None:
    # Websockify forks once per request. Validate/cache the immutable keyring in
    # the parent so a structurally valid junk bearer cannot force every child
    # to reopen the mounted secret and rebuild every decrypt-only Fernet key.
    x_capi.preload_context_keyring()

_webrtc_sig_ws = None

_MAX_TERMINAL_TICKET_BODY_BYTES = 16 * 1024


def _webrtc_ws_rate_allow(wallet_key: str, headers, client_ip: str) -> bool:
    global _webrtc_sig_ws
    if webrtc_config is None:
        return True
    n = webrtc_config.rate_limit_per_minute()
    if n <= 0:
        return True
    if _webrtc_sig_ws is None:
        _webrtc_sig_ws = SimpleRateLimiter(limit=n, window_seconds=60)
    ip = (headers.get("X-Forwarded-For") or client_ip or "unknown").split(",")[0].strip()
    return _webrtc_sig_ws.allow(f"{ip}|{wallet_key or '_'}")


def _optional_session_id(raw):
    """Positive int from an untrusted query/header/body value, else None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        parsed = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _active_webrtc_compute_id(wallet_norm: str, requested_compute_id=None):
    """The wallet's active desktop session the signaling request is bound to.

    A wallet may hold several desktops; when the request names one, resolve
    exactly that row so signaling never silently binds to the newest sibling.
    Falls back to the newest desktop for legacy callers.
    """
    if not _session_mgr_available or get_active_desktop_session_for_wallet is None:
        return None
    requested = _optional_session_id(requested_compute_id)
    identity = None
    if requested is not None:
        identity = get_active_desktop_session_for_wallet(wallet_norm, session_id=requested)
    if not isinstance(identity, dict):
        identity = get_active_desktop_session_for_wallet(wallet_norm)
    return identity.get("id") if isinstance(identity, dict) else None


_auth_lock = Lock()
_AUTH_TABLE = "axgt_auth_tokens"
_auth_pg_init_done = False
_auth_pg_init_lock = Lock()


def _auth_db_url():
    """Reuse the same Postgres URL as the challenge registry."""
    return os.getenv("AXGT_CHALLENGE_DB_URL") or None


def _auth_pg_get_connection():
    url = _auth_db_url()
    if not url:
        return None
    try:
        import psycopg2
        return psycopg2.connect(url)
    except Exception as e:
        logger.warning("Postgres auth token DB connect failed: %s", e)
        return None


_gpu_cache_file = os.getenv(
    "AXGT_GPU_TELEMETRY_FILE", "/run/axonos/gpu-telemetry.json"
)


def _shared_gpu_cache():
    """Read the dedicated collector's atomic snapshot, failing closed.

    websockify forks a worker process for each request.  A pre-fork thread and
    lock are unsafe here: workers inherit a frozen cache and can inherit a lock
    whose owning thread no longer exists.  The supervisor-managed collector is
    the sole writer; request workers only read its root-owned runtime file.
    """
    import math as _math, stat as _stat, time as _t

    descriptor = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(_gpu_cache_file, flags)
        metadata = os.fstat(descriptor)
        if not _stat.S_ISREG(metadata.st_mode) or metadata.st_size > 1024 * 1024:
            raise ValueError("invalid GPU telemetry cache file")
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("untrusted GPU telemetry cache ownership or mode")
        with os.fdopen(descriptor, "r", encoding="utf-8") as src:
            descriptor = None
            sample = json.load(src)

        if not isinstance(sample, dict):
            raise ValueError("invalid GPU telemetry document")
        gpus = sample.get("gpus")
        sampled_at = float(sample.get("ts") or 0)
        sampled_monotonic = float(sample.get("monotonic_ts") or 0)
        if not isinstance(gpus, list) or not gpus:
            raise ValueError("empty GPU telemetry cache")
        if not _math.isfinite(sampled_at) or sampled_at <= 0:
            raise ValueError("invalid GPU telemetry timestamp")
        if sampled_at > _t.time() + 1:
            raise ValueError("future GPU telemetry timestamp")
        if not _math.isfinite(sampled_monotonic) or sampled_monotonic <= 0:
            raise ValueError("invalid monotonic GPU telemetry timestamp")
        if sampled_monotonic > _t.monotonic() + 1:
            raise ValueError("future monotonic GPU telemetry timestamp")

        seen_indices = set()
        for gpu in gpus:
            if not isinstance(gpu, dict):
                raise ValueError("invalid GPU telemetry row")
            index = gpu.get("index")
            if isinstance(index, bool) or not isinstance(index, int):
                raise ValueError("invalid GPU telemetry index")
            if index < 0 or index in seen_indices:
                raise ValueError("invalid GPU telemetry index")
            seen_indices.add(index)
            utilization = gpu.get("utilization_pct")
            used_memory = gpu.get("memory_used_mb")
            total_memory = gpu.get("memory_total_mb")
            required_values = (utilization, used_memory, total_memory)
            if any(isinstance(value, bool) or not isinstance(value, (int, float))
                   or not _math.isfinite(value) for value in required_values):
                raise ValueError("invalid GPU telemetry metrics")
            if (utilization < 0 or utilization > 100 or used_memory < 0 or
                    total_memory <= 0 or used_memory > total_memory):
                raise ValueError("out-of-range GPU telemetry metrics")
            for optional_key in ("temperature_c", "power_draw_w"):
                optional_value = gpu.get(optional_key)
                if (optional_value is not None and
                        (isinstance(optional_value, bool) or
                         not isinstance(optional_value, (int, float)) or
                         not _math.isfinite(optional_value))):
                    raise ValueError("invalid optional GPU telemetry metric")
        return gpus, sampled_at, sampled_monotonic
    except (OSError, ValueError, TypeError, OverflowError, AttributeError,
            json.JSONDecodeError) as exc:
        logger.debug("GPU telemetry cache unavailable: %s", exc)
        return [], 0.0, 0.0
    finally:
        if descriptor is not None:
            os.close(descriptor)


_DB_LEAK_PROBE_FLAG = "/run/axonos/db-leak-probe"


def _probe_open_db_connections(path: str) -> None:
    """Diagnostic: after an API response, log every psycopg2 connection still
    open in this worker and what keeps it alive. Enabled only while the flag
    file exists (touch/rm at runtime, no restart), so the normal path costs
    one os.path.exists()."""
    try:
        if not os.path.exists(_DB_LEAK_PROBE_FLAG):
            return
        import gc
        import psycopg2.extensions as _ext
        open_conns = [
            o for o in gc.get_objects()
            if isinstance(o, _ext.connection) and not o.closed
        ]
        if not open_conns:
            return
        details = []
        for conn in open_conns:
            holders = []
            for ref in gc.get_referrers(conn):
                if isinstance(ref, list) and ref is open_conns:
                    continue
                kind = type(ref).__name__
                if hasattr(ref, "f_code"):
                    kind = "frame:%s:%s" % (ref.f_code.co_name, ref.f_lineno)
                elif isinstance(ref, dict):
                    keys = [k for k, v in ref.items() if v is conn]
                    kind = "dict:%s" % ",".join(map(str, keys))
                elif isinstance(ref, _ext.cursor):
                    kind = "cursor"
                holders.append(kind)
            details.append("%s(status=%s) held_by=%s" % (id(conn), conn.status, holders))
        before = len(open_conns)
        del open_conns
        gc.collect()
        after = sum(
            1 for o in gc.get_objects()
            if isinstance(o, _ext.connection) and not o.closed
        )
        logger.warning(
            "db-leak-probe path=%s open_before_gc=%d open_after_gc=%d %s",
            "/intelligence/share/[redacted]" if path.startswith("/intelligence/share/") else path.split("?")[0],
            before, after, "; ".join(details),
        )
    except Exception as exc:  # never let diagnostics break a response
        logger.warning("db-leak-probe failed: %s", exc)


def _telemetry_query(query, params=None):
    conn = _auth_pg_get_connection()
    if not conn:
        return None, "Database unavailable"
    try:
        with conn.cursor() as cur:
            cur.execute(query, params or ())
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        return rows, None
    except Exception as exc:
        logger.warning("Telemetry query failed: %s", exc)
        return None, str(exc)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _telemetry_summary():
    rows, e = _telemetry_query("""
        SELECT COUNT(*) AS total_sessions,
               COUNT(DISTINCT wallet_address) AS unique_wallets,
               COUNT(CASE WHEN allocation_status='failed' THEN 1 END) AS failed_allocations,
               COUNT(CASE WHEN status='active' THEN 1 END) AS active_sessions,
               COALESCE(ROUND(SUM(last_heartbeat - started_at)::numeric / 60, 2), 0) AS total_wall_minutes,
               COALESCE(MIN(started_at), 0) AS first_session_ts,
               COALESCE(MAX(started_at), 0) AS last_session_ts
        FROM axgt_sessions
    """)
    if e:
        return None, e
    s = rows[0]
    dep, _ = _telemetry_query("""
        SELECT COALESCE(SUM(credited_minutes_total), 0) AS total_credited,
               COALESCE(SUM(consumed_minutes_total), 0) AS total_consumed,
               COALESCE(SUM(remaining_minutes), 0) AS total_remaining,
               (SELECT COALESCE(SUM(minutes_delta), 0) FROM axgt_ledger
                WHERE event_type = 'deposit_credit'
                  AND COALESCE(reference_tx_hash, '') !~
                      '^0xffffffff[0-9A-Fa-f]{56}$') AS paid_credited,
               (SELECT COALESCE(SUM(minutes_delta), 0) FROM axgt_ledger
                WHERE event_type = 'test_credit') AS test_credited,
               (SELECT COALESCE(SUM(minutes_delta), 0) FROM axgt_ledger
                WHERE event_type = 'deposit_credit'
                  AND COALESCE(reference_tx_hash, '') ~
                      '^0xffffffff[0-9A-Fa-f]{56}$') AS legacy_test_credited
        FROM axgt_deposits
    """)
    d = (dep or [{}])[0]
    wr, _ = _telemetry_query("""
        SELECT COUNT(*) AS total,
               COUNT(CASE WHEN state='closed' THEN 1 END) AS closed,
               COUNT(CASE WHEN state='failed' THEN 1 END) AS failed,
               COUNT(CASE WHEN answer_sdp IS NOT NULL THEN 1 END) AS answered
        FROM axgt_webrtc_signaling
    """)
    w = (wr or [{}])[0]
    return {
        "sessions": {
            "total": int(s.get("total_sessions") or 0),
            "unique_wallets": int(s.get("unique_wallets") or 0),
            "failed_allocations": int(s.get("failed_allocations") or 0),
            "active": int(s.get("active_sessions") or 0),
            "total_wall_minutes": float(s.get("total_wall_minutes") or 0),
            "first_session_ts": float(s.get("first_session_ts") or 0),
            "last_session_ts": float(s.get("last_session_ts") or 0),
        },
        "deposits": {
            "total_credited_minutes": float(d.get("total_credited") or 0),
            "paid_credited_minutes": float(d.get("paid_credited") or 0),
            "test_credited_minutes": float(d.get("test_credited") or 0),
            "legacy_test_credited_minutes": float(d.get("legacy_test_credited") or 0),
            "total_consumed_minutes": float(d.get("total_consumed") or 0),
            "total_remaining_minutes": float(d.get("total_remaining") or 0),
        },
        "webrtc": {
            "total": int(w.get("total") or 0),
            "closed": int(w.get("closed") or 0),
            "failed": int(w.get("failed") or 0),
            "answered": int(w.get("answered") or 0),
        },
    }, None


def _auth_pg_ensure_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_AUTH_TABLE} (
                token TEXT PRIMARY KEY,
                wallet_address TEXT NOT NULL,
                issued_at DOUBLE PRECISION NOT NULL,
                expires_at DOUBLE PRECISION NOT NULL,
                status TEXT NOT NULL DEFAULT 'current',
                grace_until DOUBLE PRECISION NOT NULL
            )
            """
        )
        cur.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{_AUTH_TABLE}_wallet ON {_AUTH_TABLE} (wallet_address)"
        )
    conn.commit()


def _auth_pg_init_once() -> bool:
    global _auth_pg_init_done
    if not _auth_db_url():
        return False
    with _auth_pg_init_lock:
        if _auth_pg_init_done:
            return True
        conn = _auth_pg_get_connection()
        if not conn:
            return False
        try:
            _auth_pg_ensure_table(conn)
            _auth_pg_init_done = True
            return True
        except Exception as e:
            logger.warning("Postgres auth token table init failed: %s", e)
            return False
        finally:
            conn.close()


def _auth_ttl_seconds() -> int:
    raw = (os.getenv("AXGT_AUTH_TOKEN_TTL_SECONDS") or "").strip()
    if not raw:
        return 300
    try:
        ttl = int(raw)
        if ttl <= 0:
            raise ValueError("must be positive")
        return ttl
    except ValueError:
        logger.warning("Invalid AXGT_AUTH_TOKEN_TTL_SECONDS '%s', using default 300", raw)
        return 300


def _auth_rotate_before_expiry_seconds() -> int:
    raw = (os.getenv("AXGT_AUTH_ROTATE_BEFORE_EXPIRY_SECONDS") or "").strip()
    if not raw:
        return 60
    try:
        value = int(raw)
        if value < 0:
            raise ValueError("must be >= 0")
        return value
    except ValueError:
        logger.warning("Invalid AXGT_AUTH_ROTATE_BEFORE_EXPIRY_SECONDS '%s', using default 60", raw)
        return 60


def _auth_grace_seconds() -> int:
    raw = (os.getenv("AXGT_AUTH_GRACE_SECONDS") or "").strip()
    if not raw:
        return 15
    try:
        value = int(raw)
        if value < 0:
            raise ValueError("must be >= 0")
        return value
    except ValueError:
        logger.warning("Invalid AXGT_AUTH_GRACE_SECONDS '%s', using default 15", raw)
        return 15


def _auth_cookie_name() -> str:
    return (os.getenv("AXGT_AUTH_COOKIE_NAME") or "axgt_auth_token").strip()


def _auth_cookie_secure() -> bool:
    raw = (os.getenv("AXGT_AUTH_COOKIE_SECURE") or "true").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _privy_issuer_enabled():
    if os.getenv("AXON_PRIVY_ENABLED") != "true" or not _auth_cookie_secure():
        return False
    import privy_auth
    return bool(privy_auth.app_id() and os.getenv("AXGT_PUBLIC_BASE_URL", "").rstrip("/")
                == os.getenv("AXON_VAULT_ORIGIN", "https://app.axonos.io"))


def _build_auth_cookie(token: str, max_age_seconds: int) -> str:
    name = _auth_cookie_name()
    secure_flag = "Secure; " if _auth_cookie_secure() else ""
    return (
        f"{name}={token}; Path=/; HttpOnly; SameSite=Lax; "
        f"{secure_flag}Max-Age={max_age_seconds}"
    )


def _clear_auth_cookie() -> str:
    name = _auth_cookie_name()
    secure_flag = "Secure; " if _auth_cookie_secure() else ""
    return (
        f"{name}=; Path=/; HttpOnly; SameSite=Lax; "
        f"{secure_flag}Max-Age=0"
    )


def _guest_token_grace_seconds() -> int:
    try:
        from session_manager import session_grace_seconds
    except ImportError:
        try:
            from axonos_gate.session_manager import session_grace_seconds
        except ImportError:
            return 60
    try:
        return int(session_grace_seconds())
    except Exception:
        return 60


def _guest_auth_deadline(wallet_address: str) -> float | None:
    if not _is_guest_shaped(wallet_address) or guest_mode is None:
        return None
    try:
        record = guest_mode.guest_session_for(wallet_address)
        if not record:
            return None
        expires_at = float(record["expires_at"])
        if not math.isfinite(expires_at):
            return None
        return expires_at + max(0, _guest_token_grace_seconds())
    except Exception:
        return None


def _guest_auth_ttl_seconds(
    wallet_address: str,
    *,
    now_ts: float | None = None,
) -> int | None:
    """Whole seconds left before the immutable guest auth deadline."""
    deadline = _guest_auth_deadline(wallet_address)
    if deadline is None:
        return None
    try:
        reference = time.time() if now_ts is None else float(now_ts)
        if not math.isfinite(reference):
            return None
        ttl = int(deadline - reference)
    except (TypeError, ValueError, OverflowError):
        return None
    # Integer Max-Age/TTL values must never round a sub-second remainder past
    # the absolute deadline. Refuse refresh conservatively once <1s remains.
    return ttl if ttl > 0 else None


def _guest_mode_ready() -> bool:
    return guest_mode is not None and guest_mode.guest_mode_enabled()


def _can_wallet_mint_guest_invites(wallet_address: str) -> bool:
    """Expose invite eligibility to an authenticated wallet, fail-closed."""
    try:
        return bool(_guest_mode_ready() and guest_mode.can_mint_invites(wallet_address))
    except Exception as exc:
        logger.warning("Could not determine guest invite eligibility: %s", exc)
        return False


def _guest_rejection(wallet_address: str, what: str = "This endpoint"):
    """Return ``(status, payload)`` to refuse a demo identity, or None to continue.

    Checked before the auth-token test so a demo identity cannot reach a payment
    rail even while holding a currently valid token.
    """
    if guest_mode is None:
        return None
    rejection = guest_mode.reject_if_guest(wallet_address, what)
    if rejection is None:
        return None
    payload, status = rejection
    logger.warning(
        "guest identity refused: %s",
        guest_mode.mask_guest_identity(wallet_address),
    )
    return status, payload


def _guest_redeem_http_status(result) -> int:
    """Map a redemption failure to a stable HTTP status (mirrors gate_server)."""
    code = (result or {}).get("error_code")
    if code == "guest_mode_disabled":
        return 404
    if code in ("invite_revoked", "invite_exhausted", "invite_expired"):
        return 403
    if code == "invite_session_active":
        return 409
    if code in ("sponsor_live_limit", "sponsor_daily_limit"):
        return 429
    if code == "not_invite_minter":
        return 403
    if code == "guest_db_unavailable":
        return 503
    return 400


def _x402_v2_headers(minutes_wanted: float = 0.0, error: str = None) -> dict:
    """X-PAYMENT-REQUIRED (x402 v2) header for a 402, alongside the v1 body."""
    try:
        from x402_verifier import encode_payment_required_header, PAYMENT_REQUIRED_HEADER
    except ImportError:
        try:
            from axonos_gate.x402_verifier import encode_payment_required_header, PAYMENT_REQUIRED_HEADER
        except ImportError:
            return None
    try:
        return {PAYMENT_REQUIRED_HEADER: encode_payment_required_header(minutes_wanted, error)}
    except Exception:
        return None


def _x402_402_body(explicit_version=None, minutes_wanted: float = 0.0, error: str = None) -> dict:
    """
    Version-negotiated 402 body: v1 by default (the shape the Coinbase x402-fetch
    JS SDK parses from the body, incl. `resource` as a URL), or v2 when the client
    passes x402_version=2. The v2 PAYMENT-REQUIRED header (for the Python x402 SDK)
    is sent separately.
    """
    if payment_required_for_version is None or resolve_x402_body_version is None:
        if payment_required_body is None:
            return {"error": error or "Payment required"}
        return payment_required_body(minutes_wanted=minutes_wanted, error=error)
    return payment_required_for_version(resolve_x402_body_version(explicit_version), minutes_wanted, error)


def _issue_auth_token(wallet_address: str, custom_ttl=None, *, account=False) -> tuple[str, int]:
    # Both listeners share the token table and must use the same wallet key.
    wallet_address = (wallet_address or "").strip().lower()
    if not wallet_address:
        raise RuntimeError("Wallet address required")
    now_ts = time.time()
    if _is_guest_shaped(wallet_address):
        guest_ttl = _guest_auth_ttl_seconds(wallet_address, now_ts=now_ts)
        if guest_ttl is None:
            raise RuntimeError("Guest auth deadline unavailable or expired")
        requested_ttl = (
            guest_ttl if custom_ttl is None else max(1, int(custom_ttl))
        )
        ttl = min(requested_ttl, guest_ttl)
    else:
        ttl = (
            _auth_ttl_seconds()
            if custom_ttl is None
            else max(1, int(custom_ttl))
        )
    token = ("p." if account else "") + secrets.token_urlsafe(32)

    if not _auth_pg_init_once():
        raise RuntimeError("Auth token DB unavailable (Postgres init failed)")

    conn = _auth_pg_get_connection()
    if not conn:
        raise RuntimeError("Auth token DB unavailable (could not connect)")
    try:
        with conn.cursor() as cur:
            # Prune expired
            cur.execute(
                f"DELETE FROM {_AUTH_TABLE} WHERE GREATEST(expires_at, grace_until) <= %s",
                (now_ts,),
            )
            # Keep signed Privy sessions separate from the external wallet cookie lookup.
            grace_until = now_ts + _auth_grace_seconds()
            cur.execute(
                f"""UPDATE {_AUTH_TABLE}
                    SET status = %s, grace_until = GREATEST(expires_at, %s)
                    WHERE wallet_address = %s AND status = %s""",
                ('account_grace' if account else 'grace', grace_until, wallet_address,
                 'account' if account else 'current'),
            )
            # Insert new token
            cur.execute(
                f"""INSERT INTO {_AUTH_TABLE}
                    (token, wallet_address, issued_at, expires_at, status, grace_until)
                    VALUES (%s, %s, %s, %s, %s, %s)""",
                (token, wallet_address, now_ts, now_ts + ttl, 'account' if account else 'current', now_ts + ttl),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.warning("Postgres auth token insert failed: %s", e)
        raise RuntimeError("Auth token DB write failed") from e
    finally:
        conn.close()
    return token, ttl


def _current_wallet_token_and_remaining(wallet_address: str, *, account=False) -> tuple[str | None, int | None]:
    wallet_address = (wallet_address or "").strip().lower()
    now_ts = time.time()
    guest_ttl = None
    if _is_guest_shaped(wallet_address):
        guest_ttl = _guest_auth_ttl_seconds(wallet_address, now_ts=now_ts)
        if guest_ttl is None:
            return None, None
    if not _auth_pg_init_once():
        return None, None
    conn = _auth_pg_get_connection()
    if not conn:
        return None, None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT token, expires_at FROM {_AUTH_TABLE}
                    WHERE wallet_address = %s AND status = %s AND expires_at > %s
                    ORDER BY expires_at DESC, issued_at DESC LIMIT 1""",
                (wallet_address, 'account' if account else 'current', now_ts),
            )
            row = cur.fetchone()
            if row:
                remaining = max(0, int(float(row[1]) - now_ts))
                if guest_ttl is not None:
                    remaining = min(remaining, guest_ttl)
                return row[0], remaining
    except Exception as e:
        logger.warning("Postgres auth token lookup failed: %s", e)
    finally:
        conn.close()
    return None, None


def _auth_token_remaining_seconds(token: str, wallet_address: str) -> int | None:
    wallet_address = (wallet_address or "").strip().lower()
    now_ts = time.time()
    if not _auth_pg_init_once():
        return None
    conn = _auth_pg_get_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT expires_at FROM {_AUTH_TABLE}
                    WHERE token = %s AND wallet_address = %s
                    AND status = 'current' AND expires_at > %s""",
                (token, wallet_address, now_ts),
            )
            row = cur.fetchone()
            if row:
                return int(row[0] - now_ts)
    except Exception as e:
        logger.warning("Postgres auth token remaining check failed: %s", e)
    finally:
        conn.close()
    return None


def _is_auth_token_valid(token: str, wallet_address: str) -> bool | None:
    """True/False for a checked token; None when the token DB is unreachable.

    None is falsy, so every ``if not _is_auth_token_valid(...)`` caller still
    fails closed. Callers that want to tell the user the real reason (the
    claim path) test ``is None`` and answer 503 instead of 401.
    """
    if not token:
        return False
    wallet_address = (wallet_address or "").strip().lower()
    if not wallet_address:
        return False
    now_ts = time.time()
    guest_deadline = None
    if _is_guest_shaped(wallet_address):
        guest_deadline = _guest_auth_deadline(wallet_address)
        if guest_deadline is None or now_ts >= guest_deadline:
            return False
    if not _auth_pg_init_once():
        return None
    conn = _auth_pg_get_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT status, expires_at, grace_until FROM {_AUTH_TABLE}
                    WHERE token = %s AND wallet_address = %s""",
                (token, wallet_address),
            )
            row = cur.fetchone()
            if not row:
                return False
            status, expires_at, grace_until = row
            if status in ("account", "account_grace"):
                if not token.startswith("p.") or os.getenv("AXON_PRIVY_ENABLED") != "true":
                    return False
                status = "current" if status == "account" else "grace"
            if status == "current":
                valid_until = float(expires_at)
                if guest_deadline is not None:
                    valid_until = min(valid_until, guest_deadline)
                return now_ts < valid_until
            if status == "grace":
                valid_until = float(grace_until)
                if guest_deadline is not None:
                    valid_until = min(valid_until, guest_deadline)
                return now_ts < valid_until
            return False
    except Exception as e:
        logger.warning("Postgres auth token validation failed: %s", e)
        return False
    finally:
        conn.close()


def _rotate_auth_token(existing_token: str, wallet_address: str) -> tuple[str | None, int]:
    wallet_address = (wallet_address or "").strip().lower()
    now_ts = time.time()
    account = existing_token.startswith("p.")
    current, grace = ("account", "account_grace") if account else ("current", "grace")
    guest_ttl = None
    if _is_guest_shaped(wallet_address):
        guest_ttl = _guest_auth_ttl_seconds(wallet_address, now_ts=now_ts)
        if guest_ttl is None:
            return None, 0
    if not _auth_pg_init_once():
        return None, 0
    conn = _auth_pg_get_connection()
    if not conn:
        return None, 0
    try:
        with conn.cursor() as cur:
            # Prune expired
            cur.execute(
                f"DELETE FROM {_AUTH_TABLE} WHERE GREATEST(expires_at, grace_until) <= %s",
                (now_ts,),
            )
            # Verify existing token belongs to wallet
            cur.execute(
                f"SELECT 1 FROM {_AUTH_TABLE} WHERE token = %s AND wallet_address = %s AND status IN (%s, %s)",
                (existing_token, wallet_address, current, grace),
            )
            if not cur.fetchone():
                conn.rollback()
                return None, 0
            # Check if a newer current token already exists
            cur.execute(
                f"""SELECT token, expires_at FROM {_AUTH_TABLE}
                    WHERE wallet_address = %s AND status = %s
                    AND expires_at > %s AND token != %s
                    ORDER BY expires_at DESC LIMIT 1""",
                (wallet_address, current, now_ts, existing_token),
            )
            row = cur.fetchone()
            if row:
                conn.rollback()
                remaining = max(0, int(float(row[1]) - now_ts))
                if guest_ttl is not None:
                    remaining = min(remaining, guest_ttl)
                return row[0], remaining
            # Issue new token
            ttl = guest_ttl if guest_ttl is not None else _auth_ttl_seconds()
            new_token = ("p." if account else "") + secrets.token_urlsafe(32)
            grace_until = now_ts + _auth_grace_seconds()
            cur.execute(
                f"""UPDATE {_AUTH_TABLE}
                    SET status = %s,
                        grace_until = GREATEST(expires_at, %s)
                    WHERE wallet_address = %s AND status = %s""",
                (grace, grace_until, wallet_address, current),
            )
            cur.execute(
                f"""INSERT INTO {_AUTH_TABLE}
                    (token, wallet_address, issued_at, expires_at, status, grace_until)
                    VALUES (%s, %s, %s, %s, %s, %s)""",
                (new_token, wallet_address, now_ts, now_ts + ttl, current, now_ts + ttl),
            )
        conn.commit()
        return new_token, ttl
    except Exception as e:
        conn.rollback()
        logger.warning("Postgres auth token rotate failed: %s", e)
        return None, 0
    finally:
        conn.close()


def _extract_wallet_from_path_and_headers(path: str, headers) -> str | None:
    try:
        parsed = urlsplit(path if path else '/')
        query_params = parse_qs(parsed.query)
        wallet_address = query_params.get('wallet', [None])[0] or query_params.get('wallet_address', [None])[0]
    except Exception:
        wallet_address = None

    if not wallet_address:
        wallet_address = headers.get('X-Wallet-Address') if headers else None
    if not wallet_address:
        return None
    return wallet_address.strip()


def _auth_token_candidates_from_path_and_headers(path: str, headers) -> list[str]:
    """Return de-duplicated bearer candidates in explicit-first order."""
    candidates = []

    def add(value) -> None:
        token = str(value or '').strip()
        if token and token not in candidates:
            candidates.append(token)

    add(headers.get('X-AXGT-Auth-Token') if headers else None)
    try:
        parsed = urlsplit(path if path else '/')
        query_params = parse_qs(parsed.query)
        add(query_params.get('auth_token', [None])[0])
    except Exception:
        pass
    cookie_header = headers.get('Cookie') if headers else None
    if cookie_header:
        try:
            parsed_cookie = SimpleCookie()
            parsed_cookie.load(cookie_header)
            cookie_name = _auth_cookie_name()
            if cookie_name in parsed_cookie:
                add(parsed_cookie[cookie_name].value)
        except Exception:
            pass
    return candidates


def _extract_auth_token_from_path_and_headers(path: str, headers) -> str | None:
    # Prefer an explicit bearer over an unrelated remembered cookie. This is
    # essential during wallet↔demo handover. Callers still validate the selected
    # token against the requested identity.
    candidates = _auth_token_candidates_from_path_and_headers(path, headers)
    return candidates[0] if candidates else None


def _valid_auth_token_from_path_and_headers(
    path: str,
    headers,
    wallet_address: str,
) -> str | None | bool:
    """Choose the first candidate valid for this exact wallet.

    A stale JS header must not shadow a newer same-wallet HttpOnly cookie, while
    an old cookie from a different identity must not shadow an explicit guest
    bearer. Every fallback candidate is independently wallet-bound before use.
    False distinguishes an unavailable auth DB from invalid credentials (None).
    """
    db_unreachable = False
    for token in _auth_token_candidates_from_path_and_headers(path, headers):
        verdict = _is_auth_token_valid(token, wallet_address)
        if verdict:
            return token
        if verdict is None:
            db_unreachable = True
    return False if db_unreachable else None


def _terminal_origin_for_handler(handler) -> str | None:
    if _terminal_gateway is None:
        return None
    forwarded_proto = handler.headers.get("X-Forwarded-Proto")
    request_scheme = "https" if getattr(handler.server, "ssl_only", False) else "http"
    return _terminal_gateway.exact_request_origin(
        handler.headers.get("Origin"),
        handler.headers.get("Host"),
        forwarded_proto,
        request_scheme,
        _terminal_gateway.configured_public_origin(),
    )


def _terminal_context_for_handler(handler):
    if _terminal_gateway is None:
        raise RuntimeError("Web terminal unavailable")
    origin = _terminal_origin_for_handler(handler)
    if not origin:
        raise _terminal_gateway.TerminalGatewayError(
            "Exact same-origin WebSocket required", 403, "invalid_origin"
        )
    parsed = urlsplit(handler.path or "/")
    query = parse_qs(parsed.query, keep_blank_values=True)
    if set(query) != {"ticket"} or len(query.get("ticket", [])) != 1:
        raise _terminal_gateway.TerminalGatewayError(
            "A single terminal ticket is required", 403, "invalid_ticket"
        )
    return _terminal_gateway.consume_terminal_ticket(query["ticket"][0], origin)


def _terminal_recv_line(sock, limit: int) -> bytes:
    data = bytearray()
    while len(data) <= limit:
        chunk = sock.recv(1)
        if not chunk:
            break
        data.extend(chunk)
        if chunk == b"\n":
            return bytes(data)
    raise _terminal_gateway.TerminalGatewayError(
        "Terminal agent handshake failed", 502, "agent_unavailable"
    )


class AxonOSProxyRequestHandler(websockify.websocketproxy.ProxyRequestHandler):
    """
    Extends websockify's HTTP handler to:
    - Serve /api/auth/* on the SAME origin/port as noVNC (6080)
    - Gate WebSocket upgrades using wallet + short-lived auth token
    """

    # Track whether the current response is a cacheable static asset (HTML/JS/CSS)
    # so end_headers() can inject Cache-Control: no-cache. Without this the browser
    # (and upstream proxies) serve stale vnc.html / app JS after a deploy, so client
    # fixes appear not to take effect. JS/CSS get no-cache too, not just HTML.
    _response_no_cache: bool = False

    def log_message(self, format, *args):
        """Preserve access logs without exposing query-carried capabilities."""
        if getattr(self, "_parsing_http_request", False):
            # Parser diagnostics may contain arbitrary request-line/header
            # fragments. No route classifier can establish their boundaries.
            return super().log_message("HTTP parser event (request details redacted)")
        candidates = getattr(self, "requestline", "").split()
        candidates.append(getattr(self, "path", ""))
        if any(target.partition("?")[0] in ("/account/sign-in", "/api/auth/account") for target in candidates):
            return super().log_message("Account request (target redacted)")
        if any(vault_proxy.is_target(target) for target in candidates):
            return super().log_message("AxonVault request (target redacted)")
        if any(handoff_http.is_handoff_target(target) for target in candidates):
            # The base parser can log a malformed request line before setting
            # self.path. Inspect its bounded tokens for redaction only; none
            # of these unparsed candidates can authorize endpoint dispatch.
            return super().log_message("handoff request (target redacted)")
        safe_format = handoff_http.privacy_safe_http_log(redact_terminal_websocket_query(format))
        safe_args = tuple(handoff_http.privacy_safe_http_log(redact_terminal_websocket_query(arg)) for arg in args)
        return super().log_message(safe_format, *safe_args)

    def send_error(self, code, message=None, explain=None):
        candidates = getattr(self, "requestline", "").split()
        candidates.append(getattr(self, "path", ""))
        if not (code == 414 or getattr(self, "_parsing_http_request", False)
                or any(handoff_http.is_handoff_target(target) for target in candidates)):
            return super().send_error(code, message, explain)
        # Base parser errors can reflect the entire rejected request line.
        # Handoff errors instead use a fixed body and privacy headers even if
        # parsing failed before headers/path/method were installed.
        reply = (handoff_http.request_line_too_long() if code == 414 else
                 handoff_http.failure(handoff_http.protocol.HandoffError("INVALID_REQUEST")))
        self._handoff_response = True
        self.send_response(reply.status)
        for name, value in reply.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(reply.body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(reply.body)

    def parse_request(self):
        """Observe GPC after bounded header parsing and before method dispatch."""
        self._parsing_http_request = True
        try:
            parsed = super().parse_request()
        finally:
            self._parsing_http_request = False
        if parsed:
            # BaseHTTPRequestHandler dispatches every syntactically valid verb
            # only after parse_request returns. Keeping the hook here covers
            # OPTIONS, unsupported verbs, ordinary HTTP, and upgrade requests.
            self._observe_request_gpc_early()
            target = handoff_http.raw_request_target(getattr(self, "requestline", ""))
            if vault_proxy.is_target(target) or vault_proxy.is_target(self.path):
                self._vault_response = True
                privy = target.partition("?")[0] in ("/oauth/authorize", "/oauth/token") and _privy_issuer_enabled()
                vault_proxy.forward(self, target, privy=privy)
                return False
            if handoff_http.is_handoff_target(target) or handoff_http.is_handoff_target(self.path):
                self._handoff_raw_target = target
                self._handle_handoff_request(self.command)
                return False  # Already responded; do not dispatch a second handler.
        return parsed

    def _x_capi_rate_allowed(self, scope: str, client_ip: str) -> bool:
        global_limiter = (
            _x_capi_consent_global_limiter
            if scope == "consent" else _x_capi_status_global_limiter
        )
        return bool(
            _x_capi_rate_limiter.allow(scope + ":" + client_ip)
            and global_limiter.allow("all-clients")
        )

    @staticmethod
    def _x_capi_privacy_rate_allowed(privacy_key: str) -> bool:
        """Rate only the redundant hint, never the complete privacy fence."""
        return bool(
            _x_capi_privacy_rate_limiter.allow(
                "privacy:" + privacy_key, fail_open_on_error=True
            )
        )

    def _observe_request_gpc_early(self, _path: str | None = None) -> None:
        """Close a presented lifecycle before any method or route rejection."""
        try:
            if (
                x_capi is None
                or not gpc_signal_active(self.headers.get("Sec-GPC"))
                or getattr(
                    self.headers, "_axonos_x_capi_gpc_observed", False
                )
            ):
                return
            setattr(self.headers, "_axonos_x_capi_gpc_observed", True)
            context_token = self.headers.get("X-AxonOS-Attribution")
            if not context_token or len(str(context_token)) > 2048:
                return
            x_capi.observe_business_gpc_nonblocking(context_token)
        except Exception:
            # X CAPI must never make the proxy's core request path unavailable.
            return

    def _x_capi_live_transport_allowed(self) -> bool:
        if x_capi is None:
            return True
        cfg = x_capi.load_config()
        requires_https = cfg.mode == "live" or urlparse(cfg.allowed_origin).scheme == "https"
        context_token = self.headers.get("X-AxonOS-Attribution")
        if not requires_https and len(str(context_token or "")) <= 2048:
            ticket = x_capi.decode_context_ticket(context_token)
            requires_https = bool(ticket and ticket.get("mode_scope") == "live")
        if not requires_https:
            return True
        return self._request_https()

    def _request_https(self):
        peer_ip = self.client_address[0] if getattr(self, "client_address", None) else None
        direct_scheme = "https" if getattr(self.server, "ssl_only", False) else "http"
        return request_is_effectively_https(
            peer_ip,
            self.headers.get("X-Forwarded-For"),
            self.headers.get("X-Forwarded-Proto"),
            direct_scheme,
        )

    def send_header(self, keyword, value):
        if keyword.lower() == 'content-type':
            ct = str(value).lower()
            if ('text/html' in ct or 'javascript' in ct or 'text/css' in ct):
                self._response_no_cache = True
        super().send_header(keyword, value)

    def end_headers(self):
        if (getattr(self, '_response_no_cache', False) and not getattr(self, '_handoff_response', False)
                and not getattr(self, '_intelligence_response', False) and not getattr(self, '_vault_response', False)):
            super().send_header('Cache-Control', 'no-cache, must-revalidate')
            super().send_header('Pragma', 'no-cache')
            self._response_no_cache = False
        if not getattr(self, '_handoff_response', False) and not getattr(self, '_vault_response', False):
            privacy_frame = (
                x_capi.browser_preferences_config().get('landing_origin', '')
                if x_capi is not None and self.path == '/privacy-preferences.html'
                and self.command in ('GET', 'HEAD') else ''
            )
            if privacy_frame:
                super().send_header('Content-Security-Policy',
                    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "connect-src 'self'; base-uri 'none'; object-src 'none'; "
                    "frame-ancestors 'self' " + privacy_frame)
                super().send_header('Referrer-Policy', 'no-referrer')
                super().send_header('Cache-Control', 'no-store, private')
            else:
                super().send_header('Content-Security-Policy', "frame-ancestors 'none'")
                super().send_header('X-Frame-Options', 'DENY')
        peer_ip = self.client_address[0] if getattr(self, "client_address", None) else None
        request_headers = getattr(self, "headers", {})
        direct_scheme = "https" if getattr(self.server, "ssl_only", False) else "http"
        if request_is_effectively_https(
            peer_ip,
            request_headers.get("X-Forwarded-For"),
            request_headers.get("X-Forwarded-Proto"),
            direct_scheme,
        ):
            super().send_header(
                'Strict-Transport-Security', 'max-age=31536000; includeSubDomains'
            )
        super().end_headers()

    def _guest_invite_url(self, token: str) -> str:
        """Absolute demo link built from this request's own origin."""
        from urllib.parse import quote
        origin = (os.getenv("AXONOS_PUBLIC_ORIGIN") or "").strip().rstrip("/")
        if not origin:
            proto = (
                self.headers.get("X-Forwarded-Proto") or "https"
            ).split(",")[0].strip()
            host = (
                self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
            ).split(",")[0].strip()
            origin = f"{proto}://{host}" if host else ""
        path = f"/?invite={quote(token, safe='')}"
        return f"{origin}{path}" if origin else path

    def _send_json(
        self,
        status_code: int,
        payload: dict,
        set_cookie: str | None = None,
        no_cache: bool = False,
        extra_headers: dict | None = None,
    ):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if no_cache:
            self.send_header('Cache-Control', 'no-store, no-cache, must-revalidate, private')
            self.send_header('Pragma', 'no-cache')
        path_only = urlsplit(self.path).path
        is_x_capi = path_only.startswith('/api/x-attribution/')
        if is_x_capi and x_capi is not None:
            supplied = self.headers.get("Origin")
            origin = x_capi.attribution_cors_origin(
                supplied,
                allow_revocation_origin=bool(
                    getattr(self, "_x_capi_privacy_cors", False)
                ),
            )
        else:
            # CORS: default is same-origin (no wildcard). For unusual
            # deployments set AXGT_CORS_ORIGINS.
            origin = cors_origin_for_request(
                self.headers.get("Origin"),
                self.headers.get("Host"),
                _allow_any,
                _allowlist,
            )
        if origin:
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
            self.send_header(
                'Access-Control-Allow-Headers',
                'Content-Type, X-AxonOS-Attribution, X-AxonOS-CSRF, X-AxonOS-Landing-Click, X-Wallet-Address, X-AXGT-Auth-Token, Sec-GPC'
                if is_x_capi else
                'Content-Type, X-Wallet-Address, X-AXGT-Auth-Token, X-PAYMENT, PAYMENT-SIGNATURE, Range, If-Range'
            )
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            if not is_x_capi:
                self.send_header('Access-Control-Allow-Credentials', 'true')
            # Let browser-based x402 clients read the payment headers.
            self.send_header('Access-Control-Expose-Headers', 'PAYMENT-REQUIRED, PAYMENT-RESPONSE, X-PAYMENT-REQUIRED, X-PAYMENT-RESPONSE')
        if set_cookie:
            self.send_header('Set-Cookie', set_cookie)
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        # One API request per forked worker. websockify forks a worker per
        # TCP connection, and an upstream proxy may keep that connection
        # alive indefinitely, leaving the worker parked in recv() with
        # whatever its last request left open (descriptors, DB connections).
        # Closing after the response lets the worker exit so the kernel
        # releases everything it held.
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)
        _probe_open_db_connections(self.path)

    def _handle_handoff_request(self, method):
        """Explicit 6080 dispatch; bypass general CORS/JSON response adapters."""
        target = getattr(self, "_handoff_raw_target", self.path)
        path = target.partition("?")[0]
        previous_timeout = None
        connection = getattr(self, "connection", None)
        try:
            if connection is not None:
                previous_timeout = connection.gettimeout()
                connection.settimeout(2.0)
            def read_body(length):
                # The adapter invokes this only after observing known-owner
                # GPC, so even an incomplete/trickled body cannot defer closure.
                deadline = time.monotonic() + 2.0
                chunks = []
                remaining = length
                while remaining:
                    budget = deadline - time.monotonic()
                    if budget <= 0:
                        raise TimeoutError("handoff body deadline")
                    if connection is not None:
                        connection.settimeout(budget)
                    chunk = self.rfile.read1(remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                return b"".join(chunks)
            peer = self.client_address[0] if getattr(self, "client_address", None) else None
            reply = handoff_http.handle(method, target, self.headers, read_body=read_body,
                https=request_is_effectively_https(
                    peer, self.headers.get("X-Forwarded-For"),
                    self.headers.get("X-Forwarded-Proto"),
                    "https" if isinstance(connection, __import__("ssl").SSLSocket) else "http",
                ))
        except handoff_http.protocol.HandoffError as error:
            reply = handoff_http.failure(error, html=path in (handoff_http.ENTRY, handoff_http.CALLBACK))
        except Exception:
            reply = handoff_http.failure(handoff_http.protocol.HandoffError("INVALID_REQUEST"),
                html=path in (handoff_http.ENTRY, handoff_http.CALLBACK))
        finally:
            if connection is not None:
                try:
                    connection.settimeout(previous_timeout)
                except OSError:
                    pass
        self._handoff_response = True
        self.send_response(reply.status)
        for name, value in reply.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(reply.body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(reply.body)

    def do_OPTIONS(self):
        path_only = urlsplit(self.path).path
        if path_only.startswith('/api/x-attribution/handoff/') or path_only in ('/attribution/entry', '/attribution/callback'):
            return self._handle_handoff_request('OPTIONS')
        is_x_capi = path_only in {
            '/api/x-attribution/status',
            '/api/x-attribution/consent',
            '/api/x-attribution/bind',
        }
        allowed_path = path_only in {
            '/.well-known/x402',
            '/openapi.json',
            '/api/config',
            '/api/payments/stripe/checkout',
            '/api/payments/stripe/status',
            '/api/payments/stripe/webhook',
            '/api/discount/quote',
            '/api/auth/verify-wallet',
            '/api/auth/guest-invite',
            '/api/auth/grant-gpu-hours',
            '/api/auth/guest',
            '/api/auth/challenge',
            '/api/auth/wallet-status',
            '/api/auth/test-credit',
            '/api/auth/verify-deposit',
            '/api/auth/verify-usdc-deposit',
            '/api/auth/verify-deposit-auto',
            '/api/session/status',
            '/api/session/claim',
            '/api/session/heartbeat',
            '/api/session/release',
            '/api/session/annotate',
            '/api/session/restart',
            '/api/webrtc/config',
            '/api/webrtc/session',
            '/api/webrtc/offer',
            '/api/webrtc/status',
            '/api/webrtc/ice',
            '/api/webrtc/metrics',
            '/api/webrtc/close',
            '/api/terminal/ticket',
            '/api/public/files-config',
            '/api/public/telemetry/summary',
            '/api/public/telemetry/sessions',
            '/api/public/telemetry/wallets',
            '/api/public/telemetry/events',
            '/api/public/telemetry/live',
            '/api/public/telemetry/webrtc',
            '/api/x402/access',
            '/api/x402/settle',
            '/api/x402/session',
            '/api/x-attribution/status',
            '/api/x-attribution/consent',
            '/api/x-attribution/bind',
        }
        if allowed_path or path_only.startswith('/api/files/'):
            self.send_response(200)
            if is_x_capi and x_capi is not None:
                supplied = self.headers.get("Origin")
                origin = x_capi.attribution_cors_origin(
                    supplied,
                    allow_revocation_origin=(
                        path_only in (
                            "/api/x-attribution/consent",
                            "/api/x-attribution/bind",
                        )
                    ),
                )
            else:
                origin = cors_origin_for_request(
                    self.headers.get("Origin"),
                    self.headers.get("Host"),
                    _allow_any,
                    _allowlist,
                )
            if origin:
                self.send_header('Access-Control-Allow-Origin', origin)
                self.send_header('Vary', 'Origin')
                self.send_header(
                    'Access-Control-Allow-Headers',
                    'Content-Type, X-AxonOS-Attribution, X-AxonOS-CSRF, X-AxonOS-Landing-Click, X-Wallet-Address, X-AXGT-Auth-Token, Sec-GPC'
                    if is_x_capi else
                    'Content-Type, X-Wallet-Address, X-AXGT-Auth-Token, X-PAYMENT, Range, If-Range'
                )
                self.send_header(
                    'Access-Control-Allow-Methods',
                    'GET, POST, OPTIONS' if is_x_capi else 'GET, POST, PUT, OPTIONS',
                )
                if not is_x_capi:
                    self.send_header('Access-Control-Allow-Credentials', 'true')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        return self.send_error(404, "Not Found")

    def _account_request(self):
        if os.getenv("AXON_PRIVY_ENABLED") != "true" or not _auth_cookie_secure():
            return self._send_json(404, {"error": "Unavailable"}, no_cache=True)
        import privy_auth
        return privy_auth.handle(
            self, connect=_auth_pg_get_connection, issue=_issue_auth_token,
            verify_challenge=verify_signed_challenge, is_guest=_is_guest_shaped,
            cookie_name=_auth_cookie_name(), cookie=_build_auth_cookie, clear_cookie=_clear_auth_cookie,
            ttl=_auth_ttl_seconds(), limiter=_rate_limiter,
            client_ip=client_ip_for_rate_limit(self.client_address[0], self.headers.get("X-Forwarded-For")),
        )

    def do_GET(self):
        from urllib.parse import urlsplit as _up_cfg

        request_path = _up_cfg(self.path).path
        self._observe_request_gpc_early(request_path)
        if request_path in ("/account/sign-in", "/api/auth/account"):
            return self._account_request()
        if request_path == '/intelligence' or request_path.startswith(('/intelligence/share/', '/api/intelligence/')):
            return self._proxy_intelligence('GET')
        if request_path.startswith('/api/x-attribution/handoff/') or request_path in ('/attribution/entry', '/attribution/callback'):
            return self._handle_handoff_request('GET')
        if request_path.startswith('/api/payments/stripe/'):
            return self._proxy_stripe_request('GET')
        if request_path == '/api/x-attribution/status':
            peer_ip = self.client_address[0] if getattr(self, "client_address", None) else None
            client_ip = client_ip_for_rate_limit(peer_ip, self.headers.get("X-Forwarded-For"))
            if x_capi is None:
                return self._send_json(503, {"enabled": False, "state": "unavailable"}, no_cache=True)
            context_token = self.headers.get("X-AxonOS-Attribution")
            landing_click = self.headers.get("X-AxonOS-Landing-Click")
            gpc = gpc_signal_active(self.headers.get("Sec-GPC"))
            if len(str(context_token or "")) > 2048:
                return self._send_json(400, {"enabled": False, "state": "invalid_context"}, no_cache=True)
            if len(str(landing_click or "")) > 512:
                return self._send_json(400, {"enabled": False, "state": "invalid_click"}, no_cache=True)
            if gpc and context_token:
                try:
                    privacy_key = x_capi.privacy_signal_rate_key(context_token)
                    if privacy_key:
                        if not x_capi.observe_privacy_signal_nonblocking(
                            context_token,
                            emit_hint=self._x_capi_privacy_rate_allowed(
                                privacy_key
                            ),
                        ):
                            return self._send_json(
                                503,
                                {
                                    "enabled": False,
                                    "state": "revocation_required",
                                    "gpc_applied": True,
                                    "error": "Privacy handoff unavailable",
                                },
                                no_cache=True,
                            )
                except Exception:
                    return self._send_json(
                        503,
                        {
                            "enabled": False,
                            "state": "revocation_required",
                            "gpc_applied": True,
                            "error": "Privacy handoff unavailable",
                        },
                        no_cache=True,
                    )
            if not self._x_capi_live_transport_allowed():
                return self._send_json(400, {"enabled": False, "state": "https_required"}, no_cache=True)
            needs_state = bool(context_token or landing_click)
            if needs_state and not self._x_capi_rate_allowed("status", client_ip):
                return self._send_json(429, {"enabled": False, "error": "Rate limit exceeded"}, no_cache=True)
            return self._send_json(
                200,
                x_capi.attribution_status(
                    context_token,
                    landing_twclid=landing_click,
                    gpc=gpc,
                ),
                no_cache=True,
            )

        if request_path in ('/telemetry', '/telemetry/'):
            try:
                with open('/usr/share/novnc/telemetry.html', 'rb') as f:
                    body = f.read()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                self.send_error(500, str(exc))
            return

        if request_path.startswith('/api/files/'):
            return self._handle_files_request('GET')

        if request_path == '/.well-known/x402':
            if discovery_document is None:
                return self._send_json(503, {"error": "x402 unavailable"})
            return self._send_json(200, discovery_document())

        if request_path == '/openapi.json':
            # Public OpenAPI descriptor for x402scan discovery (metadata only).
            if openapi_document is None:
                return self._send_json(503, {"error": "x402 unavailable"})
            return self._send_json(200, openapi_document())

        if request_path == '/api/x402/access':
            # Canonical x402 resource endpoint (works with generic x402 clients):
            #   GET (no X-PAYMENT)   -> 200 if funded else 402 + terms
            #   GET (with X-PAYMENT) -> settle inline, then 200 + access
            if payment_required_body is None:
                return self._send_json(503, {"error": "x402 unavailable"})
            from urllib.parse import parse_qs as _pq
            _q = _pq(_up_cfg(self.path).query)
            try:
                minutes_wanted = float(_q.get('minutes', ['0'])[0] or 0)
            except (ValueError, TypeError):
                minutes_wanted = 0.0
            x_payment = self.headers.get('X-PAYMENT') or self.headers.get('PAYMENT-SIGNATURE') or ''
            if x_payment and settle_x402_payment is not None:
                wallet_address = (
                    (wallet_from_x_payment(x_payment) if wallet_from_x_payment else None)
                    or (_q.get('wallet_address', [''])[0] or '').strip()
                    or (self.headers.get('X-Wallet-Address') or '').strip()
                )
                if not wallet_address or not validate_wallet_address(wallet_address):
                    return self._send_json(400, {"error": "Could not determine paying wallet from X-PAYMENT"})
                result = settle_x402_payment(
                    authenticated_wallet=wallet_address,
                    x_payment_header=x_payment,
                    attribution_context=None,
                )
                if result.get("verified") or verify_usdc_deposit_is_pending(result):
                    status = get_wallet_access_status(wallet_address)
                    out = {
                        "access": bool(status.get('verified') and status.get('remaining_minutes', 0) > 0),
                        "remaining_minutes": status.get('remaining_minutes'),
                        "payment": {
                            "verified": result.get("verified"),
                            "credited_minutes": result.get("credited_minutes"),
                            "settlement_tx_hash": result.get("settlement_tx_hash"),
                        },
                    }
                    extra_headers = None
                    if result.get("settlement_tx_hash"):
                        import base64 as _b64, json as _json
                        _pr = _b64.b64encode(_json.dumps({
                            "success": True, "txHash": result["settlement_tx_hash"],
                            "network": result.get("deposit_currency", "USDC"),
                        }).encode()).decode()
                        extra_headers = {'X-PAYMENT-RESPONSE': _pr, 'PAYMENT-RESPONSE': _pr}
                    return self._send_json(200, out, extra_headers=extra_headers)
                return self._send_json(402, {"error": result.get("error") or "Payment failed", "payment": result},
                                       extra_headers=_x402_v2_headers(minutes_wanted, result.get("error") or "Payment failed"))
            wallet_address = (
                (_q.get('wallet_address', [''])[0] or '').strip()
                or (self.headers.get('X-Wallet-Address') or '').strip()
            )
            if wallet_address and validate_wallet_address(wallet_address):
                status = get_wallet_access_status(wallet_address)
                if status.get('verified') and status.get('remaining_minutes', 0) > 0:
                    return self._send_json(200, {"access": True, "remaining_minutes": status.get('remaining_minutes')})
            # Version-negotiated body (v1 default) + v2 PAYMENT-REQUIRED header — covers JS + Python x402 SDKs.
            _xv = (_q.get('x402_version', [''])[0] or '').strip() or self.headers.get('X-X402-Version')
            return self._send_json(402, _x402_402_body(_xv, minutes_wanted, "Payment required for access"),
                extra_headers=_x402_v2_headers(minutes_wanted, "Payment required for access"))

        if request_path == '/api/config':
            policy = get_credit_policy()
            try:
                from axonos_gate.session_launcher import session_claim_timeout_seconds
            except ImportError:
                from session_launcher import session_claim_timeout_seconds
            _dec_raw = (os.getenv("AXGT_TOKEN_DECIMALS") or "").strip()
            try:
                _td = int(_dec_raw) if _dec_raw else 18
                axgt_token_decimals = max(0, min(255, _td))
            except ValueError:
                axgt_token_decimals = 18

            _cost_raw = (os.getenv("AXGT_PERSISTENT_STORAGE_GB_HOUR_COST_MINUTES") or "").strip()
            try:
                storage_cost = float(_cost_raw) if _cost_raw else 0.05
            except ValueError:
                storage_cost = 0.05

            _limit_raw = (os.getenv("AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES") or "").strip()
            try:
                min_balance_limit = float(_limit_raw) if _limit_raw else -1440.0
            except ValueError:
                min_balance_limit = -1440.0

            payload = {
                "axgt_contract_address": (os.getenv("AXGT_CONTRACT_ADDRESS") or "").strip() or None,
                "axgt_chain_id": (os.getenv("AXGT_CHAIN_ID") or "").strip() or None,
                "axgt_revenue_wallet": (os.getenv("AXGT_REVENUE_WALLET") or "").strip() or None,
                "axgt_token_decimals": axgt_token_decimals,
                "axgt_min_deposit": policy.get("min_deposit"),
                "axgt_credit_per_100_axgt_minutes": policy.get("credit_per_100_axgt_minutes"),
                "eth_deposits_enabled": policy.get("eth_deposits_enabled"),
                "eth_min_deposit": policy.get("eth_min_deposit"),
                "eth_credit_per_eth_minutes": policy.get("eth_credit_per_eth_minutes"),
                "axgt_warning_threshold_minutes": policy.get("warning_threshold_minutes"),
                "min_axgt_deposit_minutes": policy.get("min_axgt_deposit_minutes"),
                "min_eth_deposit_minutes": policy.get("min_eth_deposit_minutes"),
                "axgt_direct_deposits_enabled": policy.get("axgt_direct_deposits_enabled"),
                "usdc_deposits_enabled": policy.get("usdc_deposits_enabled"),
                "axgt_bonus_percent": policy.get("axgt_bonus_percent"),
                "dynamic_pricing_enabled": policy.get("dynamic_pricing_enabled"),
                "usd_per_hour": policy.get("usd_per_hour"),
                "usdc_contract_address": (os.getenv("USDC_CONTRACT_ADDRESS") or "").strip() or None,
                "usdc_chain_id": (os.getenv("USDC_CHAIN_ID") or "8453").strip() or None,
                "usdc_network": (os.getenv("USDC_NETWORK") or "base").strip() or None,
                "usdc_min_deposit": policy.get("usdc_min_deposit"),
                "usdc_credit_per_usdc_minutes": policy.get("usdc_credit_per_usdc_minutes"),
                "min_usdc_deposit_minutes": policy.get("min_usdc_deposit_minutes"),
                "axgt_discount_tiers": policy.get("axgt_discount_tiers", []),
                "multi_session_enabled": (
                    (os.getenv("AXGT_USER_CONTAINER_ENABLED") or "")
                    .strip()
                    .lower()
                    in ("1", "true", "yes", "on")
                    and (os.getenv("AXGT_MULTI_SESSION_ENABLED") or "true")
                    .strip()
                    .lower()
                    not in ("0", "false", "no", "off")
                ),
                "gpu_profiles_enabled": (os.getenv("AXGT_GPU_PROFILES_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")),
                "gpu_profiles": {"small": 1, "medium": 2, "large": 4, "max": 8},
                "gpu_weighted_billing_enabled": policy.get("gpu_weighted_billing_enabled", False),
                "guest_mode_enabled": _guest_mode_ready(),
                "persistent_storage_enabled": (os.getenv("AXGT_PERSISTENT_STORAGE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")),
                "persistent_storage_gb_hour_cost_minutes": storage_cost,
                "persistent_storage_min_balance_limit_minutes": min_balance_limit,
                "session_claim_timeout_seconds": session_claim_timeout_seconds(),
                "hide_beta_badge": (
                    (os.getenv("AXONOS_HIDE_BETA_BADGE") or "true")
                    .strip()
                    .lower()
                    not in ("0", "false", "no", "off")
                ),
            }
            payload.update(
                stripe_payments.public_config()
                if stripe_payments is not None else {"card_payments_enabled": False}
            )
            if webrtc_config is not None:
                payload.update(webrtc_config.public_config())
            else:
                payload.update(
                    {
                        "webrtc_enabled": False,
                        "webrtc_fallback_enabled": (
                            (os.getenv("AXGT_USER_CONTAINER_ENABLED") or "")
                            .strip()
                            .lower()
                            not in ("1", "true", "yes", "on")
                        ),
                    }
                )
            if os.getenv("AXON_PRIVY_ENABLED") == "true" and _auth_cookie_secure():
                import privy_auth
                payload["account_sign_in"] = privy_auth.ui_enabled() and bool(privy_auth.app_id())
            return self._send_json(200, payload)

        if request_path == '/api/discount/quote':
            from urllib.parse import urlsplit, parse_qs
            qs = parse_qs(urlsplit(self.path).query)
            wallet_address = ''
            if 'wallet_address' in qs and qs['wallet_address']:
                wallet_address = (qs['wallet_address'][0] or '').strip()
            if not wallet_address:
                wallet_address = (self.headers.get('X-Wallet-Address') or '').strip()
            if not wallet_address:
                return self._send_json(400, {'ok': False, 'error': 'wallet_address is required'})
            if not validate_wallet_address(wallet_address):
                return self._send_json(400, {'ok': False, 'error': 'Invalid wallet address format.'})
            try:
                try:
                    from . import discount as _disc
                except ImportError:
                    try:
                        from axonos_gate import discount as _disc
                    except ImportError:
                        import discount as _disc  # type: ignore[no-redef]
            except ImportError:
                return self._send_json(503, {'ok': False, 'error': 'Discount module unavailable'})
            policy = get_credit_policy()
            from decimal import Decimal as _D, InvalidOperation as _IO
            # currency: 'eth' (default) or 'usdc'. AXGT tier/discount is identical
            # across currencies; only denomination and credit rate differ.
            currency = (qs.get('currency', ['eth'])[0] or 'eth').strip().lower()
            if currency not in ('eth', 'usdc', 'axgt'):
                return self._send_json(400, {'ok': False, 'error': 'Invalid currency (eth|usdc|axgt)'})
            base_raw = (qs.get('base_amount', [''])[0] or qs.get('base_eth', [''])[0] or '').strip()
            if currency == 'usdc':
                default_base = str(policy.get('usdc_min_deposit') or '1')
                rate = _D(str(policy.get('usdc_credit_per_usdc_minutes') or 60))
            elif currency == 'axgt':
                default_base = str(policy.get('min_deposit') or '100')
                rate = _D(str(policy.get('credit_per_100_axgt_minutes') or 60)) / _D('100')
            else:
                default_base = str(policy.get('eth_min_deposit') or '0.0005')
                rate = _D(str(policy.get('eth_credit_per_eth_minutes') or 120000))
            if base_raw:
                try:
                    base_amount = _D(base_raw)
                    if base_amount <= 0:
                        raise _IO("base_amount must be positive")
                except (_IO, ValueError):
                    return self._send_json(400, {'ok': False, 'error': 'Invalid base_amount value'})
            else:
                try:
                    base_amount = _D(default_base)
                except (_IO, ValueError):
                    base_amount = _D('1') if currency == 'usdc' else _D('0.0005')
            bal = _disc.fetch_axgt_balance(wallet_address)
            floor_axgt = bal.floor_axgt() if bal.ok else 0
            tier = _disc.resolve_tier(floor_axgt) if bal.ok else _disc.resolve_tier(0)
            if currency == 'axgt':
                # Model B: no holder tier on the AXGT rail — flat +bonus (+ live price).
                try:
                    from . import price_oracle as _po
                except ImportError:
                    try:
                        from axonos_gate import price_oracle as _po
                    except ImportError:
                        try:
                            import price_oracle as _po
                        except ImportError:
                            _po = None
                discount_pct_for_quote = 0.0
                final_amount = base_amount
                est = None
                if _po is not None and _po.oracle_enabled():
                    est = _po.minutes_for_axgt(base_amount)
                if est is None:
                    bonus = _D(str(_po.axgt_bonus_pct())) if _po is not None else _D('25')
                    est = float(base_amount * rate * (_D('1') + bonus / _D('100')))
                estimated_minutes = est
            else:
                discount_pct_for_quote = tier.discount_percent if bal.ok else 0.0
                final_amount = _disc.apply_discount(base_amount, discount_pct_for_quote)
                base_minutes = None
                if currency == 'eth':
                    try:
                        from . import price_oracle as _po2
                    except ImportError:
                        try:
                            from axonos_gate import price_oracle as _po2
                        except ImportError:
                            try:
                                import price_oracle as _po2
                            except ImportError:
                                _po2 = None
                    if _po2 is not None and _po2.oracle_enabled():
                        m = _po2.minutes_for_eth(base_amount)
                        if m is not None:
                            base_minutes = _D(str(m))
                if base_minutes is None:
                    base_minutes = base_amount * rate
                if discount_pct_for_quote >= 100:
                    estimated_minutes = float(base_minutes)
                else:
                    estimated_minutes = float(base_minutes / (_D('1') - _D(str(discount_pct_for_quote)) / _D('100')))
            _quote = {
                'ok': True,
                'wallet_address': wallet_address,
                'currency': currency,
                'base_amount': format(base_amount.normalize(), 'f') if base_amount > 0 else '0',
                'final_amount': format(final_amount.normalize(), 'f') if final_amount > 0 else '0',
                'discount_percent': discount_pct_for_quote,
                'tier_index': tier.index,
                'tier_label': tier.label,
                'tier_min_axgt': tier.min_axgt,
                'axgt_balance': format(bal.balance_axgt.normalize(), 'f') if bal.ok and bal.balance_axgt > 0 else '0',
                'axgt_balance_floor': floor_axgt,
                'balance_check_ok': bal.ok,
                'balance_check_error': bal.error if not bal.ok else None,
                'tiers': _disc.public_tiers(),
                'estimated_minutes': round(estimated_minutes, 2),
            }
            if currency == 'eth':
                _quote['base_eth'] = _quote['base_amount']
                _quote['final_eth'] = _quote['final_amount']
                _quote['eth_credit_per_eth_minutes'] = float(policy.get('eth_credit_per_eth_minutes') or 120000)
            elif currency == 'axgt':
                _quote['base_axgt'] = _quote['base_amount']
                _quote['final_axgt'] = _quote['final_amount']
                _quote['credit_per_100_axgt_minutes'] = float(policy.get('credit_per_100_axgt_minutes') or 60)
            else:
                _quote['base_usdc'] = _quote['base_amount']
                _quote['final_usdc'] = _quote['final_amount']
                _quote['usdc_credit_per_usdc_minutes'] = float(policy.get('usdc_credit_per_usdc_minutes') or 60)
            return self._send_json(200, _quote)

        if request_path == '/api/auth/challenge':
            wallet_address = _extract_wallet_from_path_and_headers(self.path, self.headers)
            if not wallet_address:
                return self._send_json(400, {'error': 'wallet_address is required'})
            if not validate_wallet_address(wallet_address):
                return self._send_json(400, {'error': 'Invalid wallet address format.'})
            if _is_guest_shaped(wallet_address):
                # Reserved namespace: no challenge is ever issued for a guest
                # identity, so no signature can mint a token for one.
                return self._send_json(400, {'error': 'Invalid wallet address format.'})
            try:
                challenge = get_challenge_message(wallet_address)
                return self._send_json(200, {
                    'challenge': challenge,
                    'challenge_expires_in_seconds': get_challenge_ttl_seconds(),
                })
            except ValueError:
                return self._send_json(400, {'error': 'wallet_address is invalid'})
            except Exception as e:
                logger.error("Failed generating auth challenge: %s", e, exc_info=True)
                return self._send_json(500, {'error': 'Failed to generate challenge'})

        if request_path == '/api/auth/wallet-status':
            wallet_address = _extract_wallet_from_path_and_headers(self.path, self.headers)
            if not wallet_address:
                return self._send_json(400, {'verified': False, 'error': 'wallet_address is required'})
            if not validate_wallet_address(wallet_address):
                return self._send_json(400, {'verified': False, 'error': 'Invalid wallet address format.'})
            auth_token = _valid_auth_token_from_path_and_headers(
                self.path, self.headers, wallet_address
            )
            if not auth_token:
                # Do not clear the shared browser cookie here: it may be a valid
                # credential for a different identity in another tab (for
                # example, a wallet tab beside a reloading demo tab).
                return self._send_json(
                    401,
                    {'verified': False, 'error': 'Invalid or expired AXGT auth token. Please verify wallet again.'},
                )

            status = get_wallet_access_status(wallet_address, consume_usage=True)
            status['wallet_address'] = wallet_address
            status['guest_invite_minter'] = _can_wallet_mint_guest_invites(wallet_address)
            status["can_grant_gpu_hours"] = gpu_credit_grants.can_grant(wallet_address)
            # Canonicalize a valid grace/header token to the wallet's newest
            # current token. Concurrent polls can otherwise validate old T1 in
            # grace, fail the current-only TTL lookup, and clear the good T2
            # cookie written by a peer request.
            if auth_token.startswith("p."):
                status["account_sign_in"] = True
                current_token, remaining = _current_wallet_token_and_remaining(wallet_address, account=True)
            else:
                current_token, remaining = _current_wallet_token_and_remaining(wallet_address)
            if current_token is None or remaining <= _auth_rotate_before_expiry_seconds():
                new_token, ttl = _rotate_auth_token(
                    current_token or auth_token,
                    wallet_address,
                )
                if not new_token:
                    return self._send_json(
                        503,
                        {'verified': False, 'error': 'AXGT auth token refresh is temporarily unavailable.'},
                    )
                current_token, remaining = new_token, ttl

            # Echo the canonical token so a reloaded page can restore its JS
            # copy without a new signature. A pre-upgrade guest may use its old
            # cookie once; current guests retain this wallet-bound token per-tab.
            status['auth_token'] = current_token
            status['auth_token_expires_in_seconds'] = remaining
            if not status.get("verified"):
                status['error'] = status.get("reason") or 'Access denied for this wallet.'
            return self._send_json(
                200,
                status,
                # A guest credential is tab-scoped and sent explicitly. Do not
                # overwrite an adjacent real-wallet tab's shared origin cookie.
                set_cookie=(
                    None if _is_guest_shaped(wallet_address)
                    else _build_auth_cookie(current_token, remaining)
                ),
                no_cache=True,
            )

        from urllib.parse import parse_qs, urlsplit

        pu = urlsplit(self.path)
        ponly = pu.path

        if webrtc_service and ponly == '/api/webrtc/config':
            st, pl = webrtc_service.handle_config_public()
            return self._send_json(st, pl)

        if webrtc_service and ponly == '/api/webrtc/status':
            qs = parse_qs(pu.query)
            sid = (qs.get('session_id') or [''])[0].strip()
            wallet = (qs.get('wallet_address') or [''])[0].strip() or (self.headers.get('X-Wallet-Address') or '').strip()
            if not sid or not wallet or not validate_wallet_address(wallet):
                return self._send_json(400, {'ok': False, 'error': 'session_id and wallet_address required'})
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet):
                return self._send_json(401, {'ok': False, 'error': 'Valid auth token required'})
            wn = wallet.lower()
            active_compute_id = _active_webrtc_compute_id(
                wn, (qs.get('compute_session_id') or [''])[0].strip()
            )
            st, pl = webrtc_service.handle_get_status(
                sid,
                wn,
                True,
                active_compute_id,
                (qs.get('compute_session_id') or [''])[0].strip(),
            )
            return self._send_json(st, pl, no_cache=True)

        # ---- Session / Queue read endpoints ----
        if _session_mgr_available and ponly == '/api/session/status':
            wallet_address = _extract_wallet_from_path_and_headers(self.path, self.headers)
            result = session_status(wallet_address)
            return self._send_json(200, result)

        # ---- Public deployment config (no auth required) ----
        if pu.path == '/api/public/files-config':
            # Optional direct file plane (bulk transfers to clu1's public IP,
            # bypassing the OKE proxy chain). Empty base = use same-origin.
            return self._send_json(200, {
                "files_base": (os.getenv('AXGT_FILES_PUBLIC_BASE') or '').strip().rstrip('/'),
            })

        # ---- Public telemetry (no auth required) ----
        if pu.path == '/api/public/telemetry/summary':
            data, err = _telemetry_summary()
            if err:
                return self._send_json(500, {"error": err})
            return self._send_json(200, data)

        if pu.path == '/api/public/telemetry/sessions':
            qs = parse_qs(pu.query)
            limit = min(1000, max(1, int((qs.get('limit') or ['300'])[0])))
            rows, err = _telemetry_query("""
                SELECT id, wallet_address, requested_profile, gpu_ids,
                       allocation_status, status, started_at, last_heartbeat,
                       ROUND(((last_heartbeat - started_at) / 60)::numeric, 2) AS duration_minutes
                FROM axgt_sessions ORDER BY started_at DESC LIMIT %s
            """, (limit,))
            if err:
                return self._send_json(500, {"error": err})
            for r in rows:
                r["id"] = int(r["id"])
                r["duration_minutes"] = float(r.get("duration_minutes") or 0)
                for k in ("started_at", "last_heartbeat"):
                    r[k] = float(r.get(k) or 0)
            return self._send_json(200, {"sessions": rows, "count": len(rows)})

        if pu.path == '/api/public/telemetry/wallets':
            rows, err = _telemetry_query("""
                SELECT s.wallet_address,
                       COUNT(*) AS total_sessions,
                       COUNT(CASE WHEN s.allocation_status='failed' THEN 1 END) AS failed_sessions,
                       COUNT(CASE WHEN s.requested_profile='max' THEN 1 END) AS max_sessions,
                       COUNT(CASE WHEN s.requested_profile='small' THEN 1 END) AS small_sessions,
                       ROUND(SUM((s.last_heartbeat - s.started_at) / 60)::numeric, 2) AS total_wall_minutes,
                       COALESCE(MIN(s.started_at), 0) AS first_session_ts,
                       COALESCE(MAX(s.started_at), 0) AS last_session_ts,
                       COALESCE(d.credited_minutes_total, 0) AS credited_minutes,
                       COALESCE(d.consumed_minutes_total, 0) AS consumed_minutes,
                       COALESCE(d.remaining_minutes, 0) AS remaining_minutes
                FROM axgt_sessions s
                LEFT JOIN axgt_deposits d ON d.wallet_address = s.wallet_address
                GROUP BY s.wallet_address, d.credited_minutes_total, d.consumed_minutes_total, d.remaining_minutes
                ORDER BY total_sessions DESC
            """)
            if err:
                return self._send_json(500, {"error": err})
            for r in rows:
                for k in ("first_session_ts", "last_session_ts"):
                    r[k] = float(r.get(k) or 0)
                for k in ("total_wall_minutes", "credited_minutes", "consumed_minutes", "remaining_minutes"):
                    r[k] = float(r.get(k) or 0)
                for k in ("total_sessions", "failed_sessions", "max_sessions", "small_sessions"):
                    r[k] = int(r.get(k) or 0)
            return self._send_json(200, {"wallets": rows})

        if pu.path == '/api/public/telemetry/events':
            qs = parse_qs(pu.query)
            limit = min(500, max(1, int((qs.get('limit') or ['100'])[0])))
            rows, err = _telemetry_query("""
                SELECT id, wallet_address, event_type,
                       ROUND(minutes_delta::numeric, 4) AS minutes_delta,
                       ROUND(balance_after_minutes::numeric, 2) AS balance_after_minutes,
                       reference_session_id, notes, created_at
                FROM axgt_ledger ORDER BY id DESC LIMIT %s
            """, (limit,))
            if err:
                return self._send_json(500, {"error": err})
            for r in rows:
                r["id"] = int(r["id"])
                r["created_at"] = float(r.get("created_at") or 0)
                for k in ("minutes_delta", "balance_after_minutes"):
                    r[k] = float(r.get(k) or 0)
            return self._send_json(200, {"events": rows, "count": len(rows)})

        if pu.path == '/api/public/telemetry/live':
            import time as _t, urllib.request as _ur
            now = _t.time()
            viewer_only = bool(parse_qs(pu.query).get("viewer"))

            live_sessions = []
            if not viewer_only:
                # The public dashboard needs active-session detail.  A desktop
                # sidebar requests viewer=1 every second and needs GPU data
                # only, so do not put Postgres on that hot path.
                sess_rows, _ = _telemetry_query("""
                    SELECT id, wallet_address, requested_profile, gpu_ids, container_id,
                           started_at, last_heartbeat, expires_at,
                           ROUND(((last_heartbeat - started_at) / 60)::numeric, 2) AS duration_minutes
                    FROM axgt_sessions WHERE status = 'active'
                    ORDER BY started_at DESC
                """)
                for r in (sess_rows or []):
                    r["id"] = int(r["id"])
                    r["duration_minutes"] = float(r.get("duration_minutes") or 0)
                    for k in ("started_at", "last_heartbeat", "expires_at"):
                        r[k] = float(r.get(k) or 0)
                    r["heartbeat_age_seconds"] = round(now - r["last_heartbeat"], 1) if r["last_heartbeat"] else None
                    r["expires_in_seconds"] = round(r["expires_at"] - now, 1) if r["expires_at"] else None
                    live_sessions.append(r)

            # Read the dedicated collector's atomic cross-process sample.
            gpus, gpu_sampled_at, gpu_sampled_monotonic = _shared_gpu_cache()
            if gpu_sampled_monotonic:
                monotonic_age = _t.monotonic() - gpu_sampled_monotonic
                if monotonic_age < -5:
                    gpus, gpu_sampled_at, gpu_sampled_monotonic = [], 0.0, 0.0
                    gpu_cache_age = None
                else:
                    gpu_cache_age = round(max(0.0, monotonic_age), 3)
            else:
                gpu_cache_age = round(now - gpu_sampled_at, 3) if gpu_sampled_at else None

            # Running session containers are only used by the public telemetry
            # dashboard. The attached desktop sidebar requests ``viewer=1`` and
            # must not wait behind this optional network hop (whose own timeout
            # can exceed the sidebar's request deadline).
            containers = []
            if not viewer_only:
                try:
                    launcher_url = (os.getenv("AXGT_SESSION_LAUNCHER_URL") or "").rstrip("/")
                    launcher_token = os.getenv("AXGT_SESSION_LAUNCHER_TOKEN") or ""
                    if launcher_url and launcher_token:
                        req = _ur.Request(
                            launcher_url + "/list-containers",
                            headers={"Authorization": "Bearer " + launcher_token}
                        )
                        with _ur.urlopen(req, timeout=5) as resp:
                            containers = json.loads(resp.read()).get("containers", [])
                except Exception as exc:
                    logger.warning("launcher list-containers failed: %s", exc)

            return self._send_json(200, {
                "timestamp": now,
                "active_sessions": live_sessions,
                "gpus": gpus,
                "gpu_cache_age_seconds": gpu_cache_age,
                "containers": containers,
            }, no_cache=True)

        if pu.path == '/api/public/telemetry/webrtc':
            rows, err = _telemetry_query("""
                SELECT wallet_address, state,
                       offer_sdp IS NOT NULL AS has_offer,
                       answer_sdp IS NOT NULL AS has_answer,
                       last_error, created_at, updated_at,
                       ROUND((updated_at - created_at)::numeric, 1) AS duration_seconds
                FROM axgt_webrtc_signaling ORDER BY created_at DESC LIMIT 200
            """)
            if err:
                return self._send_json(500, {"error": err})
            for r in rows:
                for k in ("created_at", "updated_at"):
                    r[k] = float(r.get(k) or 0)
                r["duration_seconds"] = float(r.get("duration_seconds") or 0)
            brows, _ = _telemetry_query("""
                SELECT state, COUNT(*) AS count FROM axgt_webrtc_signaling GROUP BY state
            """)
            breakdown = {r["state"]: int(r["count"]) for r in (brows or [])}
            return self._send_json(200, {"sessions": rows, "count": len(rows), "breakdown": breakdown})

        return super().do_GET()

    def _proxy_intelligence(self, method):
        """Relay only the Intelligence surface to the fixed loopback gate."""
        self._intelligence_response = True
        self.close_connection = True
        target = self.path
        path, separator, query = target.partition('?')
        if path == '/intelligence' or re.fullmatch(r'/intelligence/share/[A-Za-z0-9_=.~-]{1,512}', path):
            methods = ('GET',)
        elif (path == '/api/intelligence/generate' or
              re.fullmatch(r'/api/intelligence/generations/[0-9a-f-]{36}/stop', path)):
            methods = ('POST',)
        elif path == '/api/intelligence/conversations':
            methods = ('GET', 'POST')
        else:
            item = re.fullmatch(r'/api/intelligence/conversations/[0-9a-f]{32}(?:/(messages|share))?', path)
            if not item:
                return self._send_json(404, {"error": "Not found."}, no_cache=True)
            methods = {None: ('GET', 'PATCH', 'DELETE'), 'messages': ('POST',),
                       'share': ('POST', 'DELETE')}[item.group(1)]
        if method not in methods:
            return self._send_json(405, {"error": "Method not allowed."}, no_cache=True)
        # The browser scrubs ad arrivals before loading page resources. Forward
        # only a canonical saved-chat selector to the authenticated renderer.
        entry_page = path == '/intelligence' and len(query) <= 8192
        if entry_page and separator:
            chats = [field for field in query.split('&') if field.startswith('chat=')]
            target = path
            if len(chats) == 1 and re.fullmatch(r'chat=[0-9a-f]{32}', chats[0]):
                target += '?' + chats[0]
        search = path == '/api/intelligence/conversations' and len(query) <= 2600 and '#' not in query
        if (separator and not (method == 'GET' and (entry_page or search))) or self.headers.get('Transfer-Encoding'):
            return self._send_json(400, {"error": "Unexpected request target."}, no_cache=True)
        headers = {name: self.headers[name] for name in
                   ('Cookie', 'X-AXGT-Auth-Token', 'X-Wallet-Address', 'Sec-Fetch-Site', 'Accept')
                   if self.headers.get(name)}
        body = None
        if method in ('POST', 'PATCH'):
            if self.headers.get_content_type() != 'application/json':
                return self._send_json(415, {"error": "Send a JSON request."}, no_cache=True)
            if len(self.headers.get_all('Content-Length') or []) != 1:
                return self._send_json(400, {"error": "A single Content-Length is required."}, no_cache=True)
            try:
                data, error = self._read_bounded_json_body(65536, read_timeout_seconds=5)
                if error == 'too_large':
                    return self._send_json(413, {"error": "The conversation exceeds 64 KiB."}, no_cache=True)
                if error:
                    raise ValueError
                body = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            except (ValueError, RecursionError):
                return self._send_json(400, {"error": "Invalid JSON request."}, no_cache=True)
            headers['Content-Type'] = 'application/json'
        elif self.headers.get('Content-Length', '0') != '0':
            return self._send_json(400, {"error": "Unexpected request body."}, no_cache=True)

        upstream = http.client.HTTPConnection('127.0.0.1', int(os.getenv('GATE_PORT') or '8889'), timeout=180)
        try:
            upstream.request(method, target, body=body, headers=headers)
            response = upstream.getresponse()
            if response.headers.get_content_type() == 'application/x-ndjson':
                return self._relay_intelligence_stream(response)
            result = response.read(8 * 1024 * 1024 + 1)
            if len(result) > 8 * 1024 * 1024:
                raise ValueError
        except (ValueError, OSError, http.client.HTTPException):
            return self._send_json(503, {"error": "Intelligence is temporarily unavailable."}, no_cache=True)
        finally:
            upstream.close()
        self.send_response(response.status)
        self.send_header('Content-Type', response.getheader('Content-Type'))
        self.send_header('Content-Length', str(len(result)))
        self.send_header('Cache-Control', 'no-store, private')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if path.startswith('/intelligence/share/'):
            self.send_header('X-Robots-Tag', 'noindex, nofollow, noarchive')
        if response.status == 302:
            self.send_header('Location', '/?view=intelligence')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(result)

    def _relay_intelligence_stream(self, response):
        # read1 returns the bytes available now, including queue heartbeats.
        # A regular read(size) may wait for a whole buffer on chunked input.
        try:
            self.send_response(response.status)
            self.send_header('Content-Type', 'application/x-ndjson')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('Cache-Control', 'no-store, no-transform, private')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Connection', 'close')
            self.end_headers()
            while block := response.read1(16384):
                self.wfile.write(block)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            # Headers are already on the wire. The UI detects missing done.
            pass
        finally:
            response.close()

    def _proxy_stripe_request(self, method: str):
        """Forward bounded payment requests to the public local Flask gate.

        Stripe signatures cover the exact body bytes. Do not parse or reserialize
        webhook JSON, follow redirects, or accept a caller-selected upstream.
        Wallet authentication and all payment authority remain in the gate.
        """
        parsed = urlsplit(self.path)
        allowed = {
            '/api/payments/stripe/checkout': 'POST',
            '/api/payments/stripe/status': 'GET',
            '/api/payments/stripe/webhook': 'POST',
        }
        if parsed.path not in allowed:
            return self._send_json(404, {"error": "Not found"}, no_cache=True)
        if allowed[parsed.path] != method:
            return self._send_json(405, {"error": "Method not allowed"}, no_cache=True)
        if len(self.path) > 2048 or self.headers.get('Transfer-Encoding'):
            return self._send_json(400, {"error": "Invalid payment request"}, no_cache=True)
        raw = b''
        if method == 'POST':
            limit = 262144 if parsed.path.endswith('/webhook') else 4096
            try:
                length = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                length = -1
            content_type = str(self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
            if length <= 0 or content_type != 'application/json':
                return self._send_json(400, {"error": "Invalid payment request"}, no_cache=True)
            if length > limit:
                return self._send_json(413, {"error": "Payment request too large"}, no_cache=True)
            previous_timeout = self.connection.gettimeout()
            try:
                deadline = time.monotonic() + 5.0
                chunks = []
                remaining = length
                while remaining:
                    read_timeout = deadline - time.monotonic()
                    if read_timeout <= 0:
                        raise TimeoutError('Payment body read timed out')
                    self.connection.settimeout(read_timeout)
                    # read1 performs at most one underlying read. A buffered
                    # read(length) can reset the socket timeout for every byte
                    # supplied by a slow client and exceed the total deadline.
                    chunk = self.rfile.read1(min(remaining, 65536))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                raw = b''.join(chunks)
            except (OSError, ValueError):
                return self._send_json(400, {"error": "Invalid payment request"}, no_cache=True)
            finally:
                try:
                    self.connection.settimeout(previous_timeout)
                except OSError:
                    self.close_connection = True
            if len(raw) != length:
                return self._send_json(400, {"error": "Incomplete payment request"}, no_cache=True)
        headers = {'Content-Type': 'application/json'}
        for name in ('X-AXGT-Auth-Token', 'Stripe-Signature', 'Origin', 'Host'):
            value = self.headers.get(name)
            if value:
                if len(value) > 8192:
                    return self._send_json(400, {"error": "Invalid payment headers"}, no_cache=True)
                headers[name] = value
        upstream = None
        try:
            port = int(os.getenv('GATE_PORT') or '8889')
            upstream = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
            target = parsed.path + ('?' + parsed.query if parsed.query else '')
            upstream.request(method, target, body=raw if method == 'POST' else None, headers=headers)
            response = upstream.getresponse()
            body = response.read(65537)
            if len(body) > 65536:
                raise ValueError('oversized upstream response')
            payload = json.loads(body)
            if not isinstance(payload, dict) or not 200 <= response.status <= 599:
                raise ValueError('invalid upstream response')
            return self._send_json(response.status, payload, no_cache=True)
        except (OSError, ValueError, http.client.HTTPException):
            # Never include credentials, request bodies or provider diagnostics.
            return self._send_json(503, {"error": "Card payments temporarily unavailable"}, no_cache=True)
        finally:
            if upstream is not None:
                upstream.close()

    def _read_json_body(self) -> dict:
        try:
            content_length = int(self.headers.get('Content-Length') or '0')
        except ValueError:
            content_length = 0
        raw = self.rfile.read(content_length) if content_length > 0 else b''
        try:
            return json.loads(raw.decode('utf-8') or '{}')
        except Exception:
            return {}

    def _read_bounded_json_body(
        self, max_bytes: int, *, read_timeout_seconds: float | None = None
    ) -> tuple[dict, str | None]:
        """Consume a small JSON request body or force the connection closed.

        Reading an accepted Content-Length in full is important on HTTP/1.1:
        otherwise an early response leaves those bytes to be parsed as the next
        request.  Oversized or unframed bodies are not drained indefinitely;
        their connection is closed so residual bytes cannot be reused.
        """
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return {}, "invalid"
        try:
            content_length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self.close_connection = True
            return {}, "invalid"
        if content_length < 0:
            self.close_connection = True
            return {}, "invalid"
        if content_length > max(0, int(max_bytes)):
            self.close_connection = True
            return {}, "too_large"
        previous_timeout = None
        timeout_changed = False
        try:
            if read_timeout_seconds is not None:
                previous_timeout = self.connection.gettimeout()
                self.connection.settimeout(max(0.1, float(read_timeout_seconds)))
                timeout_changed = True
            raw = self.rfile.read(content_length) if content_length else b""
        except (OSError, TimeoutError, socket.timeout, ValueError):
            self.close_connection = True
            return {}, "invalid"
        finally:
            if timeout_changed:
                try:
                    self.connection.settimeout(previous_timeout)
                except OSError:
                    self.close_connection = True
        if len(raw) != content_length:
            self.close_connection = True
            return {}, "invalid"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, RecursionError):
            return {}, "invalid"
        if not isinstance(payload, dict):
            return {}, "invalid"
        return payload, None

    def _handle_files_request(self, method: str):
        """Authenticated streaming proxy for /api/files/* to the wallet's desktop file agent."""
        if _file_transfer is None or not _file_transfer.files_enabled():
            self.close_connection = True
            return self._send_json(503, {'ok': False, 'error': 'File transfer unavailable'})
        pu = urlsplit(self.path)
        suffix = pu.path[len('/api/files/'):]
        route = _file_transfer.ROUTES.get(suffix)
        if not route or route[0] != method:
            self.close_connection = True
            return self._send_json(404, {'ok': False, 'error': 'Unknown file route'})

        wallet = _extract_wallet_from_path_and_headers(self.path, self.headers)
        if not wallet or not validate_wallet_address(wallet):
            self.close_connection = True
            return self._send_json(403, {'ok': False, 'error': 'Valid wallet address required'})
        auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
        if not auth_token or not _is_auth_token_valid(auth_token, wallet):
            self.close_connection = True
            return self._send_json(403, {'ok': False, 'error': 'Invalid or expired auth token'})
        status = get_wallet_access_status(wallet, consume_usage=False)
        if not status.get('verified'):
            self.close_connection = True
            return self._send_json(403, {'ok': False, 'error': status.get('reason') or 'Access denied'})

        files_session_id = _optional_session_id(
            (parse_qs(pu.query).get('session_id') or [None])[0]
            or self.headers.get('X-AXGT-Session-ID')
        )
        target, err = _file_transfer.resolve_target_for_wallet(
            wallet.strip().lower(), session_id=files_session_id
        )
        if err:
            self.close_connection = True
            return self._send_json(409, {'ok': False, 'error': err})

        agent_path = _file_transfer.build_agent_url(suffix, pu.query)
        try:
            content_length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            content_length = 0
        try:
            status_code, resp_headers, body_iter = _file_transfer.proxy_to_agent(
                target,
                method,
                agent_path,
                self.headers,
                content_length=content_length,
                body_read=self.rfile.read if method == 'PUT' else None,
            )
        except Exception as exc:
            logger.warning("files proxy failed for %s: %s", mask_wallet_address(wallet), exc)
            self.close_connection = True
            return self._send_json(502, {'ok': False, 'error': 'Desktop file agent unreachable'})

        self.send_response(status_code)
        for name, value in resp_headers:
            self.send_header(name, value)
        # CORS on the success relay: error paths go through _send_json which
        # already emits these, but this hand-rolled relay must add them too or
        # the browser rejects successful cross-origin responses from the
        # direct file plane (files-tls on the public IP).
        cors = cors_origin_for_request(
            self.headers.get("Origin"),
            self.headers.get("Host"),
            _allow_any,
            _allowlist,
        )
        if cors:
            self.send_header('Access-Control-Allow-Origin', cors)
            self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Credentials', 'true')
            self.send_header(
                'Access-Control-Expose-Headers',
                'Content-Length, Content-Range, Accept-Ranges, ETag')
        # Same one-request-per-worker rule as _send_json: the relay must not
        # leave this forked worker parked on a proxy keep-alive.
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        try:
            for chunk in body_iter:
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # Browser paused/aborted; Range requests let it resume on a new connection.
            pass
        _probe_open_db_connections(self.path)

    def do_PUT(self):
        request_path = urlsplit(self.path).path
        self._observe_request_gpc_early(request_path)
        if request_path.startswith('/api/files/'):
            return self._handle_files_request('PUT')
        self.send_error(405, "Method Not Allowed")

    def do_PATCH(self):
        if self.path.startswith('/api/intelligence/'):
            return self._proxy_intelligence('PATCH')
        self.send_error(501, "Unsupported method")

    def do_DELETE(self):
        if self.path.startswith('/api/intelligence/'):
            return self._proxy_intelligence('DELETE')
        self.send_error(501, "Unsupported method")

    def do_POST(self):
        from urllib.parse import urlsplit

        pu = urlsplit(self.path)
        ponly = pu.path
        self._observe_request_gpc_early(ponly)
        if ponly == "/api/auth/account":
            # Early refusals may leave an unread request body.
            self.close_connection = True
            return self._account_request()
        if ponly.startswith('/api/intelligence/'):
            return self._proxy_intelligence('POST')
        if ponly.startswith('/api/x-attribution/handoff/') or ponly in ('/attribution/entry', '/attribution/callback'):
            return self._handle_handoff_request('POST')
        if ponly.startswith('/api/payments/stripe/'):
            return self._proxy_stripe_request('POST')
        peer_ip = self.client_address[0] if getattr(self, "client_address", None) else None
        client_ip = client_ip_for_rate_limit(peer_ip, self.headers.get("X-Forwarded-For"))

        if ponly == '/api/x-attribution/consent':
            if x_capi is None:
                return self._send_json(503, {"ok": False, "error": "Consent store unavailable"}, no_cache=True)
            context_token = self.headers.get("X-AxonOS-Attribution")
            if len(str(context_token or "")) > 2048:
                return self._send_json(400, {"ok": False, "error": "Invalid consent headers"}, no_cache=True)
            gpc = gpc_signal_active(self.headers.get("Sec-GPC"))
            gpc_fenced = False
            gpc_rate_admitted = False
            gpc_hint_allowed = True
            if gpc and context_token:
                # Observe GPC before reading/parsing the body so malformed or
                # slow stale frontend requests cannot preserve queued sharing.
                privacy_key = x_capi.privacy_signal_rate_key(context_token)
                if privacy_key:
                    self._x_capi_privacy_cors = True
                    gpc_rate_admitted = True
                    gpc_hint_allowed = self._x_capi_privacy_rate_allowed(
                        privacy_key
                    )
                    gpc_fenced = bool(
                        x_capi.observe_privacy_signal_nonblocking(
                            context_token, emit_hint=gpc_hint_allowed
                        )
                    )
            data, body_error = self._read_bounded_json_body(
                2048, read_timeout_seconds=2.0
            )
            if body_error:
                return self._send_json(
                    413 if body_error == "too_large" else 400,
                    {"ok": False, "error": "Invalid consent request body"},
                    no_cache=True,
                )
            content_type = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json" or not self.headers.get("Content-Length"):
                return self._send_json(400, {"ok": False, "error": "Invalid request body"}, no_cache=True)
            if (
                len(str(self.headers.get("X-AxonOS-CSRF") or "")) > 128
                or len(str(self.headers.get("X-AxonOS-Landing-Click") or "")) > 512
            ):
                return self._send_json(400, {"ok": False, "error": "Invalid consent headers"}, no_cache=True)
            privacy_key = x_capi.privacy_action_rate_key(
                context_token=context_token,
                csrf_token=self.headers.get("X-AxonOS-CSRF"),
                action=data.get("action"),
                origin=self.headers.get("Origin"),
                gpc=gpc,
            )
            if privacy_key:
                self._x_capi_privacy_cors = True
                if not gpc_rate_admitted:
                    gpc_hint_allowed = self._x_capi_privacy_rate_allowed(
                        privacy_key
                    )
                if not gpc_fenced:
                    gpc_fenced = bool(
                        x_capi.observe_privacy_signal_nonblocking(
                            context_token, emit_hint=gpc_hint_allowed
                        )
                    )
            elif not self._x_capi_rate_allowed("consent", client_ip):
                return self._send_json(429, {"ok": False, "error": "Rate limit exceeded"}, no_cache=True)
            if not self._x_capi_live_transport_allowed():
                return self._send_json(400, {"ok": False, "error": "HTTPS is required"}, no_cache=True)
            result, status_code = x_capi.update_consent(
                context_token=context_token,
                csrf_token=self.headers.get("X-AxonOS-CSRF"),
                action=data.get("action"),
                preference_cookie=self.headers.get("Cookie"),
                twclid=data.get("twclid"),
                landing_twclid=self.headers.get("X-AxonOS-Landing-Click"),
                origin=self.headers.get("Origin"),
                gpc=gpc,
                # Each Websockify child handles one request then exits. Calling
                # the bounded 0.75s Unix RPC directly avoids creating a separate
                # native executor in every fork; the worker listener itself is
                # single-threaded with a bounded listen backlog.
                offload_worker_rpc=False,
            )
            return self._send_json(status_code, result, no_cache=True)

        if ponly == '/api/x-attribution/bind':
            if x_capi is None:
                return self._send_json(503, {"ok": False, "error": "Attribution unavailable"}, no_cache=True)
            context_token = self.headers.get("X-AxonOS-Attribution")
            if len(str(context_token or "")) > 2048:
                return self._send_json(400, {"ok": False, "error": "Invalid attribution context"}, no_cache=True)
            if gpc_signal_active(self.headers.get("Sec-GPC")):
                privacy_key = x_capi.privacy_bearer_rate_key(
                    context_token=context_token,
                    origin=self.headers.get("Origin"),
                )
                if privacy_key:
                    self._x_capi_privacy_cors = True
                    x_capi.observe_privacy_signal_nonblocking(
                        context_token,
                        emit_hint=self._x_capi_privacy_rate_allowed(
                            privacy_key
                        ),
                    )
                elif not self._x_capi_rate_allowed("consent", client_ip):
                    return self._send_json(
                        429, {"ok": False, "error": "Rate limit exceeded"}, no_cache=True
                    )
                if not self._x_capi_live_transport_allowed():
                    return self._send_json(
                        400, {"ok": False, "error": "HTTPS is required"}, no_cache=True
                    )
                result, status_code = x_capi.revoke_for_gpc(
                    context_token,
                    origin=self.headers.get("Origin"),
                    offload_worker_rpc=False,
                ) if x_capi is not None else (
                    {"ok": False, "error": "Consent store unavailable"}, 503
                )
                return self._send_json(status_code, result, no_cache=True)
            if not self._x_capi_live_transport_allowed():
                return self._send_json(503, {"ok": False, "error": "Attribution unavailable"}, no_cache=True)
            data, body_error = self._read_bounded_json_body(
                1024, read_timeout_seconds=2.0
            )
            if body_error:
                return self._send_json(
                    413 if body_error == "too_large" else 400,
                    {"ok": False, "error": "Invalid request body"},
                    no_cache=True,
                )
            content_type = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json" or not self.headers.get("Content-Length"):
                return self._send_json(400, {"ok": False, "error": "Invalid request body"}, no_cache=True)
            wallet = str(data.get("wallet_address") or "").strip().lower()
            if not validate_wallet_address(wallet) or _is_guest_shaped(wallet):
                return self._send_json(400, {"ok": False, "error": "Valid wallet address required"}, no_cache=True)
            if not x_capi.exact_origin_allowed(self.headers.get("Origin")):
                return self._send_json(403, {"ok": False, "error": "Origin not allowed"}, no_cache=True)
            if not self._x_capi_rate_allowed("consent", client_ip):
                return self._send_json(429, {"ok": False, "error": "Rate limit exceeded"}, no_cache=True)
            if not _valid_auth_token_from_path_and_headers(self.path, self.headers, wallet):
                return self._send_json(401, {"ok": False, "error": "Valid auth token required"}, no_cache=True)
            ticket = x_capi.decode_context_ticket(context_token, require_primary=True)
            if (
                ticket is None
                or not x_capi.config_guard_current(x_capi.load_config())
                or x_capi._effective_ticket_state(
                    ticket, x_capi.load_config(), time.time()
                ) != "granted"
            ):
                return self._send_json(409, {"ok": False, "error": "Granted attribution required"}, no_cache=True)
            accepted = _bind_attribution_nonblocking(_authenticated_attribution_context(context_token, wallet, (_auth_token_candidates_from_path_and_headers(self.path, self.headers) or [None])[0], request_headers=self.headers, request_method="POST"), wallet)
            return self._send_json(202, {"ok": True, "accepted": bool(accepted)}, no_cache=True)

        if ponly.startswith('/api/files/'):
            return self._handle_files_request('POST')

        if ponly == '/api/terminal/ticket':
            # Always consume the bounded POST body before an availability or
            # origin response. Leaving it unread corrupts the next HTTP/1.1
            # keep-alive request (for example: '{...}GET /api/session/status').
            data, body_error = self._read_bounded_json_body(
                _MAX_TERMINAL_TICKET_BODY_BYTES
            )
            if body_error:
                status = 413 if body_error == "too_large" else 400
                logger.info(
                    "terminal_ticket outcome=body_rejected reason=%s",
                    body_error,
                )
                return self._send_json(
                    status,
                    {"ok": False, "error": "Invalid terminal ticket request body"},
                    no_cache=True,
                )
            wallet = (data.get("wallet_address") or "").strip()
            if _terminal_gateway is None or not _session_mgr_available:
                logger.warning(
                    "terminal_ticket outcome=unavailable gateway=%s session_manager=%s wallet=%s",
                    _terminal_gateway is not None,
                    _session_mgr_available,
                    mask_wallet_address(wallet),
                )
                return self._send_json(
                    503,
                    {"ok": False, "error": "Web terminal unavailable"},
                    no_cache=True,
                )
            origin = _terminal_origin_for_handler(self)
            if not origin:
                logger.warning(
                    "terminal_ticket outcome=origin_rejected wallet=%s origin_present=%s "
                    "host_present=%s forwarded_proto_present=%s",
                    mask_wallet_address(wallet),
                    bool(self.headers.get("Origin")),
                    bool(self.headers.get("Host")),
                    bool(self.headers.get("X-Forwarded-Proto")),
                )
                return self._send_json(
                    403,
                    {"ok": False, "error": "Exact same-origin request required"},
                    no_cache=True,
                )
            if not wallet or not validate_wallet_address(wallet):
                logger.info("terminal_ticket outcome=wallet_rejected wallet=***")
                return self._send_json(
                    400,
                    {"ok": False, "error": "Valid wallet_address required"},
                    no_cache=True,
                )
            if _rate_limiter is not None and not _rate_limiter.allow(
                f"{client_ip}|terminal-ticket|{wallet.lower()}"
            ):
                logger.warning(
                    "terminal_ticket outcome=rate_limited wallet=%s",
                    mask_wallet_address(wallet),
                )
                return self._send_json(
                    429,
                    {"ok": False, "error": "Rate limit exceeded"},
                    no_cache=True,
                )
            auth_token = _extract_auth_token_from_path_and_headers(
                self.path, self.headers
            )
            if not auth_token or not _is_auth_token_valid(auth_token, wallet.lower()):
                logger.warning(
                    "terminal_ticket outcome=auth_rejected wallet=%s token_present=%s",
                    mask_wallet_address(wallet),
                    bool(auth_token),
                )
                return self._send_json(
                    401,
                    {"ok": False, "error": "Valid auth token required"},
                    no_cache=True,
                )
            try:
                ticket_session_id = _optional_session_id(data.get("session_id"))
                payload = (
                    _terminal_gateway.issue_terminal_ticket(
                        wallet, origin, session_id=ticket_session_id
                    )
                    if ticket_session_id is not None
                    else _terminal_gateway.issue_terminal_ticket(wallet, origin)
                )
            except _terminal_gateway.TerminalGatewayError as exc:
                logger.warning(
                    "terminal_ticket outcome=issue_failed wallet=%s code=%s status=%s",
                    mask_wallet_address(wallet),
                    exc.code,
                    exc.status,
                )
                return self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "error": exc.message,
                        "code": exc.code,
                        "error_code": exc.code,
                    },
                    no_cache=True,
                )
            except Exception as exc:
                logger.error(
                    "terminal_ticket outcome=issue_failed wallet=%s code=internal_error "
                    "error_type=%s",
                    mask_wallet_address(wallet),
                    type(exc).__name__,
                )
                return self._send_json(
                    503,
                    {
                        "ok": False,
                        "error": "Terminal ticket service is temporarily unavailable",
                        "code": "ticket_store_unavailable",
                        "error_code": "ticket_store_unavailable",
                    },
                    no_cache=True,
                )
            logger.info(
                "terminal_ticket outcome=issued wallet=%s",
                mask_wallet_address(wallet),
            )
            return self._send_json(200, payload, no_cache=True)

        if webrtc_service and ponly.startswith("/api/webrtc/"):
            data = self._read_json_body()

            if ponly == "/api/webrtc/session":
                wallet = (data.get("wallet_address") or "").strip()
                if not wallet or not validate_wallet_address(wallet):
                    return self._send_json(400, {"ok": False, "error": "Valid wallet_address required"})
                auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
                if not auth_token or not _is_auth_token_valid(auth_token, wallet):
                    return self._send_json(401, {"ok": False, "error": "Valid auth token required"})
                wn = wallet.lower()
                if not _webrtc_ws_rate_allow(wn, self.headers, client_ip):
                    return self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
                active_compute_id = _active_webrtc_compute_id(wn, data.get("compute_session_id"))
                st, pl = webrtc_service.handle_create_session(
                    wn,
                    True,
                    active_compute_id,
                    data.get("compute_session_id"),
                )
                return self._send_json(st, pl)

            if ponly == "/api/webrtc/offer":
                wallet = (data.get("wallet_address") or "").strip()
                sid = (data.get("session_id") or "").strip()
                if not wallet or not validate_wallet_address(wallet):
                    return self._send_json(400, {"ok": False, "error": "Valid wallet_address required"})
                auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
                if not auth_token or not _is_auth_token_valid(auth_token, wallet):
                    return self._send_json(401, {"ok": False, "error": "Valid auth token required"})
                wn = wallet.lower()
                if not _webrtc_ws_rate_allow(wn, self.headers, client_ip):
                    return self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
                active_compute_id = _active_webrtc_compute_id(wn, data.get("compute_session_id"))
                st, pl = webrtc_service.handle_post_offer(
                    sid,
                    wn,
                    True,
                    active_compute_id,
                    data,
                )
                return self._send_json(st, pl)

            if ponly == "/api/webrtc/ice":
                wallet = (data.get("wallet_address") or "").strip()
                sid = (data.get("session_id") or "").strip()
                if not wallet or not validate_wallet_address(wallet) or not sid:
                    return self._send_json(400, {"ok": False, "error": "wallet_address and session_id required"})
                auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
                if not auth_token or not _is_auth_token_valid(auth_token, wallet):
                    return self._send_json(401, {"ok": False, "error": "Valid auth token required"})
                wn = wallet.lower()
                if not _webrtc_ws_rate_allow(wn, self.headers, client_ip):
                    return self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
                active_compute_id = _active_webrtc_compute_id(wn, data.get("compute_session_id"))
                st, pl = webrtc_service.handle_post_client_ice(
                    sid,
                    wn,
                    True,
                    active_compute_id,
                    data,
                )
                return self._send_json(st, pl)

            if ponly == "/api/webrtc/metrics":
                wallet = (data.get("wallet_address") or "").strip()
                sid = (data.get("session_id") or "").strip()
                if not wallet or not validate_wallet_address(wallet) or not sid:
                    return self._send_json(400, {"ok": False, "error": "wallet_address and session_id required"})
                auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
                if not auth_token or not _is_auth_token_valid(auth_token, wallet):
                    return self._send_json(401, {"ok": False, "error": "Valid auth token required"})
                st, pl = webrtc_service.handle_post_client_metrics(sid, wallet.lower(), True, data)
                return self._send_json(st, pl)

            if ponly == "/api/webrtc/close":
                wallet = (data.get("wallet_address") or "").strip()
                sid = (data.get("session_id") or "").strip()
                if not wallet or not validate_wallet_address(wallet) or not sid:
                    return self._send_json(400, {"ok": False, "error": "wallet_address and session_id required"})
                auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
                if not auth_token or not _is_auth_token_valid(auth_token, wallet):
                    return self._send_json(401, {"ok": False, "error": "Valid auth token required"})
                st, pl = webrtc_service.handle_close(sid, wallet.lower(), True)
                return self._send_json(st, pl)

            return self._send_json(404, {"ok": False, "error": "Unknown WebRTC path"})

        # ---- Session / Queue write endpoints ----
        if _session_mgr_available and ponly == '/api/session/claim':
            data = self._read_json_body()
            wallet_address = (data.get('wallet_address') or '').strip()
            requested_profile = (data.get('requested_profile') or '').strip() or None
            requested_template_raw = data.get('requested_template')
            if requested_template_raw is not None and not isinstance(requested_template_raw, str):
                return self._send_json(400, {
                    'granted': False,
                    'error': 'requested_template must be a string',
                })
            requested_template = (requested_template_raw or '').strip() or None
            raw_storage_gb = data.get('requested_storage_gb')
            requested_storage_gb = None
            if raw_storage_gb is not None:
                try:
                    requested_storage_gb = min(500, max(10, int(raw_storage_gb)))
                except (TypeError, ValueError):
                    requested_storage_gb = None
            resume_only_raw = data.get('resume_only', False)
            if not isinstance(resume_only_raw, bool):
                return self._send_json(400, {
                    'granted': False,
                    'error': 'resume_only must be a JSON boolean',
                })
            resume_only = resume_only_raw is True
            expected_session_id = data.get('expected_session_id')
            if resume_only and (
                isinstance(expected_session_id, bool)
                or not isinstance(expected_session_id, int)
                or expected_session_id <= 0
            ):
                return self._send_json(400, {
                    'granted': False,
                    'error': 'A positive integer expected_session_id is required when resume_only is true',
                })
            # Non-resume exact reattach: the viewer names one of the wallet's
            # concurrent sessions and must get that row or a clean mismatch.
            if expected_session_id is not None and (
                isinstance(expected_session_id, bool)
                or not isinstance(expected_session_id, int)
                or expected_session_id <= 0
            ):
                return self._send_json(400, {
                    'granted': False,
                    'error': 'expected_session_id must be a positive integer',
                })
            # Additional concurrent session for a wallet that already owns one.
            # Only an explicit JSON true opts in; legacy clients keep reattach.
            new_session_raw = data.get('new_session', False)
            if not isinstance(new_session_raw, bool):
                return self._send_json(400, {
                    'granted': False,
                    'error': 'new_session must be a JSON boolean',
                })
            new_session = new_session_raw is True
            if new_session and (resume_only or expected_session_id is not None):
                return self._send_json(400, {
                    'granted': False,
                    'error': (
                        'new_session cannot be combined with resume_only or '
                        'expected_session_id'
                    ),
                })
            launch_request_id_raw = data.get('launch_request_id')
            launch_request_id = validate_launch_request_id(launch_request_id_raw)
            if new_session and launch_request_id is None:
                return self._send_json(400, {
                    'granted': False,
                    'error': (
                        'new_session requires a 32-128 character URL-safe '
                        'launch_request_id'
                    ),
                })
            if not new_session and launch_request_id_raw is not None:
                return self._send_json(400, {
                    'granted': False,
                    'error': 'launch_request_id is only valid when new_session is true',
                })
            # Fail closed: only an explicit JSON boolean true opts into a
            # headless SSH session (the string "false" must remain false).
            requested_ssh = data.get('requested_ssh') is True
            ssh_pubkey = None
            if requested_ssh:
                ssh_pubkey = validate_ssh_public_key(data.get('ssh_pubkey'))
                if not ssh_pubkey:
                    return self._send_json(400, {'granted': False, 'error': 'A valid SSH public key is required for SSH access'})
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {'granted': False, 'error': 'Valid wallet_address required'})
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            token_ok = _is_auth_token_valid(auth_token, wallet_address) if auth_token else False
            if token_ok is None:
                # Not a credential problem: the session DB is unreachable. Say
                # so instead of a generic denial.
                return self._send_json(503, {
                    'granted': False,
                    'retryable': True,
                    'reason': 'Session DB unavailable. Nothing was changed; retry in a moment.',
                })
            if not token_ok:
                return self._send_json(401, {'granted': False, 'error': 'Valid auth token required'})
            result = try_claim_session(
                wallet_address,
                requested_profile=requested_profile,
                requested_template=requested_template,
                requested_ssh=requested_ssh,
                ssh_pubkey=ssh_pubkey,
                resume_only=resume_only,
                expected_session_id=expected_session_id,
                requested_storage_gb=requested_storage_gb,
                new_session=new_session,
                launch_request_id=launch_request_id,
                attribution_context=_authenticated_attribution_context(_request_attribution_context(self.headers), wallet_address, auth_token, request_headers=self.headers, request_method="POST"),
            )
            if launch_request_id is not None:
                # Echo only an application-validated key, allowing a browser to
                # distinguish this authoritative result from a proxy failure.
                result = dict(result)
                result.setdefault('launch_request_id', launch_request_id)
                result.setdefault('launch_request_consumed', False)
            return self._send_json(200, result)

        if _session_mgr_available and ponly == '/api/session/heartbeat':
            data = self._read_json_body()
            wallet_address = (data.get('wallet_address') or '').strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {'ok': False, 'error': 'Valid wallet_address required'})
            # Auth: wallet token (browser) OR per-session files_key (runtime daemon).
            # Optional daemon presence for diagnostics; never renews a scheduled stop.
            ssh_active = data.get('ssh_active') if isinstance(data.get('ssh_active'), bool) else None
            # session_id: which of the wallet's concurrent sessions this
            # heartbeat keeps alive and bills. Browser viewers send the session
            # they are attached to; the container daemon is resolved from its
            # per-session files_key.
            session_id = data.get('session_id')
            if session_id is not None and (
                isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0
            ):
                return self._send_json(400, {'ok': False, 'error': 'session_id must be a positive integer'})
            # Record that THIS process is serving before session_heartbeat runs
            # the stale sweep. The in-container daemons post here, so this is
            # the process that decides liveness; without a presence stamp a
            # redeploy gap looks like sessions going silent and every live
            # session is reaped ~120s after this listener returns. Stamped
            # inline (no background thread: this process is contractually
            # thread-free) and throttled internally to the liveness interval.
            try:
                _maybe_stamp_gate_liveness()
            except Exception:  # noqa: BLE001 - presence is best-effort
                pass
            session_key = (self.headers.get('X-AXGT-Session-Key') or data.get('session_key') or '').strip()
            if session_key and session_id_for_files_key:
                key_session_id = session_id_for_files_key(wallet_address, session_key)
                if key_session_id is not None:
                    return self._send_json(200, session_heartbeat(
                        wallet_address, ssh_active=ssh_active, session_id=key_session_id
                    ))
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(401, {'ok': False, 'error': 'Valid auth token required'})
            result = session_heartbeat(wallet_address, ssh_active=ssh_active, session_id=session_id)
            return self._send_json(200, result)

        if _session_mgr_available and ponly == '/api/session/release':
            data = self._read_json_body()
            wallet_address = (data.get('wallet_address') or '').strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {'released': False, 'error': 'Valid wallet_address required'})
            expected_session_id = data.get('expected_session_id')
            if expected_session_id is not None and (
                isinstance(expected_session_id, bool)
                or not isinstance(expected_session_id, int)
                or expected_session_id <= 0
            ):
                return self._send_json(400, {
                    'released': False,
                    'error': 'expected_session_id must be a positive integer',
                })
            # Auth: wallet token OR per-session files_key (headless/SSH self-release).
            session_key = (self.headers.get('X-AXGT-Session-Key') or data.get('session_key') or '').strip()
            key_session_id = (
                session_id_for_files_key(wallet_address, session_key)
                if session_key and session_id_for_files_key else None
            )
            if key_session_id is not None:
                # A container's self-release ends ITS session only, never the
                # wallet's other concurrent sessions.
                if expected_session_id is None:
                    expected_session_id = key_session_id
            else:
                # A pagehide sendBeacon cannot attach the tab-scoped guest
                # header. Release alone accepts that guest bearer in JSON; an
                # ordinary wallet can never authenticate through the body.
                body_auth_token = data.get('auth_token')
                guest_body_authenticated = (
                    _is_guest_shaped(wallet_address)
                    and isinstance(body_auth_token, str)
                    and bool(body_auth_token.strip())
                    and _is_auth_token_valid(body_auth_token.strip(), wallet_address)
                )
                if not guest_body_authenticated:
                    auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
                    if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                        return self._send_json(401, {'released': False, 'error': 'Valid auth token required'})
            result = release_session(
                wallet_address,
                expected_session_id=expected_session_id,
            )
            return self._send_json(200, result)

        if _session_mgr_available and ponly == '/api/session/annotate':
            # Owner-editable title/notes so concurrent sessions can be told apart.
            data = self._read_json_body()
            wallet_address = (data.get('wallet_address') or '').strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {'ok': False, 'error': 'Valid wallet_address required'})
            session_id = data.get('session_id')
            if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0:
                return self._send_json(400, {'ok': False, 'error': 'session_id must be a positive integer'})
            title = data.get('title')
            notes = data.get('notes')
            if (title is not None and not isinstance(title, str)) or (notes is not None and not isinstance(notes, str)):
                return self._send_json(400, {'ok': False, 'error': 'title and notes must be strings'})
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(401, {'ok': False, 'error': 'Valid auth token required'})
            result = annotate_session(wallet_address, session_id, title=title, notes=notes)
            return self._send_json(200 if result.get('ok') else 409, result)

        if _session_mgr_available and ponly == '/api/session/deadline':
            # Exact-session scheduled stop control.
            data = self._read_json_body()
            wallet_address = (data.get('wallet_address') or '').strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {'ok': False, 'error': 'Valid wallet_address required'})
            session_id = data.get('session_id')
            if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0:
                return self._send_json(400, {'ok': False, 'error': 'session_id must be a positive integer'})
            if 'stop_at' not in data:
                return self._send_json(400, {'ok': False, 'error': 'stop_at is required (null removes the schedule)'})
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(401, {'ok': False, 'error': 'Valid auth token required'})
            result = set_session_deadline(wallet_address, session_id, data['stop_at'])
            return self._send_json(200 if result.get('ok') else 409, result)

        if _session_mgr_available and ponly == '/api/session/restart':
            data = self._read_json_body()
            wallet_address = (data.get('wallet_address') or '').strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {'restarted': False, 'error': 'Valid wallet_address required'})
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(401, {'restarted': False, 'error': 'Valid auth token required'})
            result = restart_desktop_session(wallet_address)
            return self._send_json(200, result)

        if ponly == '/api/auth/grant-gpu-hours':
            data, error = self._read_bounded_json_body(2048, read_timeout_seconds=5)
            if error or self.headers.get_content_type() != 'application/json':
                return self._send_json(400, {"error": "A small JSON grant request is required."})
            result, status = gpu_credit_grants.submit(
                data, self.headers.get("X-AXGT-Auth-Token"), _is_auth_token_valid
            )
            return self._send_json(status, result, no_cache=True)

        if ponly == '/api/auth/guest-invite':
            # Mint a demo invite as an authenticated, approved team member.
            # Authorized by the operator's invite-minter list rather than the
            # admin secret, so handing a prospect a demo never requires an infra
            # credential that also unlocks the ledger and telemetry APIs.
            data = self._read_json_body()
            if not _guest_mode_ready():
                return self._send_json(404, {"ok": False, "error": "Not found"})
            wallet_address = (
                data.get("wallet_address") or self.headers.get('X-Wallet-Address') or ''
            ).strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(
                    400, {"ok": False, "error": "Valid wallet_address required"}
                )
            guest_reject = _guest_rejection(wallet_address, "Minting demo links")
            if guest_reject:
                return self._send_json(guest_reject[0], guest_reject[1])
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(
                    401, {"ok": False, "error": "Valid auth token required"}
                )
            if not guest_mode.can_mint_invites(wallet_address):
                logger.warning(
                    "guest invite mint refused for %s: not an approved minter",
                    mask_wallet_address(wallet_address),
                )
                return self._send_json(403, {
                    "ok": False,
                    "error_code": "not_invite_minter",
                    "error": "This wallet is not approved to create demo links.",
                })
            result = guest_mode.mint_invite(
                label=data.get("label"),
                max_uses=data.get("max_uses", 1),
                session_minutes=data.get("session_minutes"),
                allowed_profiles=data.get("allowed_profiles"),
                allowed_templates=data.get("allowed_templates"),
                ttl_hours=data.get("ttl_hours"),
                created_by=wallet_address.lower(),
            )
            if not result.get("ok"):
                return self._send_json(_guest_redeem_http_status(result), result)
            result["invite_url"] = self._guest_invite_url(result["token"])
            return self._send_json(200, result, no_cache=True)

        if ponly == '/api/auth/guest':
            # Wallet-free demo entry. The invite is the credential; there is no
            # anonymous self-serve path. On success this issues an ordinary,
            # tab-scoped auth token against a synthetic guest address, so every
            # downstream session/heartbeat/expiry path is unchanged.
            # Consume the bounded body BEFORE any availability response: leaving
            # it unread corrupts the next HTTP/1.1 keep-alive request on this
            # connection (the same reason the terminal-ticket route reads first).
            data = self._read_json_body()
            # 404 rather than 403: a disabled feature should not advertise itself.
            if not _guest_mode_ready():
                return self._send_json(404, {"ok": False, "error": "Not found"})
            if _rate_limiter is not None and not _rate_limiter.allow(
                f"{client_ip}|guest-invite"
            ):
                return self._send_json(429, {"ok": False, "error": "Rate limit exceeded"})
            invite_value = data.get("invite") or data.get("invite_token") or ""
            attempt_value = data.get("attempt_id")
            # Require the stable retry key before consuming an invite. It is
            # the only way to recover the same identity after a post-commit
            # credit/auth failure.
            if not isinstance(invite_value, str) or not isinstance(attempt_value, str):
                return self._send_json(400, {
                    "ok": False,
                    "error_code": "invalid_attempt_id",
                    "error": "invite and attempt_id are required",
                })
            invite = invite_value.strip()
            if not invite or not attempt_value.strip():
                return self._send_json(400, {
                    "ok": False,
                    "error_code": "invalid_attempt_id",
                    "error": "invite and attempt_id are required",
                })

            redemption = guest_mode.redeem_invite(invite, attempt_id=attempt_value)
            if not redemption.get("ok"):
                return self._send_json(
                    _guest_redeem_http_status(redemption), redemption
                )

            guest_address = redemption["guest_address"]
            credit = guest_mode.grant_guest_credit(
                guest_address,
                redemption["session_minutes"],
                redemption["allowed_profiles"],
                redemption.get("token_hash") or invite,
            )
            if not credit.get("ok"):
                logger.warning(
                    "guest credit failed for %s: %s",
                    guest_mode.mask_guest_identity(guest_address),
                    credit.get("error_code"),
                )
                return self._send_json(503, {
                    "ok": False,
                    "error_code": credit.get("error_code") or "credit_failed",
                    "retryable": True,
                    "error": "Could not start the demo session. Please try again.",
                })

            # Central issuance derives the immutable demo deadline from the
            # authoritative guest row and includes only its fixed API grace.
            try:
                token, ttl = _issue_auth_token(guest_address)
            except Exception as ex:
                logger.warning("guest auth token issue failed: %s", ex)
                return self._send_json(503, {
                    "ok": False,
                    "error_code": "auth_unavailable",
                    "retryable": True,
                    "error": "Auth database unavailable; cannot start the demo session.",
                })

            logger.info(
                "guest session started: %s minutes=%s profiles=%s",
                guest_mode.mask_guest_identity(guest_address),
                redemption["session_minutes"],
                ",".join(redemption["allowed_profiles"]),
            )
            return self._send_json(200, {
                "ok": True,
                "verified": True,
                "guest": True,
                "guest_session": True,
                "wallet_address": guest_address,
                "auth_token": token,
                "auth_token_expires_in_seconds": ttl,
                "guest_remaining_seconds": redemption["remaining_seconds"],
                "guest_warn_seconds": redemption["warn_seconds"],
                "guest_session_minutes": redemption["session_minutes"],
                "guest_expires_at": redemption["expires_at"],
                "allowed_profiles": redemption["allowed_profiles"],
                "allowed_templates": redemption["allowed_templates"],
            })

        if ponly == '/api/auth/test-credit':
            data = self._read_json_body()
            wallet_address = (data.get("wallet_address") or "").strip()
            rail = (data.get("rail") or "").strip().lower()
            request_id = (data.get("request_id") or "").strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(
                    400, {"verified": False, "error": "Valid wallet_address required"}
                )
            guest_reject = _guest_rejection(wallet_address, "Test credit")
            if guest_reject:
                return self._send_json(guest_reject[0], guest_reject[1])
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(
                    401, {"verified": False, "error": "Valid auth token required"}
                )
            result = grant_test_credit(wallet_address, rail, request_id, **({"amount": data["amount"]} if "amount" in data else {}))
            set_cookie = None
            if result.get("verified"):
                try:
                    token, ttl = _issue_auth_token(wallet_address, account=auth_token.startswith("p."))
                    result = dict(result)
                    result["auth_token"] = token
                    result["auth_token_expires_in_seconds"] = ttl
                    set_cookie = _build_auth_cookie(token, ttl)
                except Exception as ex:
                    logger.warning(
                        "Auth token refresh failed for %s: %s",
                        mask_wallet_address(wallet_address),
                        ex,
                    )
            return self._send_json(
                test_credit_http_status(result), result, set_cookie=set_cookie
            )

        if ponly == '/api/auth/verify-deposit':
            if verify_deposit is None:
                return self._send_json(
                    503, {"verified": False, "error": "Deposit verification unavailable"}
                )
            data = self._read_json_body()
            wallet_address = (data.get("wallet_address") or "").strip()
            tx_hash = (data.get("tx_hash") or "").strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(
                    400, {"verified": False, "error": "Valid wallet_address required"}
                )
            if not tx_hash:
                return self._send_json(400, {"verified": False, "error": "tx_hash required"})
            guest_reject = _guest_rejection(wallet_address, "Depositing")
            if guest_reject:
                return self._send_json(guest_reject[0], guest_reject[1])
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(
                    401, {"verified": False, "error": "Valid auth token required"}
                )
            result = verify_deposit(
                authenticated_wallet=wallet_address,
                tx_hash=tx_hash,
                attribution_context=_authenticated_attribution_context(_request_attribution_context(self.headers), wallet_address, auth_token, request_headers=self.headers, request_method="POST"),
            )
            if result.get("verified") or verify_deposit_is_pending(result):
                return self._send_json(200, result)
            return self._send_json(400, result)

        if ponly == '/api/auth/verify-usdc-deposit':
            if verify_usdc_deposit is None:
                return self._send_json(
                    503, {"verified": False, "error": "USDC deposit verification unavailable"}
                )
            data = self._read_json_body()
            wallet_address = (data.get("wallet_address") or "").strip()
            tx_hash = (data.get("tx_hash") or "").strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(
                    400, {"verified": False, "error": "Valid wallet_address required"}
                )
            if not tx_hash:
                return self._send_json(400, {"verified": False, "error": "tx_hash required"})
            guest_reject = _guest_rejection(wallet_address, "Depositing")
            if guest_reject:
                return self._send_json(guest_reject[0], guest_reject[1])
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(
                    401, {"verified": False, "error": "Valid auth token required"}
                )
            result = verify_usdc_deposit(
                authenticated_wallet=wallet_address,
                tx_hash=tx_hash,
                attribution_context=_authenticated_attribution_context(_request_attribution_context(self.headers), wallet_address, auth_token, request_headers=self.headers, request_method="POST"),
            )
            if result.get("verified") or verify_usdc_deposit_is_pending(result):
                return self._send_json(200, result)
            return self._send_json(400, result)

        if ponly == '/api/auth/verify-deposit-auto':
            if verify_deposit_auto is None:
                return self._send_json(
                    503, {"verified": False, "error": "Deposit verification unavailable"}
                )
            data = self._read_json_body()
            wallet_address = (data.get("wallet_address") or "").strip()
            tx_hash = (data.get("tx_hash") or "").strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(
                    400, {"verified": False, "error": "Valid wallet_address required"}
                )
            if not tx_hash:
                return self._send_json(400, {"verified": False, "error": "tx_hash required"})
            guest_reject = _guest_rejection(wallet_address, "Depositing")
            if guest_reject:
                return self._send_json(guest_reject[0], guest_reject[1])
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(
                    401, {"verified": False, "error": "Valid auth token required"}
                )
            result, is_pending = verify_deposit_auto(
                authenticated_wallet=wallet_address,
                tx_hash=tx_hash,
                verify_eth=verify_deposit,
                eth_is_pending=verify_deposit_is_pending,
                verify_usdc=verify_usdc_deposit,
                usdc_is_pending=verify_usdc_deposit_is_pending,
                attribution_context=_authenticated_attribution_context(_request_attribution_context(self.headers), wallet_address, auth_token, request_headers=self.headers, request_method="POST"),
            )
            if result.get("verified") or is_pending:
                return self._send_json(200, result)
            return self._send_json(400, result)

        if ponly == '/api/x402/settle':
            if settle_x402_payment is None:
                return self._send_json(
                    503, {"verified": False, "error": "x402 settlement unavailable"}
                )
            x_payment = self.headers.get('X-PAYMENT') or self.headers.get('PAYMENT-SIGNATURE') or ''
            if not x_payment:
                if payment_required_body is not None:
                    return self._send_json(402, payment_required_body(error="X-PAYMENT header required"))
                return self._send_json(402, {"verified": False, "error": "X-PAYMENT header required"})
            data = self._read_json_body() or {}
            wallet_address = (
                data.get("wallet_address") or self.headers.get('X-Wallet-Address') or ''
            ).strip()
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(
                    400, {"verified": False, "error": "Valid wallet_address required"}
                )
            auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
            if not auth_token or not _is_auth_token_valid(auth_token, wallet_address):
                return self._send_json(
                    401, {"verified": False, "error": "Valid auth token required"}
                )
            result = settle_x402_payment(
                authenticated_wallet=wallet_address,
                x_payment_header=x_payment,
                attribution_context=None,
            )
            extra_headers = None
            if result.get("settlement_tx_hash"):
                import base64 as _b64
                import json as _json
                extra_headers = {
                    'X-PAYMENT-RESPONSE': _b64.b64encode(_json.dumps({
                        "success": True,
                        "txHash": result["settlement_tx_hash"],
                        "network": result.get("deposit_currency", "USDC"),
                    }).encode()).decode()
                }
            if result.get("verified") or verify_usdc_deposit_is_pending(result):
                return self._send_json(200, result, extra_headers=extra_headers)
            return self._send_json(400, result)

        if ponly == '/api/x402/session':
            # One-shot agent loop: pay via x402 (if needed) + claim an SSH session.
            # EIP-3009 authorizes payment, not the caller's SSH key or session.
            # Every claim requires the existing verified wallet bearer as well.
            if not _session_mgr_available:
                return self._send_json(503, {"granted": False, "error": "Session manager unavailable"})
            # Use one sanitized, GPC-aware capability for both authoritative
            # effects created by this browser request.
            request_attribution_context = _request_attribution_context(self.headers)
            # A prepaid balance does not prove ownership. Bind attribution only
            # after token authentication, independently of payment.
            attribution_context = None
            data = self._read_json_body() or {}
            wallet_address = (data.get("wallet_address") or self.headers.get('X-Wallet-Address') or '').strip()
            x_payment = self.headers.get('X-PAYMENT') or self.headers.get('PAYMENT-SIGNATURE') or ''

            # A demo identity has no key to sign a payment with and no SSH path.
            # Refused ahead of the 402 branch so a guest address can never be
            # quoted payment requirements or reach a claim.
            guest_reject = _guest_rejection(wallet_address, "The agent payment API")
            if guest_reject:
                return self._send_json(guest_reject[0], guest_reject[1])

            # 402-before-validation: an unpaid request (no X-PAYMENT) with no
            # prepaid minutes must get a 402 with x402 payment requirements BEFORE
            # we reject a missing/invalid wallet_address or ssh_pubkey. An
            # unauthenticated x402/Bazaar validation probe (e.g. empty body) MUST
            # see 402 Payment Required, not 400.
            wallet_prepaid = False
            if not x_payment and wallet_address and validate_wallet_address(wallet_address):
                _st = get_wallet_access_status(wallet_address, consume_usage=False)
                wallet_prepaid = bool(_st.get("verified") and _st.get("remaining_minutes", 0) > 0)
            if unpaid_session_requires_402 is not None and unpaid_session_requires_402(bool(x_payment), wallet_prepaid):
                if payment_required_body is None:
                    return self._send_json(402, {"granted": False, "error": "Payment required"})
                _xv = (str(data.get('x402_version') or '').strip() or self.headers.get('X-X402-Version'))
                _err = "Payment required: include an X-PAYMENT header or pre-fund the wallet"
                return self._send_json(402, _x402_402_body(_xv, 0.0, _err),
                                       extra_headers=_x402_v2_headers(0.0, _err))

            # Reuse the existing wallet-bound bearer verifier for prepaid
            # reclaim, before any session/SSH state or token can be changed.
            if not wallet_address or not validate_wallet_address(wallet_address):
                return self._send_json(400, {"granted": False, "error": "Valid wallet_address required"})
            wallet_address = wallet_address.lower()
            token = _valid_auth_token_from_path_and_headers(self.path, self.headers, wallet_address)
            if token is False:
                return self._send_json(503, {"granted": False, "retryable": True,
                                            "error": "Session DB unavailable. Nothing was changed; retry in a moment."})
            if not token:
                return self._send_json(401, {"granted": False, "error": "Valid auth token required"})
            attribution_context = None  # Agent x402 sessions are excluded from attribution.
            ssh_pubkey = validate_ssh_public_key(data.get('ssh_pubkey'))
            if not ssh_pubkey:
                return self._send_json(400, {"granted": False, "error": "A valid ssh_pubkey is required for an agent SSH session"})
            requested_profile = (data.get("requested_profile") or '').strip() or None
            settle_result = None
            auth_token = None
            auth_ttl = None
            if x_payment:
                if settle_x402_payment is None:
                    return self._send_json(503, {"granted": False, "error": "x402 settlement unavailable"})
                settle_result = settle_x402_payment(
                    authenticated_wallet=wallet_address,
                    x_payment_header=x_payment,
                    attribution_context=None,
                )
                if not (settle_result.get("verified") or verify_usdc_deposit_is_pending(settle_result)):
                    return self._send_json(400, {"granted": False, "error": settle_result.get("error") or "Payment failed", "payment": settle_result})
                # Recheck after the potentially long confirmation wait. A paid
                # result cannot refresh an expired/revoked login credential.
                token = _valid_auth_token_from_path_and_headers(self.path, self.headers, wallet_address)
                if token is False:
                    return self._send_json(503, {"granted": False, "retryable": True,
                                                "error": "Identity database unavailable after payment verification; retry session claim after recovery",
                                                "payment": settle_result})
                if not token:
                    return self._send_json(401, {"granted": False, "error": "Valid auth token required",
                                                "payment": settle_result})
            claim = try_claim_session(
                wallet_address,
                requested_profile=requested_profile,
                requested_ssh=True,
                ssh_pubkey=ssh_pubkey,
                attribution_context=attribution_context,
            )
            out = dict(claim)
            if claim.get("granted"):
                try:
                    auth_token, auth_ttl = _issue_auth_token(wallet_address, account=token.startswith("p."))
                except Exception:
                    logger.warning("x402/session token issue failed")
            if settle_result is not None:
                out["payment"] = {
                    "verified": settle_result.get("verified"),
                    "credited_minutes": settle_result.get("credited_minutes"),
                    "settlement_tx_hash": settle_result.get("settlement_tx_hash"),
                }
            if auth_token:
                out["auth_token"] = auth_token
                out["auth_token_expires_in_seconds"] = auth_ttl
            extra_headers = None
            if settle_result and settle_result.get("settlement_tx_hash"):
                import base64 as _b64
                import json as _json
                extra_headers = {'X-PAYMENT-RESPONSE': _b64.b64encode(_json.dumps({
                    "success": True,
                    "txHash": settle_result["settlement_tx_hash"],
                    "network": settle_result.get("deposit_currency", "USDC"),
                }).encode()).decode()}
            return self._send_json(200 if claim.get("granted") else 409, out, extra_headers=extra_headers)

        if ponly != '/api/auth/verify-wallet':
            return self.send_error(404, "Not Found")

        # Best-effort rate limiting (per client IP)
        if _rate_limiter is not None:
            client_ip = (self.headers.get("X-Forwarded-For") or self.client_address[0] or "unknown").split(",")[0].strip()
            if not _rate_limiter.allow(client_ip):
                return self._send_json(429, {"verified": False, "error": "Rate limit exceeded"})

        data = self._read_json_body()

        wallet_address = (data.get('wallet_address') or '').strip()
        message = (data.get('message') or '').strip()
        signature_hex = (data.get('signature') or data.get('signature_hex') or '').strip()
        if not wallet_address:
            return self._send_json(400, {'verified': False, 'error': 'wallet_address is required'})
        if not validate_wallet_address(wallet_address):
            return self._send_json(400, {
                'verified': False,
                'error': 'Invalid wallet address format. Must be 0x followed by 40 hex characters.'
            })
        # The guest namespace is reachable only by redeeming an invite.
        if _is_guest_shaped(wallet_address):
            return self._send_json(400, {
                'verified': False,
                'error': 'Invalid wallet address format. Must be 0x followed by 40 hex characters.'
            })
        if not message:
            return self._send_json(400, {'verified': False, 'error': 'message is required'})
        if not signature_hex:
            return self._send_json(400, {'verified': False, 'error': 'signature is required'})

        if not verify_signed_challenge(wallet_address, message, signature_hex):
            logger.warning("Sign-to-verify failed for %s", mask_wallet_address(wallet_address))
            return self._send_json(401, {
                'verified': False,
                'error': 'Wallet signature verification failed.'
            })

        status = get_wallet_access_status(wallet_address, consume_usage=False)
        status["wallet_address"] = wallet_address
        status["guest_invite_minter"] = _can_wallet_mint_guest_invites(wallet_address)
        status["can_grant_gpu_hours"] = gpu_credit_grants.can_grant(wallet_address)
        try:
            token, ttl = _issue_auth_token(wallet_address)
        except Exception as ex:
            logger.warning(
                "Auth token issue failed for %s: %s",
                mask_wallet_address(wallet_address),
                ex,
            )
            return self._send_json(
                503,
                {
                    "verified": False,
                    "error": "Auth database unavailable; cannot complete sign-in.",
                    "wallet_address": wallet_address,
                },
                set_cookie=_clear_auth_cookie(),
            )
        _emit_wallet_verified_nonblocking(
            _authenticated_attribution_context(_request_attribution_context(self.headers), wallet_address, token, request_headers=self.headers, request_method="POST"), wallet_address
        )
        if status.get("verified"):
            status["auth_token"] = token
            status["auth_token_expires_in_seconds"] = ttl
            logger.info("Wallet verified (prepaid): %s", mask_wallet_address(wallet_address))
            return self._send_json(200, status, set_cookie=_build_auth_cookie(token, ttl))
        denied = dict(status)
        denied["verified"] = False
        denied["error"] = status.get("reason") or "No access available for this wallet"
        denied["auth_token"] = token
        denied["auth_token_expires_in_seconds"] = ttl
        logger.info("Wallet signed in, no prepaid credit: %s", mask_wallet_address(wallet_address))
        return self._send_json(200, denied, set_cookie=_build_auth_cookie(token, ttl))

    def _terminal_do_proxy(self, target, context):
        """Proxy validated framed terminal traffic without shared target state."""
        agent_buffer = bytearray()
        browser_pending = False
        revalidate_every = _terminal_gateway.revalidate_interval_seconds()
        presence_every = _terminal_gateway.presence_interval_seconds()
        next_revalidate = time.monotonic() + revalidate_every
        next_presence = time.monotonic() + presence_every

        def send_target(frame):
            target.settimeout(_terminal_gateway.connect_timeout_seconds())
            try:
                target.sendall(frame)
            finally:
                target.settimeout(None)

        while True:
            read_list = [self.request]
            # Apply backpressure at the private socket when browser output is
            # pending instead of growing an unbounded gateway queue.
            if not browser_pending:
                read_list.append(target)
            write_list = [self.request] if browser_pending else []
            try:
                readable, writable, exceptional = select.select(
                    read_list, write_list, [], 1.0
                )
            except (OSError, ValueError) as exc:
                raise self.CClose(1011, "Terminal transport failed") from exc
            if exceptional:
                raise self.CClose(1011, "Terminal transport failed")

            if self.request in writable:
                browser_pending = self.send_frames()

            if self.request in readable:
                messages, closed = self.recv_frames()
                for message in messages:
                    try:
                        frame = _terminal_gateway.validate_client_frame(message)
                    except _terminal_gateway.TerminalGatewayError as exc:
                        self.send_frames(
                            [_terminal_gateway.encode_frame(
                                "E", json.dumps({"error": exc.message}).encode("utf-8")
                            )]
                        )
                        raise self.CClose(1008, "Invalid terminal frame")
                    send_target(frame)
                if closed:
                    raise self.CClose(closed["code"], closed["reason"])

            if target in readable:
                chunk = target.recv(64 * 1024)
                if not chunk:
                    raise self.CClose(1000, "Terminal agent closed")
                agent_buffer.extend(chunk)
                frames = list(_terminal_gateway.extract_agent_frames(agent_buffer))
                if frames:
                    browser_pending = self.send_frames(frames)

            now = time.monotonic()
            if now >= next_revalidate:
                if not _terminal_gateway.terminal_context_is_authorized(context):
                    self.send_frames(
                        [_terminal_gateway.encode_frame(
                            "E", b'{"error":"Terminal authorization expired"}'
                        )]
                    )
                    raise self.CClose(1008, "Terminal authorization expired")
                next_revalidate = now + revalidate_every
            if now >= next_presence:
                send_target(_terminal_gateway.encode_frame("P"))
                next_presence = now + presence_every

    def _terminal_websocket_client(self, context):
        target = None
        try:
            timeout = _terminal_gateway.connect_timeout_seconds()
            target = _terminal_gateway.connect_terminal_agent(
                context,
                socket.create_connection,
                sleep=time.sleep,
            )
            target.settimeout(timeout)
            target.sendall(_terminal_gateway.agent_handshake_payload(context))
            response_line = _terminal_recv_line(
                target, _terminal_gateway.MAX_HANDSHAKE_LINE
            )
            _terminal_gateway.validate_agent_handshake_response(response_line)
            target.settimeout(None)
            logger.info(
                "Terminal WebSocket started for %s session %s",
                mask_wallet_address(context.wallet_address),
                context.session_id,
            )
            self._terminal_do_proxy(target, context)
        except self.CClose:
            raise
        except Exception as exc:
            logger.warning(
                "Terminal agent connection failed for session %s: %s",
                context.session_id,
                exc,
            )
            try:
                self.send_frames(
                    [_terminal_gateway.encode_frame(
                        "E", b'{"error":"Terminal agent unavailable"}'
                    )]
                )
            except Exception:
                pass
            raise self.CClose(1011, "Terminal agent unavailable")
        finally:
            if target is not None:
                try:
                    target.shutdown(2)
                except Exception:
                    pass
                try:
                    target.close()
                except Exception:
                    pass

    def new_websocket_client(self):
        context = getattr(self, "_terminal_context", None)
        if context is not None:
            return self._terminal_websocket_client(context)
        return super().new_websocket_client()

    def handle_upgrade(self):
        request_path = urlsplit(self.path or "/").path
        self._observe_request_gpc_early(request_path)
        if (
            _terminal_gateway is not None
            and request_path == _terminal_gateway.WEBSOCKET_PATH
        ):
            try:
                # Atomic consume occurs before the public handshake completes
                # and before any private endpoint connection is attempted.
                self._terminal_context = _terminal_context_for_handler(self)
            except Exception as exc:
                status = (
                    exc.status
                    if _terminal_gateway is not None
                    and isinstance(exc, _terminal_gateway.TerminalGatewayError)
                    else 503
                )
                message = (
                    exc.message
                    if _terminal_gateway is not None
                    and isinstance(exc, _terminal_gateway.TerminalGatewayError)
                    else "Web terminal unavailable"
                )
                self.send_error(status, message)
                return
            # Skip ProxyRequestHandler/WebSockifyRequestHandler target plugins:
            # those mutate shared VNC target_host/target_port.  The terminal's
            # request-local target is opened in new_websocket_client instead.
            return super(
                _websockifyserver.WebSockifyRequestHandler, self
            ).handle_upgrade()

        # Diagnostic: confirms the WebSocket upgrade request reached this process (helps debug 1006 in proxy chains)
        logger.info("WebSocket upgrade request received for /websockify (chain reached AxonOS)")
        wallet_address = _extract_wallet_from_path_and_headers(self.path, self.headers)
        if not wallet_address:
            self.send_error(403, "Wallet address required (?wallet=0x... or X-Wallet-Address)")
            return
        if not validate_wallet_address(wallet_address):
            self.send_error(403, "Invalid wallet address format")
            return

        # A local reverse proxy is not proof of wallet ownership. Flask passes
        # its already-validated bearer here; every peer must still authenticate.
        auth_token = _extract_auth_token_from_path_and_headers(self.path, self.headers)
        if not auth_token:
            self.send_error(403, "AXGT auth token required")
            return
        if not _is_auth_token_valid(auth_token, wallet_address):
            self.send_error(403, "Invalid or expired AXGT auth token")
            return

        status = get_wallet_access_status(wallet_address, consume_usage=False)
        if not status.get("verified"):
            reason = status.get("reason") or "Access denied for this wallet"
            self.send_error(403, reason)
            return

        if _session_mgr_available and not is_session_owner(wallet_address):
            self.send_error(403, "Session not owned by this wallet. Claim a session first.")
            return

        logger.info("WebSocket upgrade approved: %s", mask_wallet_address(wallet_address))
        return super().handle_upgrade()

_last_liveness_stamp_at = 0.0


def _maybe_stamp_gate_liveness() -> None:
    """Stamp control-plane presence, at most once per liveness interval.

    Called from the heartbeat handler rather than a background thread: this
    process is contractually thread-free (see the proxy-source contract test),
    and a heartbeat arriving IS the proof that this listener is serving.
    """
    global _last_liveness_stamp_at
    now = time.time()
    if (now - _last_liveness_stamp_at) < gate_liveness_interval_seconds():
        return
    _last_liveness_stamp_at = now
    stamp_gate_liveness()


def main():
    """Run websockify server with wallet gating + same-origin /api/auth/verify-wallet."""
    # Get configuration
    listen_host = (os.getenv('WEBSOCKIFY_HOST') or '0.0.0.0').strip()
    listen_port = int(os.getenv('WEBSOCKIFY_PORT', '6080'))
    target_host = os.getenv('VNC_HOST', 'localhost')
    target_port = int(os.getenv('VNC_PORT', '5901'))
    web_dir = os.getenv('NOVNC_WEB_DIR', '/usr/share/novnc')
    
    # Measure the previous gate's downtime BEFORE serving any heartbeat. This
    # process runs the stale sweep (the in-container daemons post here), so
    # without this it reaps on raw wall-clock and ends every live session ~120s
    # after a redeploy.
    if _session_mgr_available:
        try:
            prime_gate_liveness()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not measure prior gate downtime: %s", exc)

    logger.info(f"Starting Websockify on {listen_host}:{listen_port}")
    logger.info(f"Target: {target_host}:{target_port}")
    logger.info(
        "AXGT gate enabled: /api/auth/{challenge,verify-wallet,wallet-status} "
        "served on same origin; WebSocket upgrades require wallet + auth token"
    )

    # Create and run the proxy (listen_host so tunnel/cloudflared can reach localhost:6080)
    proxy_kw = dict(
        RequestHandlerClass=AxonOSProxyRequestHandler,
        listen_port=listen_port,
        target_host=target_host,
        target_port=target_port,
        web=web_dir,
    )
    try:
        proxy_kw["listen_host"] = listen_host
        server = websockify.WebSocketProxy(**proxy_kw)
    except TypeError:
        # Older websockify package may not support listen_host
        server = websockify.WebSocketProxy(**{k: v for k, v in proxy_kw.items() if k != "listen_host"})
    
    server.start_server()

if __name__ == '__main__':
    main()
