#!/usr/bin/env python3
"""AXGT Gate Server - API helper implementation."""

import os
import re
import sys
import logging
import json
import math
import secrets
import socket
import time
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from flask import Flask, Response, g, request, jsonify, render_template, send_from_directory, stream_with_context
from flask_cors import CORS

try:
    from . import stripe_payments, funding_ledger, intelligence
except ImportError:
    import stripe_payments
    import funding_ledger
    import intelligence

conversation_rpc = intelligence.conversation_rpc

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

# Optional attribution helpers never issue credentials or settle payments.
try:
    from axonos_gate import x_capi_handoff_http as handoff_http, x_capi_human
except ImportError:
    import x_capi_handoff_http as handoff_http
    import x_capi_human

try:
    from axonos_gate import x_capi
except ImportError:
    try:
        import x_capi
    except Exception:
        x_capi = None
except Exception:
    x_capi = None

# Add /axonos_gate to path for imports
_script_dir = os.path.dirname(os.path.abspath(__file__))
if '/axonos_gate' not in sys.path:
    sys.path.insert(0, '/axonos_gate')

# Import our modules
try:
    from agentlink_verifier import verify_agentlink_header
except ImportError:
    try:
        from axonos_gate.agentlink_verifier import verify_agentlink_header
    except ImportError:
        def verify_agentlink_header(*args, **kwargs):
            return {"verified": False, "reason": "import_failed"}

try:
    from axgt_verifier import (
        get_challenge_message,
        get_challenge_ttl_seconds,
        get_credit_policy,
        get_wallet_access_status,
        intelligence_public_access,
        intelligence_wallet_allowed,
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
            intelligence_public_access,
            intelligence_wallet_allowed,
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


def _authenticated_attribution_context(context_token, wallet_address, original_token=None):
    """Capture request authority; revalidate only in optional post-commit work."""
    try:
        if x_capi is None or not x_capi.load_config().producer_ready or not context_token:
            return None
        if request.path.startswith('/api/x402/') or _is_guest_shaped(wallet_address):
            return None
        # Capture exactly one presented bearer; no later cookie/current-token
        # fallback. A rejected first candidate conservatively loses attribution.
        candidates = _gate_auth_token_candidates() if original_token is None else [original_token]
        token = candidates[0] if candidates else None
        wallet = str(wallet_address or '').strip().lower()
        owner = handoff_http.trusted_browser_owner_hash(request.headers, request.method)
        return x_capi.authenticated_context(context_token, wallet,
            lambda: x_capi_human.authorize_exact_bearer(token, wallet, _gate_pg_get_connection),
            browser_owner_hash=owner)
    except Exception:
        return None


def _request_attribution_context():
    """Return a bounded context unless this request carries authoritative GPC."""
    try:
        if x_capi is None:
            return None
        gpc = gpc_signal_active(request.headers.get("Sec-GPC"))
        if gpc and request.environ.get("axonos.x_capi_gpc_observed") is True:
            return None
        return x_capi.business_context_or_none(
            request.headers.get("X-AxonOS-Attribution"),
            gpc=gpc,
        )
    except Exception:
        return None

try:
    from session_manager import (
        get_active_session,
        get_active_desktop_session_for_wallet,
        get_single_active_desktop_session,
        heartbeat as session_heartbeat,
        is_session_owner,
        release_session,
        refresh_webrtc_agent_capability,
        restart_desktop_session,
        session_status,
        session_id_for_files_key,
        annotate_session,
        set_session_deadline,
        try_claim_session,
        validate_launch_request_id,
        validate_session_files_key,
        validate_webrtc_agent_identity,
    )
    _session_mgr_available = True
except ImportError:
    try:
        from axonos_gate.session_manager import (
            get_active_session,
            get_active_desktop_session_for_wallet,
            get_single_active_desktop_session,
            heartbeat as session_heartbeat,
            is_session_owner,
            release_session,
            refresh_webrtc_agent_capability,
            restart_desktop_session,
            session_status,
            session_id_for_files_key,
            annotate_session,
            set_session_deadline,
            try_claim_session,
            validate_launch_request_id,
            validate_session_files_key,
            validate_webrtc_agent_identity,
        )
        _session_mgr_available = True
    except ImportError:
        _session_mgr_available = False
        get_active_desktop_session_for_wallet = None
        session_id_for_files_key = None
        get_single_active_desktop_session = None
        refresh_webrtc_agent_capability = None
        validate_webrtc_agent_identity = None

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

_files_connection_class = None
if _file_transfer is not None:
    try:
        _files_connection_class = _file_transfer.gevent_connection_class()
    except ImportError:
        _files_connection_class = None

_webrtc_sig_limiter = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class _SensitiveQueryLogFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact_terminal_websocket_query(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_terminal_websocket_query(v) for v in record.args)
        return True


logging.getLogger("werkzeug").addFilter(_SensitiveQueryLogFilter())

app = Flask(__name__)
# CORS: default is same-origin (no wildcard). For unusual deployments, set AXGT_CORS_ORIGINS
# to "*" or a comma-separated list of allowed origins.
_allow_any, _allowlist = parse_cors_allowlist(os.getenv("AXGT_CORS_ORIGINS"))
# Keep flask-cors installed but don't let it default to "*".
CORS(app, resources={r"/api/*": {"origins": []}})

_WEBRTC_AGENT_PATHS = {
    "/api/webrtc/agent/next",
    "/api/webrtc/agent/row",
    "/api/webrtc/agent/answer",
    "/api/webrtc/agent/fail",
    "/api/webrtc/agent/refresh",
}

_CAPI_EXACT_PATHS = frozenset({
    "/api/auth/verify-wallet",
    "/api/auth/verify-deposit",
    "/api/auth/verify-usdc-deposit",
    "/api/auth/verify-deposit-auto",
    "/api/session/claim",
    "/api/x402/access",
    "/api/x402/settle",
    "/api/x402/session",
    "/api/x-attribution/status",
    "/api/x-attribution/consent",
    "/api/x-attribution/bind",
}) | handoff_http.PATHS


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or ("true" if default else "false")).strip().lower()
    return raw in ("1", "true", "yes", "on")


@app.before_request
def _observe_gpc_before_route_dispatch():
    """Honor a presented lifecycle before any method or route rejection."""
    try:
        if x_capi is None or not gpc_signal_active(
            request.headers.get("Sec-GPC")
        ):
            return None
        # This hook is deliberately registered before every listener and route
        # restriction. Flask stops running before_request handlers after the
        # first response, and privacy must not depend on later admission --
        # including for the attribution namespace itself.
        request.environ["axonos.x_capi_gpc_observed"] = True
        context_token = request.headers.get("X-AxonOS-Attribution")
        if not context_token or len(str(context_token)) > 2048:
            return None
        x_capi.observe_business_gpc_nonblocking(context_token)
    except Exception:
        # Privacy observation is fail-closed for conversion context (the
        # marker above remains set) but fail-open for the core request path.
        pass
    return None


@app.before_request
def _reject_capi_path_parameter_aliases():
    """Do not let Flask's static catch-all preflight malformed API aliases."""
    path = request.path
    if handoff_http.is_handoff_target(path):
        return None  # The strict handoff dispatcher owns all of its aliases.
    if any(path.startswith(canonical + ";") for canonical in _CAPI_EXACT_PATHS):
        return jsonify({"ok": False, "error": "Not found"}), 404
    return None


@app.before_request
def _restrict_internal_agent_listener():
    """Keep agent APIs off public 8889/6080 and public APIs off internal 8890."""
    agent_only = _env_truthy("GATE_AGENT_ONLY")
    agent_api_enabled = _env_truthy("GATE_AGENT_API_ENABLED")
    is_agent_path = request.path in _WEBRTC_AGENT_PATHS
    if agent_only and not is_agent_path:
        return jsonify({"ok": False, "error": "Not found"}), 404
    # Never allow these routes on a mixed/public listener, even if an operator
    # accidentally leaves GATE_AGENT_API_ENABLED=true in the shared .env.
    if is_agent_path and not (agent_only and agent_api_enabled):
        return jsonify({"ok": False, "error": "Not found"}), 404
    return None

@app.before_request
def _dispatch_handoff_before_route():
    # Flask routing has already decoded PATH_INFO and may otherwise redirect or
    # emit a generic 405. Reject aliases and every unsupported method through
    # the same privacy-safe adapter before invoking a routed view.
    target = _handoff_raw_target()
    if handoff_http.is_handoff_target(target) or handoff_http.is_handoff_target(request.path):
        return _handoff_dispatch()
    return None


_rate_limiter = get_rate_limiter_from_env()
_card_checkout_limiter = SimpleRateLimiter(limit=10, window_seconds=60)
_x_capi_rate_limiter = get_x_capi_rate_limiter()
_x_capi_status_global_limiter = get_x_capi_global_rate_limiter("status")
_x_capi_consent_global_limiter = get_x_capi_global_rate_limiter("consent")
_x_capi_privacy_rate_limiter = get_x_capi_privacy_rate_limiter()
if x_capi is not None:
    # Populate immutable key objects in the long-lived parent. Flask workers
    # reuse them; forked Websockify children inherit them without secret-file
    # I/O on attacker-controlled bearer requests.
    x_capi.preload_context_keyring()

NOVNC_WEB_DIR = Path('/usr/share/novnc')

# Postgres-backed auth tokens (shared across backends via AXGT_CHALLENGE_DB_URL)
_AUTH_TOKEN_TTL = int(os.getenv("AXGT_AUTH_TOKEN_TTL_SECONDS", "300").strip() or "300") or 300
_AUTH_TABLE = "axgt_auth_tokens"
_gate_pg_init_done = False
_gate_pg_init_lock = threading.Lock()


def _auth_cookie_name() -> str:
    return (os.getenv("AXGT_AUTH_COOKIE_NAME") or "axgt_auth_token").strip()


def _auth_cookie_secure() -> bool:
    raw = (os.getenv("AXGT_AUTH_COOKIE_SECURE") or "true").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _set_gate_auth_cookie(response: Response, token: str, ttl: int) -> Response:
    """Set the reload credential with the same policy as websockify_gate."""
    response.set_cookie(
        _auth_cookie_name(),
        token,
        max_age=max(1, int(ttl)),
        path="/",
        secure=_auth_cookie_secure(),
        httponly=True,
        samesite="Lax",
    )
    return response


def _gate_auth_grace_seconds() -> int:
    raw = (os.getenv("AXGT_AUTH_GRACE_SECONDS") or "15").strip()
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 15


def _gate_auth_rotate_before_expiry_seconds() -> int:
    raw = (os.getenv("AXGT_AUTH_ROTATE_BEFORE_EXPIRY_SECONDS") or "60").strip()
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 60


def _gate_db_url():
    return os.getenv("AXGT_CHALLENGE_DB_URL") or None


def _gate_pg_get_connection():
    url = _gate_db_url()
    if not url:
        return None
    try:
        import psycopg2
        return psycopg2.connect(url)
    except Exception as e:
        logger.warning("Postgres auth token DB connect failed: %s", e)
        return None


def _gate_pg_init_once() -> bool:
    global _gate_pg_init_done
    if not _gate_db_url():
        return False
    with _gate_pg_init_lock:
        if _gate_pg_init_done:
            return True
        conn = _gate_pg_get_connection()
        if not conn:
            return False
        try:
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
            _gate_pg_init_done = True
            return True
        except Exception as e:
            logger.warning("Postgres auth token table init failed: %s", e)
            return False
        finally:
            conn.close()


def _issue_gate_auth_token(wallet_address: str, custom_ttl=None) -> tuple[str, int]:
    now_ts = time.time()
    wallet_norm = (wallet_address or "").strip().lower()
    if not wallet_norm:
        raise RuntimeError("Wallet address required")
    account = bool(g and g.get('axon_account_wallet') == wallet_norm)
    token = ("p." if account else "") + secrets.token_urlsafe(32)
    if _is_guest_shaped(wallet_norm):
        guest_ttl = _gate_guest_auth_ttl_seconds(wallet_norm, now_ts=now_ts)
        if guest_ttl is None:
            raise RuntimeError("Guest auth deadline unavailable or expired")
        requested_ttl = (
            guest_ttl if custom_ttl is None else max(1, int(custom_ttl))
        )
        ttl = min(requested_ttl, guest_ttl)
    else:
        ttl = max(1, int(custom_ttl if custom_ttl is not None else _AUTH_TOKEN_TTL))
    if not _gate_pg_init_once():
        raise RuntimeError("Auth token DB unavailable")
    conn = _gate_pg_get_connection()
    if not conn:
        raise RuntimeError("Auth token DB connect failed")
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {_AUTH_TABLE} WHERE GREATEST(expires_at, grace_until) <= %s",
                (now_ts,),
            )
            grace_until = now_ts + _gate_auth_grace_seconds()
            cur.execute(
                f"""UPDATE {_AUTH_TABLE}
                    SET status = %s,
                        grace_until = GREATEST(expires_at, %s)
                    WHERE wallet_address = %s AND status = %s""",
                ('account_grace' if account else 'grace', grace_until, wallet_norm,
                 'account' if account else 'current'),
            )
            cur.execute(
                f"""INSERT INTO {_AUTH_TABLE}
                    (token, wallet_address, issued_at, expires_at, status, grace_until)
                    VALUES (%s, %s, %s, %s, %s, %s)""",
                (token, wallet_norm, now_ts, now_ts + ttl, 'account' if account else 'current', now_ts + ttl),
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.warning("Postgres auth token insert failed: %s", e)
        raise RuntimeError("Auth token DB write failed") from e
    finally:
        conn.close()
    return token, ttl



def _is_gate_auth_token_valid(token: str, wallet_address: str) -> bool | None:
    """True/False for a checked token; None when the token DB is unreachable
    (falsy, so plain truthiness callers still fail closed)."""
    if not token:
        return False
    now_ts = time.time()
    wallet_norm = (wallet_address or "").strip().lower()
    if not wallet_norm:
        return False
    guest_deadline = None
    if _is_guest_shaped(wallet_norm):
        guest_deadline = _gate_guest_auth_deadline(wallet_norm)
        if guest_deadline is None or now_ts >= guest_deadline:
            return False
    if not _gate_pg_init_once():
        return None
    conn = _gate_pg_get_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT status, expires_at, grace_until FROM {_AUTH_TABLE}
                    WHERE token = %s AND wallet_address = %s""",
                (token, wallet_norm),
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


def _gate_auth_token_candidates() -> list[str]:
    """Request bearer candidates, explicit first and de-duplicated."""
    candidates = []

    def add(value) -> None:
        token = str(value or "").strip()
        if token and token not in candidates:
            candidates.append(token)

    add(request.headers.get("X-AXGT-Auth-Token"))
    add(request.args.get("auth_token"))
    add(request.cookies.get(_auth_cookie_name()))
    return candidates


def _resolve_gate_auth_token(wallet_address: str) -> str | None | bool:
    """Return the first candidate valid for this exact wallet; None when no
    candidate is valid; False when validity could not be checked because the
    token DB is unreachable (both falsy)."""
    wallet_norm = (wallet_address or "").strip().lower()
    db_unreachable = False
    for token in _gate_auth_token_candidates():
        verdict = _is_gate_auth_token_valid(token, wallet_norm)
        if verdict:
            return token
        if verdict is None:
            db_unreachable = True
    return False if db_unreachable else None


def _gate_current_wallet_token_and_remaining(
    wallet_address: str,
) -> tuple[str | None, int | None]:
    now_ts = time.time()
    wallet_norm = (wallet_address or "").strip().lower()
    if not wallet_norm:
        return None, None
    guest_ttl = None
    if _is_guest_shaped(wallet_norm):
        guest_ttl = _gate_guest_auth_ttl_seconds(wallet_norm, now_ts=now_ts)
        if guest_ttl is None:
            return None, None
    if not _gate_pg_init_once():
        return None, None
    conn = _gate_pg_get_connection()
    if not conn:
        return None, None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT token, expires_at FROM {_AUTH_TABLE}
                    WHERE wallet_address = %s AND status = %s
                      AND expires_at > %s
                    ORDER BY expires_at DESC, issued_at DESC LIMIT 1""",
                (wallet_norm, 'account' if g and g.get('axon_account_wallet') == wallet_norm else 'current', now_ts),
            )
            row = cur.fetchone()
            if row:
                remaining = max(0, int(float(row[1]) - now_ts))
                if guest_ttl is not None:
                    remaining = min(remaining, guest_ttl)
                return str(row[0]), remaining
    except Exception as exc:
        logger.warning("Postgres current auth token lookup failed: %s", exc)
    finally:
        conn.close()
    return None, None


def _gate_guest_auth_deadline(wallet_address: str) -> float | None:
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


def _gate_guest_auth_ttl_seconds(
    wallet_address: str,
    *,
    now_ts: float | None = None,
) -> int | None:
    """Whole seconds left before the immutable guest auth deadline."""
    deadline = _gate_guest_auth_deadline(wallet_address)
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


def _rotate_gate_auth_token(
    existing_token: str,
    wallet_address: str,
) -> tuple[str | None, int]:
    """Return a newer current token, issuing one only when necessary."""
    if not _is_gate_auth_token_valid(existing_token, wallet_address):
        return None, 0
    current, remaining = _gate_current_wallet_token_and_remaining(wallet_address)
    if current and current != existing_token and remaining is not None:
        return current, remaining
    try:
        return _issue_gate_auth_token(wallet_address)
    except Exception as exc:
        logger.warning("Auth token rotate failed for %s: %s", mask_wallet_address(wallet_address), exc)
        return None, 0

@app.after_request
def after_request(response):
    """Add CORS headers to all responses."""
    if handoff_http.is_handoff_target(_handoff_raw_target()) or handoff_http.is_handoff_target(request.path):
        # Exact handoff provenance has no browser CORS exception. Preserve the
        # nonce CSP and strict-origin bridge policy from the shared adapter.
        for name in list(response.headers):
            if name[0].lower().startswith("access-control-"):
                del response.headers[name[0]]
        response.headers.setdefault("Cache-Control", "no-store, private")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if request_is_effectively_https(
            request.remote_addr, request.headers.get("X-Forwarded-For"),
            request.headers.get("X-Forwarded-Proto"),
            request.environ.get("wsgi.url_scheme") or request.scheme,
        ):
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response
    is_x_capi = request.path.startswith("/api/x-attribution/")
    if is_x_capi and x_capi is not None:
        supplied = request.headers.get("Origin")
        allow_revocation_origin = bool(
            request.path in (
                "/api/x-attribution/consent",
                "/api/x-attribution/bind",
            )
            and (
                request.method == "OPTIONS"
                or request.environ.get("axonos.x_capi_privacy_cors") is True
            )
        )
        origin = x_capi.attribution_cors_origin(
            supplied, allow_revocation_origin=allow_revocation_origin
        )
    else:
        origin = cors_origin_for_request(
            request.headers.get("Origin"),
            request.headers.get("Host"),
            _allow_any,
            _allowlist,
        )
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, X-AxonOS-Attribution, X-AxonOS-CSRF, "
            "X-AxonOS-Landing-Click, X-Wallet-Address, X-AXGT-Auth-Token, Sec-GPC"
            if is_x_capi
            else (
                "Content-Type, X-Wallet-Address, X-AXGT-Auth-Token, "
                "X-PAYMENT, PAYMENT-SIGNATURE, Range, If-Range"
            )
        )
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    privacy_frame = (
        x_capi.browser_preferences_config().get("landing_origin", "")
        if x_capi is not None and request.path == '/privacy-preferences.html'
        and not request.query_string and request.method in ('GET', 'HEAD') else ""
    )
    if privacy_frame:
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; base-uri 'none'; object-src 'none'; "
            "frame-ancestors 'self' " + privacy_frame
        )
        response.headers.pop("X-Frame-Options", None)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store, private"
    else:
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["X-Frame-Options"] = "DENY"
    if request_is_effectively_https(
        request.remote_addr,
        request.headers.get("X-Forwarded-For"),
        request.headers.get("X-Forwarded-Proto"),
        request.environ.get("wsgi.url_scheme") or request.scheme,
    ):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # WebRTC status must never be cached (CDN/browser); stale JSON caused endless polling on wrong state.
    if request.path.startswith("/intelligence/share/"):
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    if (is_x_capi or request.path == "/intelligence"
            or request.path.startswith(("/intelligence/share/", "/api/intelligence/"))
            or request.path.startswith(("/api/payments/", "/api/webrtc/status", "/api/terminal/"))):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        response.headers["Pragma"] = "no-cache"
        if response.mimetype == intelligence.NDJSON:
            response.cache_control.no_transform = True
    return response

@app.route('/api/auth/verify-wallet', methods=['POST', 'OPTIONS'])
def verify_wallet():
    """Verify wallet ownership (signed challenge) and AXGT access policy."""
    if request.method == 'OPTIONS':
        return '', 200
    try:
        # Best-effort rate limiting (per client IP)
        if _rate_limiter is not None:
            client_ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown").split(",")[0].strip()
            if not _rate_limiter.allow(client_ip):
                return jsonify({"verified": False, "error": "Rate limit exceeded"}), 429

        data = request.get_json()
        if not data:
            return jsonify({'verified': False, 'error': 'No JSON data provided'}), 400
        
        wallet_address = data.get('wallet_address', '').strip()
        message = (data.get('message') or '').strip()
        signature_hex = (data.get('signature') or data.get('signature_hex') or '').strip()
        
        if not wallet_address:
            return jsonify({'verified': False, 'error': 'wallet_address is required'}), 400
        
        if not validate_wallet_address(wallet_address):
            return jsonify({
                'verified': False,
                'error': 'Invalid wallet address format. Must be 0x followed by 40 hex characters.'
            }), 400

        # The guest namespace is reachable only by redeeming an invite. Refusing
        # it here means no signature can ever mint a token for a guest-shaped
        # address, even one whose prefix was somehow brute-forced.
        if _is_guest_shaped(wallet_address):
            return jsonify({
                'verified': False,
                'error': 'Invalid wallet address format. Must be 0x followed by 40 hex characters.'
            }), 400
        
        if not message:
            return jsonify({'verified': False, 'error': 'message is required'}), 400
        if not signature_hex:
            return jsonify({'verified': False, 'error': 'signature is required'}), 400

        if not verify_signed_challenge(wallet_address, message, signature_hex):
            logger.warning("Sign-to-verify failed for %s", mask_wallet_address(wallet_address))
            return jsonify({'verified': False, 'error': 'Wallet signature verification failed.'}), 401

        status = get_wallet_access_status(wallet_address, consume_usage=False)
        status["wallet_address"] = wallet_address
        status["guest_invite_minter"] = _can_wallet_mint_guest_invites(wallet_address)
        status["can_grant_gpu_hours"] = gpu_credit_grants.can_grant(wallet_address)
        # Auth token = wallet ownership (for verify-deposit, session APIs). Desktop/VNC still requires prepaid minutes.
        try:
            token, ttl = _issue_gate_auth_token(wallet_address)
            status["auth_token"] = token
            status["auth_token_expires_in_seconds"] = ttl
        except Exception as ex:
            logger.warning("Auth token issue failed for %s: %s", mask_wallet_address(wallet_address), ex)
            return jsonify(
                {
                    "verified": False,
                    "error": "Auth database unavailable; cannot complete sign-in.",
                    "wallet_address": wallet_address,
                }
            ), 503
        _emit_wallet_verified_nonblocking(
            _authenticated_attribution_context(_request_attribution_context(), wallet_address, token), wallet_address
        )
        if status.get("verified"):
            logger.info("Wallet verified (prepaid): %s", mask_wallet_address(wallet_address))
            return _set_gate_auth_cookie(jsonify(status), token, ttl)
        logger.info("Wallet signed in, no prepaid credit: %s", mask_wallet_address(wallet_address))
        denied = dict(status)
        denied["verified"] = False
        denied["error"] = status.get("reason") or "No access available for this wallet"
        return _set_gate_auth_cookie(jsonify(denied), token, ttl)
    except Exception as e:
        logger.error(f"Error in verify_wallet: {e}", exc_info=True)
        return jsonify({'verified': False, 'error': 'Internal server error'}), 500


def _x_capi_request_rate_allowed(scope: str) -> bool:
    client_ip = client_ip_for_rate_limit(
        request.remote_addr, request.headers.get("X-Forwarded-For")
    )
    global_limiter = (
        _x_capi_consent_global_limiter
        if scope == "consent"
        else _x_capi_status_global_limiter
    )
    return _x_capi_rate_limiter.allow(scope + ":" + client_ip) and global_limiter.allow("all-clients")


def _x_capi_privacy_rate_allowed(privacy_key: str) -> bool:
    """Decide whether to emit a redundant low-latency worker hint.

    The complete fixed-slot privacy fence is never rate limited. A shared
    global bucket would let one bearer deny every other user's first GPC or
    revocation request, while per-capability replay is already deduplicated by
    the slot/marker protocol.
    """
    return bool(
        _x_capi_privacy_rate_limiter.allow(
            "privacy:" + privacy_key, fail_open_on_error=True
        )
    )


def _x_capi_live_transport_allowed() -> bool:
    if x_capi is None:
        return True
    cfg = x_capi.load_config()
    requires_https = cfg.mode == "live" or urlparse(cfg.allowed_origin).scheme == "https"
    context_token = request.headers.get("X-AxonOS-Attribution")
    if not requires_https and len(str(context_token or "")) <= 2048:
        ticket = x_capi.decode_context_ticket(context_token)
        requires_https = bool(ticket and ticket.get("mode_scope") == "live")
    if not requires_https:
        return True
    return request_is_effectively_https(
        request.remote_addr,
        request.headers.get("X-Forwarded-For"),
        request.headers.get("X-Forwarded-Proto"),
        request.environ.get("wsgi.url_scheme") or request.scheme,
    )


def _handoff_raw_target():
    # Only server-owned WSGI values are accepted, never a forwarding header or
    # reconstructed decoded PATH_INFO. Unsupported WSGI servers fail closed.
    for name in ("axonos.raw_request_target", "RAW_URI", "REQUEST_URI"):
        value = request.environ.get(name)
        if isinstance(value, str):
            return value
    return ""


def _handoff_dispatch():
    """Read at most the contracted body before the bounded local RPC."""
    try:
        target = _handoff_raw_target()
        reply = handoff_http.handle(
            request.environ.get("REQUEST_METHOD", ""), target, request.headers,
            read_body=request.stream.read,
            https=request_is_effectively_https(
                request.remote_addr, request.headers.get("X-Forwarded-For"),
                request.headers.get("X-Forwarded-Proto"),
                request.environ.get("wsgi.url_scheme") or request.scheme,
            ),
        )
    except handoff_http.protocol.HandoffError as error:
        reply = handoff_http.failure(error, html=request.path in (handoff_http.ENTRY, handoff_http.CALLBACK))
    except Exception:
        reply = handoff_http.failure(handoff_http.protocol.HandoffError("INVALID_REQUEST"),
            html=request.path in (handoff_http.ENTRY, handoff_http.CALLBACK))
    return Response(reply.body, status=reply.status, headers=reply.headers)


for _handoff_index, _handoff_path in enumerate(sorted(handoff_http.PATHS)):
    app.add_url_rule(_handoff_path, "x_handoff_" + str(_handoff_index), _handoff_dispatch,
                     methods=["GET", "POST", "OPTIONS"], provide_automatic_options=False)


@app.route('/api/x-attribution/status', methods=['GET', 'OPTIONS'])
def x_attribution_status():
    if request.method == 'OPTIONS':
        return '', 200
    if x_capi is None:
        return jsonify({"enabled": False, "state": "unavailable"}), 503
    context_token = request.headers.get("X-AxonOS-Attribution")
    landing_click = request.headers.get("X-AxonOS-Landing-Click")
    gpc = gpc_signal_active(request.headers.get("Sec-GPC"))
    if len(str(context_token or "")) > 2048:
        return jsonify({"enabled": False, "state": "invalid_context"}), 400
    if len(str(landing_click or "")) > 512:
        return jsonify({"enabled": False, "state": "invalid_click"}), 400
    if gpc and context_token:
        try:
            privacy_key = x_capi.privacy_signal_rate_key(context_token)
            if privacy_key:
                if not x_capi.observe_privacy_signal_nonblocking(
                    context_token,
                    emit_hint=_x_capi_privacy_rate_allowed(privacy_key),
                ):
                    return jsonify({
                        "enabled": False,
                        "state": "revocation_required",
                        "gpc_applied": True,
                        "error": "Privacy handoff unavailable",
                    }), 503
        except Exception:
            return jsonify({
                "enabled": False,
                "state": "revocation_required",
                "gpc_applied": True,
                "error": "Privacy handoff unavailable",
            }), 503
    if not _x_capi_live_transport_allowed():
        return jsonify({"enabled": False, "state": "https_required"}), 400
    # Off/no-attribution visitors cause no rate-limit file or unique state.
    needs_state = bool(context_token or landing_click)
    if needs_state and not _x_capi_request_rate_allowed("status"):
        return jsonify({"enabled": False, "error": "Rate limit exceeded"}), 429
    response = jsonify(
        x_capi.attribution_status(
            context_token,
            landing_twclid=landing_click,
            gpc=gpc,
        )
    )
    response.headers["Cache-Control"] = "no-store, private"
    return response


@app.route('/api/x-attribution/consent', methods=['POST', 'OPTIONS'])
def x_attribution_consent():
    if request.method == 'OPTIONS':
        return '', 200
    if x_capi is None:
        return jsonify({"ok": False, "error": "Consent store unavailable"}), 503
    context_token = request.headers.get("X-AxonOS-Attribution")
    if len(str(context_token or "")) > 2048:
        return jsonify({"ok": False, "error": "Invalid consent headers"}), 400
    gpc = gpc_signal_active(request.headers.get("Sec-GPC"))
    gpc_fenced = False
    gpc_rate_admitted = False
    gpc_hint_allowed = True
    if gpc and context_token:
        # GPC dominates malformed/stale frontend payloads too. A bad body may
        # still receive 400/413, but it cannot leave prior queued sharing live.
        privacy_key = x_capi.privacy_signal_rate_key(context_token)
        if privacy_key:
            request.environ["axonos.x_capi_privacy_cors"] = True
            gpc_rate_admitted = True
            gpc_hint_allowed = _x_capi_privacy_rate_allowed(privacy_key)
            gpc_fenced = bool(
                x_capi.observe_privacy_signal_nonblocking(
                    context_token, emit_hint=gpc_hint_allowed
                )
            )
    if request.content_length is not None and request.content_length > 2048:
        return jsonify({"ok": False, "error": "Invalid request body"}), 413
    if (
        request.content_length is None
        or request.content_length <= 0
        or request.mimetype != "application/json"
    ):
        return jsonify({"ok": False, "error": "Invalid request body"}), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON body required"}), 400
    if (
        len(str(request.headers.get("X-AxonOS-CSRF") or "")) > 128
        or len(str(request.headers.get("X-AxonOS-Landing-Click") or "")) > 512
    ):
        return jsonify({"ok": False, "error": "Invalid consent headers"}), 400
    privacy_key = x_capi.privacy_action_rate_key(
        context_token=context_token,
        csrf_token=request.headers.get("X-AxonOS-CSRF"),
        action=data.get("action"),
        origin=request.headers.get("Origin"),
        gpc=gpc,
    )
    if privacy_key:
        request.environ["axonos.x_capi_privacy_cors"] = True
        if not gpc_rate_admitted:
            gpc_hint_allowed = _x_capi_privacy_rate_allowed(privacy_key)
        # Mutation follows shared admission. A failed fast handoff is not an
        # acknowledgement; update_consent still attempts its durable close and
        # returns an error unless the worker confirms it.
        if not gpc_fenced:
            gpc_fenced = bool(
                x_capi.observe_privacy_signal_nonblocking(
                    context_token, emit_hint=gpc_hint_allowed
                )
            )
    elif not _x_capi_request_rate_allowed("consent"):
        return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
    if not _x_capi_live_transport_allowed():
        return jsonify({"ok": False, "error": "HTTPS is required"}), 400
    result, status_code = x_capi.update_consent(
        context_token=context_token,
        csrf_token=request.headers.get("X-AxonOS-CSRF"),
        action=data.get("action"),
        preference_cookie=request.headers.get("Cookie"),
        twclid=data.get("twclid"),
        landing_twclid=request.headers.get("X-AxonOS-Landing-Click"),
        origin=request.headers.get("Origin"),
        gpc=gpc,
    )
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store, private"
    return response, status_code


@app.route('/api/x-attribution/bind', methods=['POST', 'OPTIONS'])
def x_attribution_bind():
    """Best-effort authenticated backfill when attribution and wallet boot race."""
    if request.method == 'OPTIONS':
        return '', 200
    if x_capi is None:
        return jsonify({"ok": False, "error": "Attribution unavailable"}), 503
    context_token = request.headers.get("X-AxonOS-Attribution")
    if len(str(context_token or "")) > 2048:
        return jsonify({"ok": False, "error": "Invalid attribution context"}), 400
    if gpc_signal_active(request.headers.get("Sec-GPC")):
        privacy_key = x_capi.privacy_bearer_rate_key(
            context_token=context_token,
            origin=request.headers.get("Origin"),
        )
        if privacy_key:
            request.environ["axonos.x_capi_privacy_cors"] = True
            x_capi.observe_privacy_signal_nonblocking(
                context_token,
                emit_hint=_x_capi_privacy_rate_allowed(privacy_key),
            )
        elif not _x_capi_request_rate_allowed("consent"):
            return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
        if not _x_capi_live_transport_allowed():
            return jsonify({"ok": False, "error": "HTTPS is required"}), 400
        result, status_code = x_capi.revoke_for_gpc(
            context_token,
            origin=request.headers.get("Origin"),
        )
        response = jsonify(result)
        response.headers["Cache-Control"] = "no-store, private"
        return response, status_code
    if not _x_capi_live_transport_allowed():
        return jsonify({"ok": False, "error": "Attribution unavailable"}), 503
    if request.content_length is not None and request.content_length > 1024:
        return jsonify({"ok": False, "error": "Invalid request body"}), 413
    if (
        request.content_length is None
        or request.content_length <= 0
        or request.mimetype != "application/json"
    ):
        return jsonify({"ok": False, "error": "Invalid request body"}), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "JSON body required"}), 400
    wallet = str(data.get("wallet_address") or "").strip().lower()
    if not validate_wallet_address(wallet) or _is_guest_shaped(wallet):
        return jsonify({"ok": False, "error": "Valid wallet address required"}), 400
    if not x_capi.exact_origin_allowed(request.headers.get("Origin")):
        return jsonify({"ok": False, "error": "Origin not allowed"}), 403
    if not _x_capi_request_rate_allowed("consent"):
        return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
    auth_error = _require_auth_token(wallet)
    if auth_error:
        return auth_error
    ticket = x_capi.decode_context_ticket(context_token, require_primary=True)
    if (
        ticket is None
        or not x_capi.config_guard_current(x_capi.load_config())
        or x_capi._effective_ticket_state(ticket, x_capi.load_config(), time.time()) != "granted"
    ):
        return jsonify({"ok": False, "error": "Granted attribution required"}), 409
    accepted = _bind_attribution_nonblocking(_authenticated_attribution_context(context_token, wallet), wallet)
    return jsonify({"ok": True, "accepted": bool(accepted)}), 202

def _guest_mode_ready() -> bool:
    return guest_mode is not None and guest_mode.guest_mode_enabled()


def _can_wallet_mint_guest_invites(wallet_address: str) -> bool:
    """Expose invite eligibility to an authenticated wallet, fail-closed."""
    try:
        return bool(_guest_mode_ready() and guest_mode.can_mint_invites(wallet_address))
    except Exception as exc:
        logger.warning("Could not determine guest invite eligibility: %s", exc)
        return False


def _guest_denied(wallet_address: str, what: str = "This endpoint"):
    """Refuse a wallet-only endpoint to a demo identity.

    Returns a Flask response tuple, or None to let the request continue. Called
    before the auth-token check so a demo identity cannot reach a payment rail
    even while holding a currently valid token.
    """
    if guest_mode is None:
        return None
    rejection = guest_mode.reject_if_guest(wallet_address, what)
    if rejection is None:
        return None
    payload, status = rejection
    logger.warning(
        "guest identity refused at %s: %s",
        request.path,
        guest_mode.mask_guest_identity(wallet_address),
    )
    return jsonify(payload), status


@app.post('/api/auth/grant-gpu-hours')
def api_grant_gpu_hours():
    if not request.is_json or not request.content_length or request.content_length > 2048:
        return jsonify({"error": "A small JSON grant request is required."}), 400
    result, status = gpu_credit_grants.submit(
        request.get_json(silent=True), request.headers.get("X-AXGT-Auth-Token"), _is_gate_auth_token_valid
    )
    return jsonify(result), status


@app.route('/api/auth/guest-invite', methods=['POST', 'OPTIONS'])
def api_auth_guest_invite():
    """Mint a demo invite as an authenticated, approved team member.

    Authorized by the operator's invite-minter list (which defaults to the
    existing test-credit wallet list) rather than by the admin secret: the people
    who hand prospects a demo should not need an infra credential that also
    unlocks the ledger and telemetry APIs. Because the minter is signed in, every
    invite carries an accountable wallet, and its quota is enforced per sponsor.
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not _guest_mode_ready():
        return jsonify({"ok": False, "error": "Not found"}), 404

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    wallet_address = (
        data.get("wallet_address") or request.headers.get('X-Wallet-Address') or ''
    ).strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400

    # A demo identity must never mint further demos.
    guest_err = _guest_denied(wallet_address, "Minting demo links")
    if guest_err:
        return guest_err

    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err

    if not guest_mode.can_mint_invites(wallet_address):
        logger.warning(
            "guest invite mint refused for %s: not an approved minter",
            mask_wallet_address(wallet_address),
        )
        return jsonify({
            "ok": False,
            "error_code": "not_invite_minter",
            "error": "This wallet is not approved to create demo links.",
        }), 403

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
        return jsonify(result), _guest_http_status(result)
    result["invite_url"] = _guest_invite_url(result["token"])
    return jsonify(result)


def _guest_invite_url(token: str) -> str:
    """Absolute demo link built from the request's own origin."""
    origin = (os.getenv("AXONOS_PUBLIC_ORIGIN") or "").strip().rstrip("/")
    if not origin:
        proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "https").split(",")[0].strip()
        host = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or "").split(",")[0].strip()
        origin = f"{proto}://{host}" if host else ""
    from urllib.parse import quote
    return f"{origin}/?invite={quote(token, safe='')}" if origin else f"/?invite={quote(token, safe='')}"


@app.route('/api/auth/guest', methods=['POST', 'OPTIONS'])
def api_auth_guest():
    """Redeem a demo invite for a wallet-free session identity.

    The invite is the credential: there is no anonymous self-serve path here, by
    design. On success this issues an ordinary auth token against a synthetic
    guest address, so the whole session/heartbeat/expiry machinery downstream is
    unchanged.
    """
    if request.method == 'OPTIONS':
        return '', 200
    # 404 rather than 403: a disabled feature should not advertise itself.
    if not _guest_mode_ready():
        return jsonify({"ok": False, "error": "Not found"}), 404

    if _rate_limiter is not None:
        client_ip = (
            request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown"
        ).split(",")[0].strip()
        if not _rate_limiter.allow(f"{client_ip}|guest-invite"):
            return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    invite_value = data.get("invite") or data.get("invite_token") or ""
    attempt_value = data.get("attempt_id")
    # A caller-provided attempt ID makes setup retry-safe after redemption has
    # committed. Without it, a transient credit/auth failure can burn a
    # single-use invite because the caller cannot recover the issued identity.
    if not isinstance(invite_value, str) or not isinstance(attempt_value, str):
        return jsonify({
            "ok": False,
            "error_code": "invalid_attempt_id",
            "error": "invite and attempt_id are required",
        }), 400
    invite = invite_value.strip()
    if not invite or not attempt_value.strip():
        return jsonify({
            "ok": False,
            "error_code": "invalid_attempt_id",
            "error": "invite and attempt_id are required",
        }), 400

    redemption = guest_mode.redeem_invite(invite, attempt_id=attempt_value)
    if not redemption.get("ok"):
        return jsonify(redemption), _guest_http_status(redemption)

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
        return jsonify({
            "ok": False,
            "error_code": credit.get("error_code") or "credit_failed",
            "retryable": True,
            "error": "Could not start the demo session. Please try again.",
        }), 503

    # Central issuance derives the immutable demo deadline from the
    # authoritative guest row and includes only its fixed API grace.
    try:
        token, ttl = _issue_gate_auth_token(guest_address)
    except Exception as ex:
        logger.warning("guest auth token issue failed: %s", ex)
        return jsonify({
            "ok": False,
            "error_code": "auth_unavailable",
            "retryable": True,
            "error": "Auth database unavailable; cannot start the demo session.",
        }), 503

    logger.info(
        "guest session started: %s minutes=%s profiles=%s",
        guest_mode.mask_guest_identity(guest_address),
        redemption["session_minutes"],
        ",".join(redemption["allowed_profiles"]),
    )
    response = jsonify({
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
    # A demo credential belongs to one tab. Returning it in JSON lets that tab
    # persist the short-lived bearer without overwriting the origin-wide wallet
    # compatibility cookie used by another tab.
    return response


def _guest_token_grace_seconds() -> int:
    try:
        from axonos_gate.session_manager import session_grace_seconds
    except ImportError:
        try:
            from session_manager import session_grace_seconds
        except ImportError:
            return 60
    try:
        return int(session_grace_seconds())
    except Exception:
        return 60


def _guest_http_status(result) -> int:
    """Map a redemption failure to a stable HTTP status."""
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


@app.route('/api/auth/challenge', methods=['GET', 'OPTIONS'])
def auth_challenge():
    if request.method == 'OPTIONS':
        return '', 200
    wallet_address = (request.args.get('wallet_address') or request.headers.get('X-Wallet-Address') or '').strip()
    if not wallet_address:
        return jsonify({'error': 'wallet_address is required'}), 400
    if not validate_wallet_address(wallet_address):
        return jsonify({'error': 'Invalid wallet address format.'}), 400
    if _is_guest_shaped(wallet_address):
        # Reserved namespace: no challenge is ever issued for a guest identity.
        return jsonify({'error': 'Invalid wallet address format.'}), 400
    try:
        return jsonify({
            'challenge': get_challenge_message(wallet_address),
            'challenge_expires_in_seconds': get_challenge_ttl_seconds(),
        })
    except ValueError:
        return jsonify({'error': 'wallet_address is invalid'}), 400


@app.route('/api/auth/wallet-status', methods=['GET', 'OPTIONS'])
def wallet_status():
    if request.method == 'OPTIONS':
        return '', 200
    wallet_address = (request.args.get('wallet_address') or request.headers.get('X-Wallet-Address') or '').strip()
    if not wallet_address:
        return jsonify({'verified': False, 'error': 'wallet_address is required'}), 400
    if not validate_wallet_address(wallet_address):
        return jsonify({'verified': False, 'error': 'Invalid wallet address format.'}), 400
    auth_token = _resolve_gate_auth_token(wallet_address)
    if not auth_token:
        response = jsonify({
            'verified': False,
            'error': 'Invalid or expired AXGT auth token. Please verify wallet again.',
        })
        # The cookie can belong to a different identity in another tab. A
        # status probe for this wallet is not authority to clear that shared
        # browser credential.
        return response, 401

    status = get_wallet_access_status(wallet_address, consume_usage=False)
    status['wallet_address'] = wallet_address
    status['guest_invite_minter'] = _can_wallet_mint_guest_invites(wallet_address)
    status["can_grant_gpu_hours"] = gpu_credit_grants.can_grant(wallet_address)

    # Echo the newest current token, not merely a valid grace token presented
    # by a stale concurrent request. This repairs the JS copy after rotation;
    # ordinary wallets also repair their reload cookie below.
    if auth_token.startswith('p.'):
        g.axon_account_wallet = wallet_address.lower()
        status['account_sign_in'] = True
    current_token, remaining = _gate_current_wallet_token_and_remaining(wallet_address)
    if current_token is None or remaining <= _gate_auth_rotate_before_expiry_seconds():
        current_token, remaining = _rotate_gate_auth_token(
            current_token or auth_token,
            wallet_address,
        )
    if not current_token or remaining is None:
        response = jsonify({
            'verified': False,
            'error': 'AXGT auth token refresh is temporarily unavailable.',
        })
        response.headers['Cache-Control'] = 'no-store, private'
        response.headers['Pragma'] = 'no-cache'
        return response, 503

    status['auth_token'] = current_token
    status['auth_token_expires_in_seconds'] = remaining
    if not status.get('verified'):
        status['error'] = status.get('reason') or 'Access denied for this wallet.'
    response = jsonify(status)
    # Guest auth is tab-scoped in sessionStorage and sent explicitly. Never let
    # its status poll overwrite a real wallet's one shared origin cookie. A
    # pre-upgrade guest may authenticate this request with its old cookie, then
    # adopts the echoed token and no longer needs the fallback.
    if not _is_guest_shaped(wallet_address):
        response = _set_gate_auth_cookie(response, current_token, remaining)
    response.headers['Cache-Control'] = 'no-store, private'
    response.headers['Pragma'] = 'no-cache'
    return response


@app.route('/api/auth/test-credit', methods=['POST', 'OPTIONS'])
def api_test_credit():
    """Issue bounded, auditable test credit to an authenticated eligible wallet."""
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    wallet_address = (data.get("wallet_address") or "").strip()
    rail = (data.get("rail") or "").strip().lower()
    request_id = (data.get("request_id") or "").strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"verified": False, "error": "Valid wallet_address required"}), 400
    guest_err = _guest_denied(wallet_address, "Test credit")
    if guest_err:
        return guest_err
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err

    result = grant_test_credit(wallet_address, rail, request_id, **({"amount": data["amount"]} if "amount" in data else {}))
    status_code = test_credit_http_status(result)
    if result.get("verified"):
        try:
            token, ttl = _issue_gate_auth_token(wallet_address)
            result = dict(result)
            result["auth_token"] = token
            result["auth_token_expires_in_seconds"] = ttl
        except Exception as ex:
            logger.warning(
                "Auth token refresh failed for %s: %s",
                mask_wallet_address(wallet_address),
                ex,
            )
    return jsonify(result), status_code


@app.route('/api/auth/verify-deposit', methods=['POST', 'OPTIONS'])
def api_verify_deposit():
    """Verify AXGT deposit by tx hash. Requires authenticated wallet (auth token)."""
    if request.method == 'OPTIONS':
        return '', 200
    if verify_deposit is None:
        return jsonify({"verified": False, "error": "Deposit verification unavailable"}), 503
    data = request.get_json()
    if not data:
        return jsonify({"verified": False, "error": "JSON body required"}), 400
    wallet_address = (data.get("wallet_address") or "").strip()
    tx_hash = (data.get("tx_hash") or "").strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"verified": False, "error": "Valid wallet_address required"}), 400
    if not tx_hash:
        return jsonify({"verified": False, "error": "tx_hash required"}), 400
    guest_err = _guest_denied(wallet_address, "Depositing")
    if guest_err:
        return guest_err
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    result = verify_deposit(
        authenticated_wallet=wallet_address,
        tx_hash=tx_hash,
        attribution_context=_authenticated_attribution_context(_request_attribution_context(), wallet_address),
    )
    if result.get("verified") or verify_deposit_is_pending(result):
        try:
            token, ttl = _issue_gate_auth_token(wallet_address)
            result = dict(result)
            result["auth_token"] = token
            result["auth_token_expires_in_seconds"] = ttl
        except Exception as ex:
            logger.warning("Auth token refresh failed for %s: %s", mask_wallet_address(wallet_address), ex)
        return jsonify(result)
    return jsonify(result), 400


@app.route('/api/auth/verify-usdc-deposit', methods=['POST', 'OPTIONS'])
def api_verify_usdc_deposit():
    """Verify a USDC deposit (x402 rail) by tx hash. Requires authenticated wallet (auth token)."""
    if request.method == 'OPTIONS':
        return '', 200
    if verify_usdc_deposit is None:
        return jsonify({"verified": False, "error": "USDC deposit verification unavailable"}), 503
    data = request.get_json()
    if not data:
        return jsonify({"verified": False, "error": "JSON body required"}), 400
    wallet_address = (data.get("wallet_address") or "").strip()
    tx_hash = (data.get("tx_hash") or "").strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"verified": False, "error": "Valid wallet_address required"}), 400
    if not tx_hash:
        return jsonify({"verified": False, "error": "tx_hash required"}), 400
    guest_err = _guest_denied(wallet_address, "Depositing")
    if guest_err:
        return guest_err
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    result = verify_usdc_deposit(
        authenticated_wallet=wallet_address,
        tx_hash=tx_hash,
        attribution_context=_authenticated_attribution_context(_request_attribution_context(), wallet_address),
    )
    if result.get("verified") or verify_usdc_deposit_is_pending(result):
        try:
            token, ttl = _issue_gate_auth_token(wallet_address)
            result = dict(result)
            result["auth_token"] = token
            result["auth_token_expires_in_seconds"] = ttl
        except Exception as ex:
            logger.warning("Auth token refresh failed for %s: %s", mask_wallet_address(wallet_address), ex)
        return jsonify(result)
    return jsonify(result), 400


@app.route('/api/auth/verify-deposit-auto', methods=['POST', 'OPTIONS'])
def api_verify_deposit_auto():
    """Verify a pasted tx hash against both rails (ETH/AXGT and USDC), server-side.

    Avoids the client having to guess the rail or poll the wrong one while a tx is
    briefly unconfirmed. Requires an authenticated wallet.
    """
    if request.method == 'OPTIONS':
        return '', 200
    if verify_deposit_auto is None:
        return jsonify({"verified": False, "error": "Deposit verification unavailable"}), 503
    data = request.get_json()
    if not data:
        return jsonify({"verified": False, "error": "JSON body required"}), 400
    wallet_address = (data.get("wallet_address") or "").strip()
    tx_hash = (data.get("tx_hash") or "").strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"verified": False, "error": "Valid wallet_address required"}), 400
    if not tx_hash:
        return jsonify({"verified": False, "error": "tx_hash required"}), 400
    guest_err = _guest_denied(wallet_address, "Depositing")
    if guest_err:
        return guest_err
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    result, is_pending = verify_deposit_auto(
        authenticated_wallet=wallet_address,
        tx_hash=tx_hash,
        verify_eth=verify_deposit,
        eth_is_pending=verify_deposit_is_pending,
        verify_usdc=verify_usdc_deposit,
        usdc_is_pending=verify_usdc_deposit_is_pending,
        attribution_context=_authenticated_attribution_context(_request_attribution_context(), wallet_address),
    )
    if result.get("verified") or is_pending:
        try:
            token, ttl = _issue_gate_auth_token(wallet_address)
            result = dict(result)
            result["auth_token"] = token
            result["auth_token_expires_in_seconds"] = ttl
        except Exception as ex:
            logger.warning("Auth token refresh failed for %s: %s", mask_wallet_address(wallet_address), ex)
        return jsonify(result)
    return jsonify(result), 400


_CARD_BODY_DEADLINE_SECONDS = 5.0


def _card_request_body(limit):
    return _bounded_request_body(limit, _CARD_BODY_DEADLINE_SECONDS)


def _bounded_request_body(limit, seconds):
    """Bound body bytes and read time on the production gevent transport."""
    try:
        from gevent import Timeout
    except ImportError:
        # Production already refuses to start without gevent. This fallback is
        # only for the explicitly enabled development WSGI server/unit tests.
        return request.stream.read(limit + 1)
    with Timeout(seconds, TimeoutError("Request body read timed out")):
        return request.stream.read(limit + 1)


def _card_authenticated_wallet():
    """Resolve identity from the existing signed-wallet bearer, never a body field.

    An explicit header is required: cookies alone cannot create a cross-site
    Checkout Session. Guests and unverified browser wallet hints are excluded.
    """
    token = (request.headers.get("X-AXGT-Auth-Token") or "").strip()
    return _authenticated_wallet_for_token(token, "Verify your wallet before paying by card")


def _authenticated_wallet_for_token(token, denied):
    if not token or len(token) > 512:
        return None, (jsonify({"error": denied}), 401)
    if not _gate_pg_init_once():
        return None, (jsonify({"error": "Identity database unavailable"}), 503)
    conn = _gate_pg_get_connection()
    if conn is None:
        return None, (jsonify({"error": "Identity database unavailable"}), 503)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT wallet_address, status, expires_at, grace_until FROM {_AUTH_TABLE} WHERE token = %s",
                (token,),
            )
            row = cur.fetchone()
        if row:
            wallet, status, expires, grace = row
            if token.startswith("p.") and os.getenv("AXON_PRIVY_ENABLED") == "true":
                status = {"account": "current", "account_grace": "grace"}.get(status, status)
            valid_until = expires if status == "current" else grace if status == "grace" else 0
            if (time.time() < float(valid_until) and validate_wallet_address(wallet)
                    and not _is_guest_shaped(wallet)):
                return wallet.strip().lower(), None
    except Exception:
        return None, (jsonify({"error": "Identity database unavailable"}), 503)
    finally:
        conn.close()
    return None, (jsonify({"error": denied}), 401)


@app.before_request
def _authorize_intelligence():
    path = request.path
    if path.startswith('/api/intelligence/'):
        listing = request.endpoint == 'intelligence_conversations' and request.method in ('GET', 'HEAD')
        wallet, error = _intelligence_identity(allow_search=listing)
        if error:
            return error
    elif path == '/intelligence' or path.startswith('/intelligence/'):
        if path != '/intelligence' and intelligence_public_access():
            return None
        wallet, error = _authenticated_wallet_for_token(
            request.cookies.get(_auth_cookie_name()), "Sign in with your wallet to open Intelligence.")
        g.intelligence_auth_unavailable = bool(error and error[1] == 503)
        if path == '/intelligence' and intelligence_public_access():
            g.intelligence_wallet = wallet
            return None
        if error:
            if path == '/intelligence':
                return render_template('intelligence.html', restricted=True, sign_in=error[1] == 401), error[1]
            return error
    else:
        return None
    if not intelligence_wallet_allowed(wallet):
        if path == '/intelligence':
            return render_template('intelligence.html', restricted=True), 403
        return jsonify(error="Intelligence is restricted to whitelisted wallets."), 403
    g.intelligence_wallet = wallet
    return None


@app.get('/intelligence')
def intelligence_page():
    return render_template('intelligence.html', wallet=g.intelligence_wallet,
                           auth_unavailable=g.intelligence_auth_unavailable)


def _intelligence_identity(allow_search=False):
    wallet = (request.headers.get("X-Wallet-Address") or "").strip().lower()
    if request.query_string and not (allow_search and list(request.args) == ["q"] and len(request.args.getlist("q")) == 1):
        return None, (jsonify(error="Unexpected query parameters."), 400)
    if not validate_wallet_address(wallet) or _is_guest_shaped(wallet):
        return None, (jsonify(error="Sign in with your wallet to use Intelligence."), 401)
    if request.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
        return None, (jsonify(error="Open Intelligence on the AxonOS app."), 403)
    return wallet, _require_auth_token(wallet)


def _wants_chat_stream():
    return request.accept_mimetypes.best_match(("application/json", intelligence.NDJSON)) == intelligence.NDJSON


def _chat_frame(event):
    return (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def _saved_chat_done(saved, revision):
    # A retry can return a conversation that already contains later turns.
    message = saved["messages"][2 * revision + 1]
    return {"type": "done", "text": message["content"], "conversation": saved,
            "finish_reason": message.get("finish_reason", "stop")}


def _start_chat_stream(wallet, data, prompt, cid=None):
    work_id = intelligence.worker_request_id(wallet, data["request_id"])
    if not work_id or not isinstance(prompt, str) or not prompt.strip():
        return jsonify(error="Send a nonempty prompt and a valid message request ID."), 400
    events = intelligence.stream(prompt, work_id)
    first = next(events)
    if first["type"] == "error":
        events.close()
        return jsonify(error=first["error"]), first["status"]

    def body():
        try:
            yield _chat_frame(first)
            for event in events:
                if event["type"] == "done" and cid is not None:
                    saved, status = conversation_rpc(wallet, "append", id=cid, **data, answer=event["text"],
                                                     finish_reason=event["finish_reason"])
                    if status != 200:
                        yield _chat_frame({"type": "error", "status": status, "error": saved["error"]})
                        return
                    event = _saved_chat_done(saved, data["revision"])
                yield _chat_frame(event)
        finally:
            events.close()

    response = Response(body(), mimetype=intelligence.NDJSON, headers={"X-Accel-Buffering": "no"})
    # The socket is open before headers, so close it even when the downstream
    # server abandons the response before its first iteration.
    response.call_on_close(events.close)
    return response


@app.post('/api/intelligence/generations/<request_id>/stop')
def intelligence_stop(request_id):
    wallet = g.intelligence_wallet
    _, error = _conversation_input(())
    if error:
        return error
    work_id = intelligence.worker_request_id(wallet, request_id)
    if not work_id:
        return jsonify(error="Invalid message request ID."), 400
    payload, status = intelligence.cancel(work_id)
    return jsonify(payload), status


@app.post('/api/intelligence/generate')
def intelligence_generate():
    wallet = g.intelligence_wallet
    if _wants_chat_stream():
        data, error = _conversation_input(("prompt", "request_id"))
        if error:
            return error
        return _start_chat_stream(wallet, data, data["prompt"])
    if request.mimetype != 'application/json':
        return jsonify(error="Send a JSON request."), 415
    if request.content_length is None or request.headers.get("Transfer-Encoding"):
        return jsonify(error="A Content-Length is required."), 400
    if request.content_length > intelligence.MAX_BODY:
        return jsonify(error="The conversation exceeds 64 KiB. Shorten it or start a new chat."), 413
    try:
        raw = _bounded_request_body(intelligence.MAX_BODY, 5)
    except TimeoutError:
        return jsonify(error="Request body timed out."), 408
    payload, status = intelligence.generate(raw)
    return jsonify(payload), status


def _conversation_input(fields):
    if request.mimetype != "application/json":
        return None, (jsonify(error="Send a JSON request."), 415)
    if request.content_length is None or request.headers.get("Transfer-Encoding"):
        return None, (jsonify(error="A Content-Length is required."), 400)
    if request.content_length > intelligence.MAX_BODY:
        return None, (jsonify(error="The request exceeds 64 KiB."), 413)
    try:
        body = json.loads(_bounded_request_body(intelligence.MAX_BODY, 5).decode("utf-8"))
        if not isinstance(body, dict) or set(body) != set(fields):
            raise ValueError
        # Reject unpaired surrogates before serializing to the volume worker.
        for value in body.values():
            if isinstance(value, str):
                value.encode("utf-8")
    except (ValueError, RecursionError):
        return None, (jsonify(error="Invalid conversation request."), 400)
    except TimeoutError:
        return None, (jsonify(error="Request body timed out."), 408)
    return body, None


def _conversation_operation(wallet, operation, **data):
    payload, status = conversation_rpc(wallet, operation, **data)
    return jsonify(payload), status


@app.route('/api/intelligence/conversations', methods=['GET', 'POST'])
def intelligence_conversations():
    listing = request.method in ("GET", "HEAD")
    wallet = g.intelligence_wallet
    if listing:
        return _conversation_operation(wallet, "list", q=request.args.get("q", ""))
    _, error = _conversation_input(())
    return error or _conversation_operation(wallet, "create")


@app.route('/api/intelligence/conversations/<cid>', methods=['GET', 'PATCH', 'DELETE'])
@app.post('/api/intelligence/conversations/<cid>/messages', defaults={"action": "messages"})
@app.route('/api/intelligence/conversations/<cid>/share', methods=['POST', 'DELETE'], defaults={"action": "share"})
def intelligence_conversation(cid, action=None):
    wallet = g.intelligence_wallet
    if not re.fullmatch(r"[0-9a-f]{32}", cid):
        return jsonify(error="Conversation unavailable."), 404
    if request.method in ("GET", "HEAD"):
        return _conversation_operation(wallet, "get", id=cid)
    if request.method == "DELETE":
        return _conversation_operation(wallet, "revoke" if action == "share" else "delete", id=cid)
    fields = ("prompt", "revision", "request_id") if action == "messages" else () if action == "share" else ("title",)
    data, error = _conversation_input(fields)
    if error:
        return error
    if action == "share":
        try:
            token = intelligence.new_share_token(wallet, cid)
        except ValueError:
            return jsonify(error="Conversation sharing is unavailable."), 503
        return _conversation_operation(wallet, "share", id=cid, token=token)
    if action != "messages":
        return _conversation_operation(wallet, "rename", id=cid, **data)

    prepared, status = conversation_rpc(wallet, "prepare", id=cid, **data)
    if status != 200:
        return jsonify(prepared), status
    if "conversation" in prepared:
        saved = prepared["conversation"]
        if _wants_chat_stream():
            frame = _saved_chat_done(saved, data["revision"])
            return Response(_chat_frame(frame), mimetype=intelligence.NDJSON)
        return jsonify(saved)
    if _wants_chat_stream():
        return _start_chat_stream(wallet, data, prepared["prompt"], cid)
    raw = json.dumps({"prompt": prepared["prompt"]}, ensure_ascii=False).encode()
    reply, status = intelligence.generate(raw)
    if status != 200:
        return jsonify(reply), status
    return _conversation_operation(wallet, "append", id=cid, answer=reply["text"],
                                   finish_reason=reply.get("finish_reason"), **data)


@app.get('/intelligence/share/<token>')
def intelligence_shared(token):
    identity = intelligence.resolve_share(token) if not request.query_string else None
    if identity:
        wallet, cid = identity
        shared, status = conversation_rpc(wallet, "public", id=cid, token=token)
        if status == 200:
            return render_template("intelligence.html", wallet=None, shared_conversation=shared)
        if status >= 500:
            return render_template("intelligence.html", wallet=None,
                                   shared_error="Shared conversation temporarily unavailable. Try again shortly."), 503
    return render_template("intelligence.html", wallet=None,
                           shared_error="This link was revoked or the conversation is no longer available."), 404


@app.route('/api/payments/stripe/checkout', methods=['POST', 'OPTIONS'])
def api_stripe_checkout():
    if request.method == 'OPTIONS':
        return '', 200
    if not stripe_payments.public_config().get("card_payments_enabled"):
        return jsonify({"error": "Card payments are unavailable"}), 503
    wallet, auth_error = _card_authenticated_wallet()
    if auth_error:
        return auth_error
    if not _card_checkout_limiter.allow(wallet):
        return jsonify({"error": "Too many checkout requests; retry shortly"}), 429
    try:
        raw = _card_request_body(4096)
    except (TimeoutError, OSError):
        return jsonify({"error": "Request body timed out"}), 408
    if len(raw) > 4096:
        return jsonify({"error": "Request too large"}), 413
    try:
        # Preserve the exact decimal token for quote()'s Decimal validation.
        # Binary float parsing could turn 1.00000000000000001 into an accepted
        # 1.0; Decimal parsing alone would normalize scientific notation.
        data = json.loads(raw, parse_float=str, parse_constant=str) if request.is_json else None
    except (ValueError, UnicodeError):
        data = None
    if not isinstance(data, dict) or set(data) != {"amount_usd"}:
        return jsonify({"error": "Provide amount_usd only"}), 400
    try:
        return jsonify(stripe_payments.create_checkout(wallet, data["amount_usd"]))
    except stripe_payments.InvalidAmount as exc:
        return jsonify({"error": str(exc)}), 400
    except (stripe_payments.CardUnavailable, funding_ledger.FundingUnavailable):
        return jsonify({"error": "Secure checkout is temporarily unavailable"}), 503
    except funding_ledger.PaymentMismatch:
        return jsonify({"error": "Payment could not be reconciled"}), 409
    except Exception:
        # Provider exceptions can contain request bodies; never log or return them.
        logger.warning("Card checkout failed")
        return jsonify({"error": "Secure checkout is temporarily unavailable"}), 503


@app.route('/api/payments/stripe/status', methods=['GET', 'OPTIONS'])
def api_stripe_status():
    if request.method == 'OPTIONS':
        return '', 200
    wallet, auth_error = _card_authenticated_wallet()
    if auth_error:
        return auth_error
    payment_id = request.args.get("payment_id", "")
    if not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", payment_id):
        return jsonify({"error": "Invalid payment_id"}), 400
    try:
        payment = funding_ledger.get_card_payment(payment_id, wallet)
    except funding_ledger.FundingUnavailable:
        return jsonify({"error": "Payment status temporarily unavailable"}), 503
    if payment is None:
        return jsonify({"error": "Payment not found"}), 404
    return jsonify(payment)


@app.route('/api/payments/stripe/webhook', methods=['POST'])
def api_stripe_webhook():
    # Read the exact wire bytes; parsing/re-serializing would break the signature.
    try:
        payload = _card_request_body(stripe_payments.MAX_WEBHOOK_BYTES)
    except (TimeoutError, OSError):
        return jsonify({"error": "Request body timed out"}), 408
    if len(payload) > stripe_payments.MAX_WEBHOOK_BYTES:
        return jsonify({"error": "Request too large"}), 413
    try:
        stripe_payments.handle_webhook(payload, request.headers.get("Stripe-Signature", ""))
    except stripe_payments.InvalidWebhook:
        return jsonify({"error": "Invalid webhook"}), 400
    except funding_ledger.PaymentMismatch:
        logger.warning("Card webhook payment mismatch")
        return jsonify({"error": "Payment mismatch"}), 400
    except (stripe_payments.CardUnavailable, funding_ledger.FundingUnavailable):
        return jsonify({"error": "Payment reconciliation temporarily unavailable"}), 503
    except Exception:
        logger.warning("Card webhook reconciliation failed")
        return jsonify({"error": "Payment reconciliation temporarily unavailable"}), 503
    return jsonify({"received": True})


@app.route('/.well-known/x402', methods=['GET', 'OPTIONS'])
def api_x402_discovery():
    """x402 discovery descriptor for agents."""
    if request.method == 'OPTIONS':
        return '', 200
    if discovery_document is None:
        return jsonify({"error": "x402 unavailable"}), 503
    return jsonify(discovery_document())


@app.route('/openapi.json', methods=['GET', 'OPTIONS'])
def api_openapi():
    """Public OpenAPI descriptor for x402scan discovery (metadata only)."""
    if request.method == 'OPTIONS':
        return '', 200
    if openapi_document is None:
        return jsonify({"error": "x402 unavailable"}), 503
    return jsonify(openapi_document())


@app.route('/api/x402/access', methods=['GET', 'OPTIONS'])
def api_x402_access():
    """
    Canonical x402 resource endpoint: works with off-the-shelf x402 clients.

      GET (no X-PAYMENT)        -> 200 if funded, else 402 + payment requirements
      GET (with X-PAYMENT)      -> settle the payment inline, then 200 + access

    This is the spec pattern a generic x402 client follows: request the resource,
    get 402, retry the SAME resource with the X-PAYMENT header, get the resource.
    The wallet is taken from X-PAYMENT's authorization.from (no separate
    wallet_address needed) so a vanilla client needs zero AxonOS-specific knowledge.
    The dedicated /api/x402/settle and /api/x402/session endpoints remain for
    AxonOS-aware clients (e.g. one-shot SSH provisioning).
    """
    if request.method == 'OPTIONS':
        return '', 200
    if payment_required_body is None:
        return jsonify({"error": "x402 unavailable"}), 503
    try:
        minutes_wanted = float(request.args.get('minutes') or 0)
    except (ValueError, TypeError):
        minutes_wanted = 0.0

    # Payment header: X-PAYMENT (x402 v1) or PAYMENT-SIGNATURE (x402 v2).
    x_payment = request.headers.get('X-PAYMENT') or request.headers.get('PAYMENT-SIGNATURE') or ''

    # Passive AgentLink verification if enabled and header is present
    agentlink_res = None
    if (os.getenv("AXGT_AGENTLINK_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on"):
        agentlink_header = request.headers.get('agentlink') or request.headers.get('AgentLink') or request.headers.get('AGENTLINK')
        if agentlink_header:
            try:
                expected_uri = (os.getenv("X402_ACCESS_RESOURCE_URL") or "").strip()
                if not expected_uri:
                    base_url = (os.getenv("AXGT_PUBLIC_BASE_URL") or "").strip().rstrip("/")
                    if not base_url:
                        base_url = "https://app.axonos.io"
                    expected_uri = base_url + "/api/x402/access"
                res = verify_agentlink_header(agentlink_header, expected_uri)
                agentlink_res = res
                if res.get("verified"):
                    logger.info(
                        "AgentLink verified passively for access: agent: %s, owner: %s",
                        mask_wallet_address(res["agent"]),
                        mask_wallet_address(res["owner"])
                    )
            except Exception as e:
                logger.warning("AgentLink passive verification crashed on access: %s", e)

    # --- Payment present: settle inline (canonical "pay the resource") ---
    if x_payment and settle_x402_payment is not None:
        # Wallet comes from the signed authorization; fall back to explicit hints.
        wallet_address = ((wallet_from_x_payment(x_payment) if wallet_from_x_payment else None) \
            or request.args.get('wallet_address') or request.headers.get('X-Wallet-Address') or '').strip()
        if not wallet_address or not validate_wallet_address(wallet_address):
            return jsonify({"error": "Could not determine paying wallet from X-PAYMENT"}), 400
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
            if agentlink_res:
                out["agentlink"] = {
                    "verified": agentlink_res["verified"],
                    "chainId": agentlink_res.get("chainId"),
                    "reason": agentlink_res.get("reason")
                }
                if agentlink_res["verified"]:
                    out["agentlink"]["agent"] = mask_wallet_address(agentlink_res["agent"])
                    out["agentlink"]["owner"] = mask_wallet_address(agentlink_res["owner"])
            resp = jsonify(out)
            if result.get("settlement_tx_hash"):
                import base64 as _b64, json as _json
                _pr = _b64.b64encode(_json.dumps({
                    "success": True, "txHash": result["settlement_tx_hash"],
                    "network": result.get("deposit_currency", "USDC"),
                }).encode()).decode()
                resp.headers['X-PAYMENT-RESPONSE'] = _pr   # v1
                resp.headers['PAYMENT-RESPONSE'] = _pr      # v2 (SDK header name)
            return resp
        r402 = jsonify({"error": result.get("error") or "Payment failed", "payment": result})
        r402.status_code = 402
        return _attach_x402_v2_header(r402, minutes_wanted, result.get("error") or "Payment failed")

    # --- No payment: report access or 402 with terms ---
    wallet_address = (request.args.get('wallet_address') or request.headers.get('X-Wallet-Address') or '').strip()
    if wallet_address and validate_wallet_address(wallet_address):
        status = get_wallet_access_status(wallet_address)
        if status.get('verified') and status.get('remaining_minutes', 0) > 0:
            out = {"access": True, "remaining_minutes": status.get('remaining_minutes')}
            if agentlink_res:
                out["agentlink"] = {
                    "verified": agentlink_res["verified"],
                    "chainId": agentlink_res.get("chainId"),
                    "reason": agentlink_res.get("reason")
                }
                if agentlink_res["verified"]:
                    out["agentlink"]["agent"] = mask_wallet_address(agentlink_res["agent"])
                    out["agentlink"]["owner"] = mask_wallet_address(agentlink_res["owner"])
            return jsonify(out)
    # Version-negotiated body (v1 default) + v2 PAYMENT-REQUIRED header — covers JS + Python x402 SDKs.
    return _x402_payment_required(minutes_wanted, "Payment required for access")


def _attach_x402_v2_header(resp, minutes_wanted=0.0, error=None):
    """Add the x402 v2 X-PAYMENT-REQUIRED header to a 402 (alongside the JSON body)."""
    try:
        from x402_verifier import encode_payment_required_header, PAYMENT_REQUIRED_HEADER
    except ImportError:
        try:
            from axonos_gate.x402_verifier import encode_payment_required_header, PAYMENT_REQUIRED_HEADER
        except ImportError:
            return resp
    try:
        resp.headers[PAYMENT_REQUIRED_HEADER] = encode_payment_required_header(minutes_wanted, error)
    except Exception as exc:
        logger.debug("x402 v2 header encode failed: %s", exc)
    return resp


def _x402_payment_required(minutes_wanted=0.0, error=None):
    """
    Build a 402 response: version-negotiated JSON body (v1 by default — the shape
    the Coinbase x402-fetch JS SDK reads from the body, incl. `resource` as a URL;
    ?x402_version=2 opts into the CAIP-2 body) PLUS the v2 PAYMENT-REQUIRED header
    (which the Python x402 SDK reads). Serves both SDK families at once.
    """
    if payment_required_for_version is None or resolve_x402_body_version is None:
        body = payment_required_body(error=error) if payment_required_body else {"error": error or "Payment required"}
        resp = jsonify(body)
        resp.status_code = 402
        return _attach_x402_v2_header(resp, minutes_wanted, error)
    explicit = request.args.get('x402_version') or request.headers.get('X-X402-Version')
    version = resolve_x402_body_version(explicit)
    resp = jsonify(payment_required_for_version(version, minutes_wanted, error))
    resp.status_code = 402
    return _attach_x402_v2_header(resp, minutes_wanted, error)


@app.route('/api/x402/settle', methods=['POST', 'OPTIONS'])
def api_x402_settle():
    """
    Settle an x402 payment. The signed EIP-3009 authorization is supplied in the
    X-PAYMENT header (base64 x402 payload). Requires an authenticated wallet.
    On success, USDC is settled on-chain and minutes are credited.
    """
    if request.method == 'OPTIONS':
        return '', 200
    if settle_x402_payment is None:
        return jsonify({"verified": False, "error": "x402 settlement unavailable"}), 503
    x_payment = request.headers.get('X-PAYMENT') or request.headers.get('PAYMENT-SIGNATURE') or ''
    if not x_payment:
        if payment_required_body is not None:
            body = payment_required_body(error="X-PAYMENT header required")
            resp = jsonify(body)
            resp.status_code = 402
            return resp
        return jsonify({"verified": False, "error": "X-PAYMENT header required"}), 402
    data = request.get_json(silent=True) or {}
    wallet_address = (
        data.get("wallet_address")
        or request.headers.get('X-Wallet-Address')
        or ''
    ).strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"verified": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    result = settle_x402_payment(
        authenticated_wallet=wallet_address,
        x_payment_header=x_payment,
        attribution_context=None,
    )
    if result.get("verified") or verify_usdc_deposit_is_pending(result):
        try:
            token, ttl = _issue_gate_auth_token(wallet_address)
            result = dict(result)
            result["auth_token"] = token
            result["auth_token_expires_in_seconds"] = ttl
        except Exception as ex:
            logger.warning("Auth token refresh failed for %s: %s", mask_wallet_address(wallet_address), ex)
        resp = jsonify(result)
        # Echo settlement proof in X-PAYMENT-RESPONSE per the x402 convention.
        if result.get("settlement_tx_hash"):
            import base64 as _b64
            import json as _json
            _pr = _b64.b64encode(
                _json.dumps({
                    "success": True,
                    "txHash": result["settlement_tx_hash"],
                    "network": result.get("deposit_currency", "USDC"),
                }).encode()
            ).decode()
            resp.headers['X-PAYMENT-RESPONSE'] = _pr
            resp.headers['PAYMENT-RESPONSE'] = _pr
        if "headers" in result:
            for k, v in result["headers"].items():
                resp.headers[k] = v
        return resp
    resp = jsonify(result)
    if "headers" in result:
        for k, v in result["headers"].items():
            resp.headers[k] = v
    return resp, 400


@app.route('/api/x402/session', methods=['POST', 'OPTIONS'])
def api_x402_session():
    """
    One-shot agent loop: pay via x402 (if needed) and claim an SSH session.

    After signing the ordinary wallet challenge, an x402 client can pay and
    provision in one call. The EIP-3009 signature authorizes the payment only;
    the existing wallet token authorizes the session and its SSH public key.

    Body: { wallet_address, ssh_pubkey, requested_profile? }
    Header: existing wallet auth token, plus X-PAYMENT (x402 EIP-3009 payload)
            if funding is needed. A funded address is not ownership proof.

    Flow:
      1. Authenticate the requested wallet with the existing token mechanism.
      2. If X-PAYMENT present → verify and settle it; else use prepaid minutes.
      3. Claim an SSH session with the agent's pubkey.
      4. Only after a granted claim, issue and return the wallet auth token.

    On insufficient funds and no payment → HTTP 402 with x402 payment requirements.
    """
    if request.method == 'OPTIONS':
        return '', 200
    # Capture once so the payment and the resulting session share the same
    # sanitized, GPC-aware browser attribution capability. Headless agents
    # simply omit the header and remain unattributed.
    request_attribution_context = _request_attribution_context()
    # Browser attribution becomes authoritative only after wallet ownership is
    # established by the existing token verifier, independently of payment.
    attribution_context = None
    if not _session_mgr_available:
        return jsonify({"granted": False, "error": "Session manager unavailable"}), 503

    data = request.get_json(silent=True) or {}
    wallet_address = (data.get("wallet_address") or request.headers.get('X-Wallet-Address') or '').strip()
    x_payment = request.headers.get('X-PAYMENT') or request.headers.get('PAYMENT-SIGNATURE') or ''

    # A demo identity has no key to sign a payment with and no SSH path; refuse
    # before any settlement or claim work is attempted.
    guest_err = _guest_denied(wallet_address, "The agent payment API")
    if guest_err:
        return guest_err

    # Passive AgentLink verification if enabled and header is present
    agentlink_res = None
    if (os.getenv("AXGT_AGENTLINK_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on"):
        agentlink_header = request.headers.get('agentlink') or request.headers.get('AgentLink') or request.headers.get('AGENTLINK')
        if agentlink_header:
            try:
                expected_uri = (os.getenv("X402_RESOURCE_URL") or "").strip()
                if not expected_uri or not expected_uri.endswith("/api/x402/session"):
                    base_url = (os.getenv("AXGT_PUBLIC_BASE_URL") or "").strip().rstrip("/")
                    if not base_url:
                        base_url = "https://app.axonos.io"
                    expected_uri = base_url + "/api/x402/session"
                res = verify_agentlink_header(agentlink_header, expected_uri)
                agentlink_res = res
                if res.get("verified"):
                    logger.info(
                        "AgentLink verified passively for session: agent: %s, owner: %s",
                        mask_wallet_address(res["agent"]),
                        mask_wallet_address(res["owner"])
                    )
            except Exception as e:
                logger.warning("AgentLink passive verification crashed on session: %s", e)

    # 402-before-validation: an unpaid request (no X-PAYMENT) with no prepaid
    # minutes must get a 402 with x402 payment requirements BEFORE we reject a
    # missing/invalid wallet_address or ssh_pubkey. An unauthenticated x402/Bazaar
    # validation probe (e.g. empty body) MUST see 402 Payment Required, not 400.
    wallet_prepaid = False
    if not x_payment and wallet_address and validate_wallet_address(wallet_address):
        _st = get_wallet_access_status(wallet_address, consume_usage=False)
        wallet_prepaid = bool(_st.get("verified") and _st.get("remaining_minutes", 0) > 0)
    if unpaid_session_requires_402 is not None and unpaid_session_requires_402(bool(x_payment), wallet_prepaid):
        if payment_required_body is None:
            return jsonify({"granted": False, "error": "Payment required"}), 402
        return _x402_payment_required(0.0, "Payment required: include an X-PAYMENT header or pre-fund the wallet")

    # Balance availability is not identity. Reuse the ordinary wallet-bound
    # bearer checks before a prepaid request can supply a session SSH key.
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"granted": False, "error": "Valid wallet_address required"}), 400
    wallet_address = wallet_address.lower()
    auth_error = _require_auth_token(wallet_address)
    if auth_error:
        response, status_code = auth_error
        return jsonify({**response.get_json(), "granted": False}), status_code
    attribution_context = None  # Agent x402 sessions are excluded from attribution.
    # SSH is the agent-usable session type (text I/O). A pubkey is mandatory.
    ssh_pubkey = validate_ssh_public_key(data.get('ssh_pubkey'))
    if not ssh_pubkey:
        return jsonify({"granted": False, "error": "A valid ssh_pubkey is required for an agent SSH session"}), 400
    requested_profile = (data.get("requested_profile") or '').strip() or None

    settle_result = None
    if x_payment:
        if settle_x402_payment is None:
            return jsonify({"granted": False, "error": "x402 settlement unavailable"}), 503
        settle_result = settle_x402_payment(
            authenticated_wallet=wallet_address,
            x_payment_header=x_payment,
            attribution_context=None,
        )
        if not (settle_result.get("verified") or verify_usdc_deposit_is_pending(settle_result)):
            resp = jsonify({"granted": False, "error": settle_result.get("error") or "Payment failed", "payment": settle_result})
            if "headers" in settle_result:
                for k, v in settle_result["headers"].items():
                    resp.headers[k] = v
            resp.status_code = 400
            return resp
        # Confirmation can take long enough for a token to expire or be revoked.
        # Preserve any completed payment, but do not claim with stale authority.
        auth_error = _require_auth_token(wallet_address)
        if auth_error:
            response, status_code = auth_error
            failure = response.get_json()
            if status_code == 503:
                message = "Identity database unavailable after payment verification; retry session claim after recovery"
                failure.update(error=message, reason=message)
            return jsonify({**failure, "granted": False, "payment": settle_result}), status_code

    claim = try_claim_session(
        wallet_address,
        requested_profile=requested_profile,
        requested_ssh=True,
        ssh_pubkey=ssh_pubkey,
        attribution_context=attribution_context,
    )
    out = dict(claim)
    if settle_result is not None:
        out["payment"] = {
            "verified": settle_result.get("verified"),
            "credited_minutes": settle_result.get("credited_minutes"),
            "settlement_tx_hash": settle_result.get("settlement_tx_hash"),
        }
        if "extension_responses" in settle_result:
            out["payment"]["extension_responses"] = settle_result["extension_responses"]

    if agentlink_res:
        out["agentlink"] = {
            "verified": agentlink_res["verified"],
            "chainId": agentlink_res.get("chainId"),
            "reason": agentlink_res.get("reason")
        }
        if agentlink_res["verified"]:
            out["agentlink"]["agent"] = mask_wallet_address(agentlink_res["agent"])
            out["agentlink"]["owner"] = mask_wallet_address(agentlink_res["owner"])

    auth_token = None
    auth_ttl = None
    if claim.get("granted"):
        try:
            from axonos_gate.session_manager import session_grace_seconds
        except ImportError:
            from session_manager import session_grace_seconds
        remaining_seconds = claim.get("remaining_seconds", 3600)
        custom_ttl = max(_AUTH_TOKEN_TTL, remaining_seconds + session_grace_seconds())
        try:
            auth_token, auth_ttl = _issue_gate_auth_token(wallet_address, custom_ttl=custom_ttl)
        except Exception as ex:
            logger.warning("x402/session token issue failed for %s: %s", mask_wallet_address(wallet_address), ex)

    if auth_token:
        out["auth_token"] = auth_token
        out["auth_token_expires_in_seconds"] = auth_ttl

    resp = jsonify(out)
    if settle_result and settle_result.get("settlement_tx_hash"):
        import base64 as _b64
        import json as _json
        _pr = _b64.b64encode(_json.dumps({
            "success": True,
            "txHash": settle_result["settlement_tx_hash"],
            "network": settle_result.get("deposit_currency", "USDC"),
        }).encode()).decode()
        resp.headers['X-PAYMENT-RESPONSE'] = _pr
        resp.headers['PAYMENT-RESPONSE'] = _pr
    if settle_result and "headers" in settle_result:
        for k, v in settle_result["headers"].items():
            resp.headers[k] = v
    resp.status_code = 200 if claim.get("granted") else 409
    return resp


@app.route('/api/config', methods=['GET'])
def api_config():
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

    return jsonify({
        **stripe_payments.public_config(),
        'guest_mode_enabled': _guest_mode_ready(),
        'axgt_contract_address': (os.getenv("AXGT_CONTRACT_ADDRESS") or "").strip() or None,
        'axgt_chain_id': (os.getenv("AXGT_CHAIN_ID") or "").strip() or None,
        'axgt_revenue_wallet': (os.getenv("AXGT_REVENUE_WALLET") or "").strip() or None,
        'axgt_token_decimals': axgt_token_decimals,
        'axgt_min_deposit': policy.get("min_deposit"),
        'axgt_credit_per_100_axgt_minutes': policy.get("credit_per_100_axgt_minutes"),
        'eth_deposits_enabled': policy.get("eth_deposits_enabled"),
        'eth_min_deposit': policy.get("eth_min_deposit"),
        'eth_credit_per_eth_minutes': policy.get("eth_credit_per_eth_minutes"),
        'axgt_warning_threshold_minutes': policy.get("warning_threshold_minutes"),
        'min_axgt_deposit_minutes': policy.get("min_axgt_deposit_minutes"),
        'min_eth_deposit_minutes': policy.get("min_eth_deposit_minutes"),
        'axgt_direct_deposits_enabled': policy.get("axgt_direct_deposits_enabled"),
        'usdc_deposits_enabled': policy.get("usdc_deposits_enabled"),
        'axgt_bonus_percent': policy.get("axgt_bonus_percent"),
        'dynamic_pricing_enabled': policy.get("dynamic_pricing_enabled"),
        'usd_per_hour': policy.get("usd_per_hour"),
        'usdc_contract_address': (os.getenv("USDC_CONTRACT_ADDRESS") or "").strip() or None,
        'usdc_chain_id': (os.getenv("USDC_CHAIN_ID") or "8453").strip() or None,
        'usdc_network': (os.getenv("USDC_NETWORK") or "base").strip() or None,
        'usdc_min_deposit': policy.get("usdc_min_deposit"),
        'usdc_credit_per_usdc_minutes': policy.get("usdc_credit_per_usdc_minutes"),
        'min_usdc_deposit_minutes': policy.get("min_usdc_deposit_minutes"),
        'axgt_discount_tiers': policy.get("axgt_discount_tiers", []),
        'multi_session_enabled': (
            _env_truthy("AXGT_USER_CONTAINER_ENABLED")
            and _env_truthy("AXGT_MULTI_SESSION_ENABLED", True)
        ),
        'gpu_profiles_enabled': (os.getenv("AXGT_GPU_PROFILES_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")),
        'gpu_profiles': {'small': 1, 'medium': 2, 'large': 4, 'max': 8},
        'gpu_weighted_billing_enabled': policy.get("gpu_weighted_billing_enabled", False),
        'persistent_storage_enabled': (os.getenv("AXGT_PERSISTENT_STORAGE_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")),
        'persistent_storage_gb_hour_cost_minutes': storage_cost,
        'persistent_storage_min_balance_limit_minutes': min_balance_limit,
        'session_claim_timeout_seconds': session_claim_timeout_seconds(),
        'hide_beta_badge': _env_truthy("AXONOS_HIDE_BETA_BADGE", True),
        **(
            webrtc_config.public_config()
            if webrtc_config is not None
            else {
                "webrtc_enabled": False,
                "webrtc_fallback_enabled": not _env_truthy(
                    "AXGT_USER_CONTAINER_ENABLED"
                ),
            }
        ),
    })


@app.route('/api/discount/quote', methods=['GET', 'OPTIONS'])
def api_discount_quote():
    """Return the discount tier + final ETH price for a wallet's on-chain AXGT balance.

    Query params:
        wallet_address (required): 0x... wallet to quote.
        base_eth (optional): override the ETH price to discount; defaults to ETH_MIN_DEPOSIT.

    The backend always re-fetches the AXGT balance on-chain (no client trust)
    and resolves the tier from the server-side configuration. On RPC failure
    the response sets balance_check_ok=False and falls back to no discount —
    callers should display the result and let the user retry.
    """
    if request.method == 'OPTIONS':
        return '', 200
    wallet_address = (request.args.get('wallet_address') or request.headers.get('X-Wallet-Address') or '').strip()
    if not wallet_address:
        return jsonify({'ok': False, 'error': 'wallet_address is required'}), 400
    if not validate_wallet_address(wallet_address):
        return jsonify({'ok': False, 'error': 'Invalid wallet address format.'}), 400
    try:
        try:
            from . import discount as _disc
        except ImportError:
            try:
                from axonos_gate import discount as _disc
            except ImportError:
                import discount as _disc  # type: ignore[no-redef]
    except ImportError:
        return jsonify({'ok': False, 'error': 'Discount module unavailable'}), 503

    from decimal import Decimal as _D, InvalidOperation as _IO
    policy = get_credit_policy()
    # currency: 'eth' (default) or 'usdc'. The AXGT tier/discount is identical
    # across currencies; only the denomination and credit rate differ.
    currency = (request.args.get('currency') or 'eth').strip().lower()
    if currency not in ('eth', 'usdc', 'axgt'):
        return jsonify({'ok': False, 'error': 'Invalid currency (eth|usdc|axgt)'}), 400

    base_amount_raw = (request.args.get('base_amount') or request.args.get('base_eth') or '').strip()
    if currency == 'usdc':
        default_base = str(policy.get('usdc_min_deposit') or '1')
        rate = _D(str(policy.get('usdc_credit_per_usdc_minutes') or 60))
    elif currency == 'axgt':
        default_base = str(policy.get('min_deposit') or '100')
        # credit_per_100_axgt_minutes is minutes per 100 AXGT → per-AXGT rate.
        rate = _D(str(policy.get('credit_per_100_axgt_minutes') or 60)) / _D('100')
    else:
        default_base = str(policy.get('eth_min_deposit') or '0.0005')
        rate = _D(str(policy.get('eth_credit_per_eth_minutes') or 120000))

    if base_amount_raw:
        try:
            base_amount = _D(base_amount_raw)
            if base_amount <= 0:
                raise _IO("base_amount must be positive")
        except (_IO, ValueError):
            return jsonify({'ok': False, 'error': 'Invalid base_amount value'}), 400
    else:
        try:
            base_amount = _D(default_base)
        except (_IO, ValueError):
            base_amount = _D('1') if currency == 'usdc' else _D('0.0005')

    bal = _disc.fetch_axgt_balance(wallet_address)
    floor_axgt = bal.floor_axgt() if bal.ok else 0
    tier = _disc.resolve_tier(floor_axgt) if bal.ok else _disc.resolve_tier(0)

    if currency == 'axgt':
        # Model B: paying IN AXGT has NO holder tier — just a flat +bonus rate
        # (and live USD pricing when enabled). Holder tiers apply only on ETH/USDC.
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
        final_amount = base_amount  # no discount on the amount itself
        est = None
        if _po is not None and _po.oracle_enabled():
            est = _po.minutes_for_axgt(base_amount)  # includes bonus + live price
        if est is None:
            bonus = _D(str(_po.axgt_bonus_pct())) if _po is not None else _D('25')
            est = float(base_amount * rate * (_D('1') + bonus / _D('100')))
        estimated_minutes = est
    else:
        discount_pct_for_quote = tier.discount_percent if bal.ok else 0.0
        final_amount = _disc.apply_discount(base_amount, discount_pct_for_quote)
        # Base minutes: live USD value for ETH when the oracle is on; else fixed rate.
        # (USDC stays fixed — it's a stablecoin pegged to the $1/min baseline.)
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

    resp = {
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
    # Back-compat aliases: existing ETH frontend reads base_eth/final_eth.
    if currency == 'eth':
        resp['base_eth'] = resp['base_amount']
        resp['final_eth'] = resp['final_amount']
        resp['eth_credit_per_eth_minutes'] = float(policy.get('eth_credit_per_eth_minutes') or 120000)
    elif currency == 'axgt':
        resp['base_axgt'] = resp['base_amount']
        resp['final_axgt'] = resp['final_amount']
        resp['credit_per_100_axgt_minutes'] = float(policy.get('credit_per_100_axgt_minutes') or 60)
    else:
        resp['base_usdc'] = resp['base_amount']
        resp['final_usdc'] = resp['final_amount']
        resp['usdc_credit_per_usdc_minutes'] = float(policy.get('usdc_credit_per_usdc_minutes') or 60)
    return jsonify(resp)


def _require_admin():
    """Require AXGT_ADMIN_SECRET. Returns None on success, or (response, status)."""
    secret = (os.getenv("AXGT_ADMIN_SECRET") or "").strip()
    if not secret:
        return jsonify({"error": "Admin API disabled"}), 503
    provided = (request.headers.get("X-AXGT-Admin-Secret") or request.args.get("admin_secret") or "").strip()
    if provided != secret:
        return jsonify({"error": "Unauthorized"}), 401
    return None


@app.route('/api/admin/credit-minutes', methods=['POST', 'OPTIONS'])
def api_admin_credit_minutes():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    try:
        from axonos_gate import deposit_ledger
    except ImportError:
        import deposit_ledger
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    minutes = data.get("minutes")
    notes = (data.get("notes") or "").strip() or None
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    try:
        minutes = float(minutes)
        if minutes <= 0:
            raise ValueError("minutes must be positive")
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Positive minutes required"}), 400
    ok, remaining, error = deposit_ledger.credit_wallet_minutes(wallet, minutes, notes=notes, created_by="admin_api")
    if not ok:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({"ok": True, "remaining_minutes": remaining})


@app.route('/api/admin/guest-invite', methods=['POST', 'OPTIONS'])
def api_admin_guest_invite():
    """Mint a demo invite. The raw token is returned here and nowhere else."""
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    if guest_mode is None:
        return jsonify({"ok": False, "error": "Guest mode unavailable"}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    result = guest_mode.mint_invite(
        label=data.get("label"),
        max_uses=data.get("max_uses", 1),
        session_minutes=data.get("session_minutes"),
        allowed_profiles=data.get("allowed_profiles"),
        allowed_templates=data.get("allowed_templates"),
        ttl_hours=data.get("ttl_hours"),
        created_by="admin_api",
    )
    if not result.get("ok"):
        return jsonify(result), _guest_http_status(result)
    return jsonify(result)


@app.route('/api/admin/guest-invite/revoke', methods=['POST', 'OPTIONS'])
def api_admin_guest_invite_revoke():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    if guest_mode is None:
        return jsonify({"ok": False, "error": "Guest mode unavailable"}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    target = (data.get("token") or data.get("token_hash") or "").strip()
    if not target:
        return jsonify({"ok": False, "error": "token or token_hash is required"}), 400
    result = guest_mode.revoke_invite(target)
    if not result.get("ok"):
        status = 404 if result.get("error_code") == "invite_not_found" else _guest_http_status(result)
        return jsonify(result), status
    return jsonify(result)


@app.route('/api/admin/guest-invites', methods=['GET', 'OPTIONS'])
def api_admin_guest_invites():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    if guest_mode is None:
        return jsonify({"ok": False, "error": "Guest mode unavailable"}), 503
    result = guest_mode.list_invites(limit=request.args.get("limit", 100))
    if not result.get("ok"):
        return jsonify(result), _guest_http_status(result)
    return jsonify(result)


@app.route('/api/admin/refund-minutes', methods=['POST', 'OPTIONS'])
def api_admin_refund_minutes():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    try:
        from axonos_gate import deposit_ledger
    except ImportError:
        import deposit_ledger
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    minutes = data.get("minutes")
    notes = (data.get("notes") or "").strip() or None
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    try:
        minutes = float(minutes)
        if minutes <= 0:
            raise ValueError("minutes must be positive")
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Positive minutes required"}), 400
    ok, remaining, error = deposit_ledger.refund_wallet_minutes(wallet, minutes, notes=notes, created_by="admin_api")
    if not ok:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({"ok": True, "remaining_minutes": remaining})


@app.route('/api/admin/adjust-balance', methods=['POST', 'OPTIONS'])
def api_admin_adjust_balance():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    try:
        from axonos_gate import deposit_ledger
    except ImportError:
        import deposit_ledger
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    minutes_delta = data.get("minutes_delta")
    notes = (data.get("notes") or "").strip() or None
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    try:
        minutes_delta = float(minutes_delta)
        if minutes_delta == 0:
            raise ValueError("minutes_delta must be non-zero")
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Non-zero minutes_delta required"}), 400
    ok, remaining, error = deposit_ledger.adjust_wallet_balance(wallet, minutes_delta, notes=notes, created_by="admin_api")
    if not ok:
        return jsonify({"ok": False, "error": error}), 400
    return jsonify({"ok": True, "remaining_minutes": remaining})


@app.route('/api/admin/ledger', methods=['GET', 'OPTIONS'])
def api_admin_ledger():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    try:
        from axonos_gate import deposit_ledger
    except ImportError:
        import deposit_ledger
    wallet = (request.args.get("wallet_address") or "").strip()
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"error": "Valid wallet_address required"}), 400
    limit = request.args.get("limit", "100")
    try:
        limit = min(500, max(1, int(limit)))
    except ValueError:
        limit = 100
    entries = deposit_ledger.get_wallet_ledger(wallet, limit=limit)
    return jsonify({"wallet_address": wallet, "ledger": entries})


# ---------------------------------------------------------------------------
# Telemetry admin endpoints
# ---------------------------------------------------------------------------

def _telemetry_pg_query(query, params=None):
    conn = _gate_pg_get_connection()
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


@app.route('/api/admin/telemetry/summary', methods=['GET', 'OPTIONS'])
def api_admin_telemetry_summary():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    rows, e = _telemetry_pg_query("""
        SELECT
            COUNT(*) AS total_sessions,
            COUNT(DISTINCT wallet_address) AS unique_wallets,
            COUNT(CASE WHEN allocation_status='failed' THEN 1 END) AS failed_allocations,
            COUNT(CASE WHEN status='active' THEN 1 END) AS active_sessions,
            COALESCE(ROUND(SUM(last_heartbeat - started_at)::numeric / 60, 2), 0) AS total_wall_minutes,
            COALESCE(MIN(started_at), 0) AS first_session_ts,
            COALESCE(MAX(started_at), 0) AS last_session_ts
        FROM axgt_sessions
    """)
    if e:
        return jsonify({"error": e}), 500
    s = rows[0]
    dep, _ = _telemetry_pg_query("""
        SELECT
            COALESCE(SUM(credited_minutes_total), 0) AS total_credited,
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
    wr, _ = _telemetry_pg_query("""
        SELECT
            COUNT(*) AS total,
            COUNT(CASE WHEN state='closed' THEN 1 END) AS closed,
            COUNT(CASE WHEN state='failed' THEN 1 END) AS failed,
            COUNT(CASE WHEN answer_sdp IS NOT NULL THEN 1 END) AS answered
        FROM axgt_webrtc_signaling
    """)
    w = (wr or [{}])[0]
    return jsonify({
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
    })


@app.route('/api/admin/telemetry/sessions', methods=['GET', 'OPTIONS'])
def api_admin_telemetry_sessions():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    limit = min(1000, max(1, int(request.args.get("limit", "300") or "300")))
    rows, e = _telemetry_pg_query("""
        SELECT
            id, wallet_address, requested_profile, gpu_ids,
            container_id, allocation_status, status,
            started_at, last_heartbeat, expires_at,
            ROUND(((last_heartbeat - started_at) / 60)::numeric, 2) AS duration_minutes
        FROM axgt_sessions
        ORDER BY started_at DESC
        LIMIT %s
    """, (limit,))
    if e:
        return jsonify({"error": e}), 500
    for r in rows:
        r["id"] = int(r["id"])
        r["duration_minutes"] = float(r.get("duration_minutes") or 0)
        for k in ("started_at", "last_heartbeat", "expires_at"):
            r[k] = float(r.get(k) or 0)
    return jsonify({"sessions": rows, "count": len(rows)})


@app.route('/api/admin/telemetry/wallets', methods=['GET', 'OPTIONS'])
def api_admin_telemetry_wallets():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    rows, e = _telemetry_pg_query("""
        SELECT
            s.wallet_address,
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
    if e:
        return jsonify({"error": e}), 500
    for r in rows:
        for k in ("first_session_ts", "last_session_ts"):
            r[k] = float(r.get(k) or 0)
        for k in ("total_wall_minutes", "credited_minutes", "consumed_minutes", "remaining_minutes"):
            r[k] = float(r.get(k) or 0)
        for k in ("total_sessions", "failed_sessions", "max_sessions", "small_sessions"):
            r[k] = int(r.get(k) or 0)
    return jsonify({"wallets": rows})


@app.route('/api/admin/telemetry/events', methods=['GET', 'OPTIONS'])
def api_admin_telemetry_events():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    limit = min(500, max(1, int(request.args.get("limit", "100") or "100")))
    rows, e = _telemetry_pg_query("""
        SELECT
            id, wallet_address, event_type,
            ROUND(minutes_delta::numeric, 4) AS minutes_delta,
            ROUND(balance_after_minutes::numeric, 2) AS balance_after_minutes,
            reference_tx_hash, reference_session_id, notes, created_at, created_by
        FROM axgt_ledger
        ORDER BY id DESC
        LIMIT %s
    """, (limit,))
    if e:
        return jsonify({"error": e}), 500
    for r in rows:
        r["id"] = int(r["id"])
        r["created_at"] = float(r.get("created_at") or 0)
        for k in ("minutes_delta", "balance_after_minutes"):
            r[k] = float(r.get(k) or 0)
    return jsonify({"events": rows, "count": len(rows)})


@app.route('/api/admin/telemetry/webrtc', methods=['GET', 'OPTIONS'])
def api_admin_telemetry_webrtc():
    if request.method == 'OPTIONS':
        return '', 200
    err = _require_admin()
    if err:
        return err
    rows, e = _telemetry_pg_query("""
        SELECT
            wallet_address, state,
            offer_sdp IS NOT NULL AS has_offer,
            answer_sdp IS NOT NULL AS has_answer,
            last_error, created_at, updated_at,
            ROUND((updated_at - created_at)::numeric, 1) AS duration_seconds
        FROM axgt_webrtc_signaling
        ORDER BY created_at DESC
        LIMIT 500
    """)
    if e:
        return jsonify({"error": e}), 500
    for r in rows:
        for k in ("created_at", "updated_at"):
            r[k] = float(r.get(k) or 0)
        r["duration_seconds"] = float(r.get("duration_seconds") or 0)
    brows, _ = _telemetry_pg_query("""
        SELECT state, COUNT(*) AS count FROM axgt_webrtc_signaling GROUP BY state
    """)
    breakdown = {r["state"]: int(r["count"]) for r in (brows or [])}
    return jsonify({"sessions": rows, "count": len(rows), "breakdown": breakdown})


def _require_auth_token(wallet_address: str):
    """Validate auth token from cookie / header / query. Returns None on success, or (response, status)."""
    wallet_norm = (wallet_address or "").strip().lower()
    if not wallet_norm:
        return jsonify({"error": "Valid wallet_address required"}), 400
    # Each explicit/query/cookie candidate is independently wallet-bound. This
    # lets a guest header replace an old wallet cookie, while a newer valid
    # cookie can recover from a stale JS header after concurrent rotation.
    token = _resolve_gate_auth_token(wallet_norm)
    if token is False:
        # Not a credential problem: say so instead of a misleading 401.
        msg = "Session DB unavailable. Nothing was changed; retry in a moment."
        return jsonify({"error": msg, "reason": msg, "retryable": True}), 503
    if not token:
        return jsonify({"error": "Valid auth token required"}), 401
    if token.startswith("p."):
        g.axon_account_wallet = wallet_norm
    return None


def _terminal_origin_from_request():
    if _terminal_gateway is None:
        return None
    return _terminal_gateway.exact_request_origin(
        request.headers.get("Origin"),
        request.headers.get("Host"),
        request.headers.get("X-Forwarded-Proto"),
        request.environ.get("wsgi.url_scheme") or request.scheme,
        _terminal_gateway.configured_public_origin(),
    )


@app.route('/api/terminal/ticket', methods=['POST', 'OPTIONS'])
def api_terminal_ticket():
    """Mint a one-use capability for an exact active SSH session."""
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    wallet_address = (data.get("wallet_address") or "").strip()
    if _terminal_gateway is None or not _session_mgr_available:
        logger.warning(
            "terminal_ticket outcome=unavailable gateway=%s session_manager=%s wallet=%s",
            _terminal_gateway is not None,
            _session_mgr_available,
            mask_wallet_address(wallet_address),
        )
        return jsonify({"ok": False, "error": "Web terminal unavailable"}), 503
    origin = _terminal_origin_from_request()
    if not origin:
        logger.warning(
            "terminal_ticket outcome=origin_rejected wallet=%s origin_present=%s "
            "host_present=%s forwarded_proto_present=%s",
            mask_wallet_address(wallet_address),
            bool(request.headers.get("Origin")),
            bool(request.headers.get("Host")),
            bool(request.headers.get("X-Forwarded-Proto")),
        )
        return jsonify({"ok": False, "error": "Exact same-origin request required"}), 403
    if not wallet_address or not validate_wallet_address(wallet_address):
        logger.info("terminal_ticket outcome=wallet_rejected wallet=***")
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    if _rate_limiter is not None:
        client_ip = (
            request.headers.get("X-Forwarded-For")
            or request.remote_addr
            or "unknown"
        ).split(",", 1)[0].strip()
        if not _rate_limiter.allow(
            f"{client_ip}|terminal-ticket|{wallet_address.lower()}"
        ):
            logger.warning(
                "terminal_ticket outcome=rate_limited wallet=%s",
                mask_wallet_address(wallet_address),
            )
            return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        logger.warning(
            "terminal_ticket outcome=auth_rejected wallet=%s token_present=%s",
            mask_wallet_address(wallet_address),
            bool(
                request.cookies.get(
                    os.getenv("AXGT_AUTH_COOKIE_NAME", "axgt_auth_token").strip()
                )
                or request.headers.get("X-AXGT-Auth-Token")
                or request.args.get("auth_token")
            ),
        )
        return auth_err
    try:
        ticket_session_id = _optional_session_id(data.get("session_id"))
        payload = (
            _terminal_gateway.issue_terminal_ticket(
                wallet_address, origin, session_id=ticket_session_id
            )
            if ticket_session_id is not None
            else _terminal_gateway.issue_terminal_ticket(wallet_address, origin)
        )
    except _terminal_gateway.TerminalGatewayError as exc:
        logger.warning(
            "terminal_ticket outcome=issue_failed wallet=%s code=%s status=%s",
            mask_wallet_address(wallet_address),
            exc.code,
            exc.status,
        )
        return jsonify({
            "ok": False,
            "error": exc.message,
            "code": exc.code,
            "error_code": exc.code,
        }), exc.status
    except Exception as exc:
        logger.error(
            "terminal_ticket outcome=issue_failed wallet=%s code=internal_error "
            "error_type=%s",
            mask_wallet_address(wallet_address),
            type(exc).__name__,
        )
        return jsonify({
            "ok": False,
            "error": "Terminal ticket service is temporarily unavailable",
            "code": "ticket_store_unavailable",
            "error_code": "ticket_store_unavailable",
        }), 503
    logger.info(
        "terminal_ticket outcome=issued wallet=%s",
        mask_wallet_address(wallet_address),
    )
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return response, 200


@app.route('/api/session/status', methods=['GET', 'OPTIONS'])
def api_session_status():
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"error": "Session manager unavailable"}), 503
    wallet_address = (request.args.get('wallet_address') or request.args.get('wallet') or request.headers.get('X-Wallet-Address') or '').strip() or None
    return jsonify(session_status(wallet_address))


@app.route('/api/session/claim', methods=['POST', 'OPTIONS'])
def api_session_claim():
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"granted": False, "error": "Session manager unavailable"}), 503
    data = request.get_json() or {}
    wallet_address = (data.get('wallet_address') or '').strip()
    requested_profile = (data.get('requested_profile') or '').strip() or None
    requested_template_raw = data.get('requested_template')
    if requested_template_raw is not None and not isinstance(requested_template_raw, str):
        return jsonify({
            "granted": False,
            "error": "requested_template must be a string",
        }), 400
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
        return jsonify({
            "granted": False,
            "error": "resume_only must be a JSON boolean",
        }), 400
    resume_only = resume_only_raw is True
    expected_session_id = data.get('expected_session_id')
    if resume_only and (
        isinstance(expected_session_id, bool)
        or not isinstance(expected_session_id, int)
        or expected_session_id <= 0
    ):
        return jsonify({
            "granted": False,
            "error": "A positive integer expected_session_id is required when resume_only is true",
        }), 400
    # Non-resume exact reattach: the viewer names one of the wallet's
    # concurrent sessions and must get that row or a clean mismatch.
    if expected_session_id is not None and (
        isinstance(expected_session_id, bool)
        or not isinstance(expected_session_id, int)
        or expected_session_id <= 0
    ):
        return jsonify({
            "granted": False,
            "error": "expected_session_id must be a positive integer",
        }), 400
    # Additional concurrent session for a wallet that already owns one. Only an
    # explicit JSON true opts in; legacy clients keep reattach semantics.
    new_session_raw = data.get('new_session', False)
    if not isinstance(new_session_raw, bool):
        return jsonify({
            "granted": False,
            "error": "new_session must be a JSON boolean",
        }), 400
    new_session = new_session_raw is True
    if new_session and (resume_only or expected_session_id is not None):
        return jsonify({
            "granted": False,
            "error": (
                "new_session cannot be combined with resume_only or "
                "expected_session_id"
            ),
        }), 400
    launch_request_id_raw = data.get('launch_request_id')
    launch_request_id = validate_launch_request_id(launch_request_id_raw)
    if new_session and launch_request_id is None:
        return jsonify({
            "granted": False,
            "error": (
                "new_session requires a 32-128 character URL-safe "
                "launch_request_id"
            ),
        }), 400
    if not new_session and launch_request_id_raw is not None:
        return jsonify({
            "granted": False,
            "error": "launch_request_id is only valid when new_session is true",
        }), 400
    # Fail closed: only an explicit JSON boolean true opts into a headless SSH
    # session. In particular, bool("false") is True in Python.
    requested_ssh = data.get('requested_ssh') is True
    ssh_pubkey = None
    if requested_ssh:
        ssh_pubkey = validate_ssh_public_key(data.get('ssh_pubkey'))
        if not ssh_pubkey:
            return jsonify({"granted": False, "error": "A valid SSH public key is required for SSH access"}), 400
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"granted": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    claim = try_claim_session(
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
        attribution_context=_authenticated_attribution_context(_request_attribution_context(), wallet_address),
    )
    if launch_request_id is not None:
        # An application response bearing the exact key lets the browser
        # distinguish an authoritative result from a proxy/network failure.
        claim = dict(claim)
        claim.setdefault("launch_request_id", launch_request_id)
        claim.setdefault("launch_request_consumed", False)
    return jsonify(claim)


@app.route('/api/session/heartbeat', methods=['POST', 'OPTIONS'])
def api_session_heartbeat():
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"ok": False, "error": "Session manager unavailable"}), 503
    data = request.get_json() or {}
    wallet_address = (data.get('wallet_address') or '').strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    # Auth: normal wallet auth token (browser) OR the per-session files_key
    # (durable in-container runtime heartbeat, no browser sign-in).
    # Optional daemon presence for diagnostics; never renews a scheduled stop.
    ssh_active = data.get('ssh_active') if isinstance(data.get('ssh_active'), bool) else None
    # session_id: which of the wallet's concurrent sessions this heartbeat
    # keeps alive and bills. Browser viewers send the session they are attached
    # to; the container daemon is resolved from its per-session files_key.
    session_id = data.get('session_id')
    if session_id is not None and (
        isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0
    ):
        return jsonify({"ok": False, "error": "session_id must be a positive integer"}), 400
    session_key = (request.headers.get('X-AXGT-Session-Key') or data.get('session_key') or '').strip()
    if session_key and session_id_for_files_key is not None:
        key_session_id = session_id_for_files_key(wallet_address, session_key)
        if key_session_id is not None:
            return jsonify(session_heartbeat(
                wallet_address, ssh_active=ssh_active, session_id=key_session_id
            ))
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        logger.warning(
            "Heartbeat unauthorized (401) for wallet %s",
            mask_wallet_address(wallet_address),
        )
        return auth_err
    return jsonify(session_heartbeat(wallet_address, ssh_active=ssh_active, session_id=session_id))


@app.route('/api/session/release', methods=['POST', 'OPTIONS'])
def api_session_release():
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"released": False, "error": "Session manager unavailable"}), 503
    data = request.get_json() or {}
    wallet_address = (data.get('wallet_address') or '').strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"released": False, "error": "Valid wallet_address required"}), 400
    expected_session_id = data.get("expected_session_id")
    if expected_session_id is not None and (
        isinstance(expected_session_id, bool)
        or not isinstance(expected_session_id, int)
        or expected_session_id <= 0
    ):
        return jsonify({
            "released": False,
            "error": "expected_session_id must be a positive integer",
        }), 400
    # Auth: wallet token OR per-session files_key (headless/SSH self-release —
    # explicit "stop" for sessions with no browser End-session UI).
    session_key = (request.headers.get('X-AXGT-Session-Key') or data.get('session_key') or '').strip()
    key_session_id = (
        session_id_for_files_key(wallet_address, session_key)
        if session_key and session_id_for_files_key is not None else None
    )
    if key_session_id is not None:
        # A container's self-release ends ITS session only, never the wallet's
        # other concurrent sessions.
        if expected_session_id is None:
            expected_session_id = key_session_id
    else:
        # pagehide's sendBeacon cannot attach X-AXGT-Auth-Token. Guest auth is
        # tab-scoped (not cookie-scoped), so release alone accepts its bearer in
        # the JSON body. Paid-wallet body bearers are deliberately ignored.
        body_auth_token = data.get('auth_token')
        guest_body_authenticated = (
            _is_guest_shaped(wallet_address)
            and isinstance(body_auth_token, str)
            and bool(body_auth_token.strip())
            and _is_gate_auth_token_valid(body_auth_token.strip(), wallet_address)
        )
        if not guest_body_authenticated:
            auth_err = _require_auth_token(wallet_address)
            if auth_err:
                return auth_err
    return jsonify(release_session(
        wallet_address,
        expected_session_id=expected_session_id,
    ))


@app.route('/api/session/annotate', methods=['POST', 'OPTIONS'])
def api_session_annotate():
    """Owner-editable title/notes so concurrent sessions can be told apart."""
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"ok": False, "error": "Session manager unavailable"}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    wallet_address = (data.get('wallet_address') or '').strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    session_id = data.get('session_id')
    if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0:
        return jsonify({"ok": False, "error": "session_id must be a positive integer"}), 400
    title = data.get('title')
    notes = data.get('notes')
    if (title is not None and not isinstance(title, str)) or (notes is not None and not isinstance(notes, str)):
        return jsonify({"ok": False, "error": "title and notes must be strings"}), 400
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    result = annotate_session(wallet_address, session_id, title=title, notes=notes)
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route('/api/session/deadline', methods=['POST', 'OPTIONS'])
def api_session_deadline():
    """Authenticated, exact-session scheduled stop control."""
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"ok": False, "error": "Session manager unavailable"}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    wallet_address = (data.get('wallet_address') or '').strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    session_id = data.get('session_id')
    if isinstance(session_id, bool) or not isinstance(session_id, int) or session_id <= 0:
        return jsonify({"ok": False, "error": "session_id must be a positive integer"}), 400
    if 'stop_at' not in data:
        return jsonify({"ok": False, "error": "stop_at is required (null removes the schedule)"}), 400
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    result = set_session_deadline(wallet_address, session_id, data['stop_at'])
    return jsonify(result), (200 if result.get("ok") else 409)


@app.route('/api/session/restart', methods=['POST', 'OPTIONS'])
def api_session_restart():
    if request.method == 'OPTIONS':
        return '', 200
    if not _session_mgr_available:
        return jsonify({"restarted": False, "error": "Session manager unavailable"}), 503
    data = request.get_json() or {}
    wallet_address = (data.get('wallet_address') or '').strip()
    if not wallet_address or not validate_wallet_address(wallet_address):
        return jsonify({"restarted": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet_address)
    if auth_err:
        return auth_err
    return jsonify(restart_desktop_session(wallet_address))


def _webrtc_sig_allow(wallet_key: str) -> bool:
    """Rate-limit WebRTC signaling per client IP + wallet bucket."""
    global _webrtc_sig_limiter
    if webrtc_config is None:
        return True
    n = webrtc_config.rate_limit_per_minute()
    if n <= 0:
        return True
    if _webrtc_sig_limiter is None:
        _webrtc_sig_limiter = SimpleRateLimiter(limit=n, window_seconds=60)
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown").split(",")[0].strip()
    return _webrtc_sig_limiter.allow(f"{ip}|{wallet_key or '_'}")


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


def _webrtc_agent_scope_from_headers():
    if webrtc_service is None:
        return None
    scope = webrtc_service.resolve_agent_scope(
        request.headers.get("X-AXGT-Session-ID"),
        request.headers.get("X-Wallet-Address") or "",
        request.headers.get("X-AXGT-WebRTC-Token") or "",
        validate_webrtc_agent_identity if _session_mgr_available else None,
    )
    if scope is not None:
        return scope
    # The only fleet-key compatibility path is the explicitly single-container
    # deployment. Multi-session tenants never receive this central secret.
    if _env_truthy("AXGT_USER_CONTAINER_ENABLED"):
        return None
    supplied_key = (request.headers.get("X-AxonOS-WebRTC-Agent-Key") or "").strip()
    expected_key = webrtc_config.agent_internal_key() if webrtc_config is not None else ""
    if (
        not expected_key
        or not supplied_key
        or not secrets.compare_digest(expected_key, supplied_key)
    ):
        return None
    if get_single_active_desktop_session is None:
        return None
    identity = get_single_active_desktop_session()
    if not isinstance(identity, dict):
        return None
    return webrtc_service.scope_from_trusted_identity(
        identity,
        fleet_key_required=True,
    )


@app.route('/api/webrtc/config', methods=['GET', 'OPTIONS'])
def api_webrtc_config():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    st, payload = webrtc_service.handle_config_public()
    return jsonify(payload), st


@app.route('/api/webrtc/session', methods=['POST', 'OPTIONS'])
def api_webrtc_session():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None or webrtc_config is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    wn = wallet.lower()
    if not _webrtc_sig_allow(wn):
        return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
    active_compute_id = _active_webrtc_compute_id(wn, data.get("compute_session_id"))
    st, payload = webrtc_service.handle_create_session(
        wn,
        True,
        active_compute_id,
        data.get("compute_session_id"),
    )
    return jsonify(payload), st


@app.route('/api/webrtc/offer', methods=['POST', 'OPTIONS'])
def api_webrtc_offer():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    sid = (data.get("session_id") or "").strip()
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    wn = wallet.lower()
    if not _webrtc_sig_allow(wn):
        return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
    active_compute_id = _active_webrtc_compute_id(wn, data.get("compute_session_id"))
    st, payload = webrtc_service.handle_post_offer(
        sid,
        wn,
        True,
        active_compute_id,
        data,
    )
    return jsonify(payload), st


@app.route('/api/webrtc/status', methods=['GET', 'OPTIONS'])
def api_webrtc_status():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    sid = (request.args.get("session_id") or "").strip()
    wallet = (request.args.get("wallet_address") or request.headers.get("X-Wallet-Address") or "").strip()
    if not sid or not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "session_id and wallet_address required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    wn = wallet.lower()
    active_compute_id = _active_webrtc_compute_id(wn, request.args.get("compute_session_id"))
    st, payload = webrtc_service.handle_get_status(
        sid,
        wn,
        True,
        active_compute_id,
        request.args.get("compute_session_id"),
    )
    return jsonify(payload), st


@app.route('/api/webrtc/ice', methods=['POST', 'OPTIONS'])
def api_webrtc_ice():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    data = request.get_json()
    wallet = ""
    if isinstance(data, dict):
        wallet = (data.get("wallet_address") or "").strip()
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    sid = ""
    if isinstance(data, dict):
        sid = (data.get("session_id") or "").strip()
    if not sid:
        return jsonify({"ok": False, "error": "session_id required"}), 400
    wn = wallet.lower()
    if not _webrtc_sig_allow(wn):
        return jsonify({"ok": False, "error": "Rate limit exceeded"}), 429
    active_compute_id = _active_webrtc_compute_id(wn, data.get("compute_session_id"))
    st, payload = webrtc_service.handle_post_client_ice(
        sid,
        wn,
        True,
        active_compute_id,
        data,
    )
    return jsonify(payload), st


@app.route('/api/webrtc/metrics', methods=['POST', 'OPTIONS'])
def api_webrtc_metrics():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    sid = (data.get("session_id") or "").strip()
    if not wallet or not validate_wallet_address(wallet) or not sid:
        return jsonify({"ok": False, "error": "wallet_address and session_id required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    st, payload = webrtc_service.handle_post_client_metrics(sid, wallet.lower(), True, data)
    return jsonify(payload), st


@app.route('/api/webrtc/close', methods=['POST', 'OPTIONS'])
def api_webrtc_close():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    data = request.get_json() or {}
    wallet = (data.get("wallet_address") or "").strip()
    sid = (data.get("session_id") or "").strip()
    if not wallet or not validate_wallet_address(wallet) or not sid:
        return jsonify({"ok": False, "error": "wallet_address and session_id required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    st, payload = webrtc_service.handle_close(sid, wallet.lower(), True)
    return jsonify(payload), st


@app.route('/api/webrtc/agent/next', methods=['GET', 'OPTIONS'])
def api_webrtc_agent_next():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return '', 503
    key = (request.headers.get("X-AxonOS-WebRTC-Agent-Key") or "").strip()
    scope = _webrtc_agent_scope_from_headers()
    st, payload = webrtc_service.handle_agent_next(key, scope)
    if st == 204:
        return '', 204
    return jsonify(payload), st


@app.route('/api/webrtc/agent/row', methods=['GET', 'OPTIONS'])
def api_webrtc_agent_row():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False}), 503
    key = (request.headers.get("X-AxonOS-WebRTC-Agent-Key") or "").strip()
    scope = _webrtc_agent_scope_from_headers()
    sid = (request.args.get("session_id") or "").strip()
    st, payload = webrtc_service.handle_agent_row(key, scope, sid)
    return jsonify(payload), st


@app.route('/api/webrtc/agent/answer', methods=['POST', 'OPTIONS'])
def api_webrtc_agent_answer():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False, "error": "WebRTC module unavailable"}), 503
    key = (request.headers.get("X-AxonOS-WebRTC-Agent-Key") or "").strip()
    scope = _webrtc_agent_scope_from_headers()
    data = request.get_json() or {}
    st, payload = webrtc_service.handle_agent_answer(key, scope, data)
    return jsonify(payload), st


@app.route('/api/webrtc/agent/fail', methods=['POST', 'OPTIONS'])
def api_webrtc_agent_fail():
    if request.method == 'OPTIONS':
        return '', 200
    if webrtc_service is None:
        return jsonify({"ok": False}), 503
    key = (request.headers.get("X-AxonOS-WebRTC-Agent-Key") or "").strip()
    scope = _webrtc_agent_scope_from_headers()
    data = request.get_json() or {}
    st, payload = webrtc_service.handle_agent_fail(key, scope, data)
    return jsonify(payload), st


@app.route('/api/webrtc/agent/refresh', methods=['POST'])
def api_webrtc_agent_refresh():
    """Rotate one still-valid scoped bearer on the internal listener only."""
    if not _session_mgr_available or refresh_webrtc_agent_capability is None:
        return jsonify({"ok": False, "error": "Session service unavailable"}), 503
    refreshed = refresh_webrtc_agent_capability(
        request.headers.get("X-AXGT-Session-ID"),
        request.headers.get("X-Wallet-Address") or "",
        request.headers.get("X-AXGT-WebRTC-Token") or "",
    )
    if not refreshed:
        return jsonify({"ok": False, "error": "Forbidden"}), 403
    response = jsonify({"ok": True, **refreshed})
    response.headers["Cache-Control"] = "no-store"
    return response, 200


@app.route('/api/public/files-config', methods=['GET'])
def api_public_files_config():
    """Optional direct file plane base (bulk transfers to clu1's public IP,
    bypassing the OKE proxy chain). Empty base = frontend stays same-origin."""
    return jsonify({
        "files_base": (os.getenv('AXGT_FILES_PUBLIC_BASE') or '').strip().rstrip('/'),
    }), 200


@app.route('/api/files/<route_suffix>', methods=['GET', 'POST', 'PUT', 'OPTIONS'])
def api_files(route_suffix):
    """Streaming proxy for browser <-> desktop file transfer (see file_transfer.py)."""
    if request.method == 'OPTIONS':
        return '', 200
    if _file_transfer is None or not _file_transfer.files_enabled():
        return jsonify({"ok": False, "error": "File transfer unavailable"}), 503
    route = _file_transfer.ROUTES.get(route_suffix)
    if not route or route[0] != request.method:
        return jsonify({"ok": False, "error": "Unknown file route"}), 404
    wallet = (
        request.args.get('wallet')
        or request.args.get('wallet_address')
        or request.headers.get('X-Wallet-Address')
        or ''
    ).strip()
    if not wallet or not validate_wallet_address(wallet):
        return jsonify({"ok": False, "error": "Valid wallet_address required"}), 400
    auth_err = _require_auth_token(wallet)
    if auth_err:
        return auth_err
    wallet_norm = wallet.lower()
    status = get_wallet_access_status(wallet_norm, consume_usage=False)
    if not status.get("verified"):
        return jsonify({"ok": False, "error": status.get("reason") or "Access denied"}), 403

    files_session_id = _optional_session_id(
        request.args.get('session_id') or request.headers.get('X-AXGT-Session-ID')
    )
    target, err = _file_transfer.resolve_target_for_wallet(
        wallet_norm, session_id=files_session_id
    )
    if err:
        return jsonify({"ok": False, "error": err}), 409

    agent_path = _file_transfer.build_agent_url(
        route_suffix, request.query_string.decode('utf-8', 'replace')
    )
    content_length = request.content_length or 0
    body_read = request.stream.read if request.method == 'PUT' else None
    try:
        status_code, resp_headers, body_iter = _file_transfer.proxy_to_agent(
            target,
            request.method,
            agent_path,
            request.headers,
            content_length=content_length,
            body_read=body_read,
            connection_class=_files_connection_class,
        )
    except Exception as exc:
        logger.warning("files proxy failed for %s: %s", mask_wallet_address(wallet_norm), exc)
        return jsonify({"ok": False, "error": "Desktop file agent unreachable"}), 502
    return Response(
        stream_with_context(body_iter),
        status=status_code,
        headers=dict(resp_headers),
        direct_passthrough=True,
    )


@app.route('/')
def index():
    """Serve the main noVNC HTML page."""
    return send_from_directory(str(NOVNC_WEB_DIR), 'vnc.html')

@app.route('/<path:path>')
def serve_static(path):
    """Serve static files from noVNC directory."""
    return send_from_directory(str(NOVNC_WEB_DIR), path)


def _extract_wallet_and_token_from_environ(environ):
    query = environ.get('QUERY_STRING', '')
    qs = parse_qs(query)
    wallet = (qs.get('wallet') or [None])[0] if qs else None
    token = (qs.get('auth_token') or [None])[0] if qs else None
    if wallet:
        wallet = wallet.strip()
    if token:
        token = token.strip()
    return wallet, token


def _extract_auth_cookie_from_environ(environ) -> str | None:
    """Best-effort parse auth token from Cookie header for WebSocket upgrades."""
    cookie_header = environ.get("HTTP_COOKIE") or ""
    if not cookie_header:
        return None
    cookie_name = (os.getenv("AXGT_AUTH_COOKIE_NAME", "axgt_auth_token") or "").strip()
    if not cookie_name:
        cookie_name = "axgt_auth_token"
    # Minimal cookie parser: "a=b; c=d" → tokens
    parts = [p.strip() for p in cookie_header.split(";") if p.strip()]
    for p in parts:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        if k.strip() == cookie_name:
            val = v.strip()
            return val or None
    return None


def _terminal_context_from_environ(environ):
    """Consume a terminal ticket from an exact same-origin WS request."""
    if _terminal_gateway is None:
        raise RuntimeError("Web terminal unavailable")
    origin = _terminal_gateway.exact_request_origin(
        environ.get("HTTP_ORIGIN"),
        environ.get("HTTP_HOST"),
        environ.get("HTTP_X_FORWARDED_PROTO"),
        environ.get("wsgi.url_scheme"),
        _terminal_gateway.configured_public_origin(),
    )
    if not origin:
        raise _terminal_gateway.TerminalGatewayError(
            "Exact same-origin WebSocket required", 403, "invalid_origin"
        )
    query = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
    # In particular, reject auth_token/wallet query parameters.  The one-use
    # ticket is the only browser credential accepted by this WebSocket route.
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


def _handle_terminal_proxy(environ, start_response):
    """Authenticate /api/terminal/ws and bridge framed WS traffic to its PTY agent."""
    ws = environ.get("wsgi.websocket")
    if not ws:
        start_response('400 Bad Request', [('Content-Type', 'text/plain')])
        return [b'WebSocket expected']

    try:
        context = _terminal_context_from_environ(environ)
    except Exception as exc:
        reason = (
            exc.message
            if _terminal_gateway is not None
            and isinstance(exc, _terminal_gateway.TerminalGatewayError)
            else "Web terminal unavailable"
        )
        try:
            ws.close(code=1008, reason=reason[:120])
        except Exception:
            pass
        return []

    backend = None
    try:
        import gevent
        from gevent import socket as gevent_socket
        from gevent.event import Event
        from gevent.lock import Semaphore

        timeout = _terminal_gateway.connect_timeout_seconds()
        backend = _terminal_gateway.connect_terminal_agent(
            context,
            gevent_socket.create_connection,
            sleep=gevent.sleep,
        )
        backend.settimeout(timeout)
        backend.sendall(_terminal_gateway.agent_handshake_payload(context))
        response_line = _terminal_recv_line(
            backend, _terminal_gateway.MAX_HANDSHAKE_LINE
        )
        _terminal_gateway.validate_agent_handshake_response(response_line)
        backend.settimeout(None)
    except Exception as exc:
        logger.warning(
            "Terminal agent connection failed for session %s: %s",
            context.session_id,
            exc,
        )
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass
        try:
            error_frame = _terminal_gateway.encode_frame(
                "E", b'{"error":"Terminal agent unavailable"}'
            )
            ws.send(error_frame)
            ws.close(code=1011, reason="Terminal agent unavailable")
        except Exception:
            pass
        return []

    stopped = Event()
    upstream_lock = Semaphore(1)
    browser_lock = Semaphore(1)
    upstream_timeout = _terminal_gateway.connect_timeout_seconds()

    def stop_transport():
        if stopped.is_set():
            return
        stopped.set()
        try:
            backend.shutdown(2)
        except Exception:
            pass
        try:
            backend.close()
        except Exception:
            pass

    def send_browser(frame: bytes):
        with browser_lock:
            ws.send(frame)

    def send_upstream(frame: bytes):
        with upstream_lock:
            with gevent.Timeout(
                upstream_timeout, OSError("Terminal agent write timed out")
            ):
                backend.sendall(frame)

    def client_to_agent():
        try:
            while not stopped.is_set():
                message = ws.receive()
                if message is None:
                    break
                frame = _terminal_gateway.validate_client_frame(message)
                send_upstream(frame)
                if frame[:1] == b"C":
                    break
        except _terminal_gateway.TerminalGatewayError as exc:
            try:
                send_browser(
                    _terminal_gateway.encode_frame(
                        "E", json.dumps({"error": exc.message}).encode("utf-8")
                    )
                )
            except Exception:
                pass
        except Exception:
            pass
        finally:
            stop_transport()

    def agent_to_client():
        buffer = bytearray()
        try:
            while not stopped.is_set():
                chunk = backend.recv(64 * 1024)
                if not chunk:
                    break
                buffer.extend(chunk)
                for frame in _terminal_gateway.extract_agent_frames(buffer):
                    send_browser(frame)
                    if frame[:1] in (b"X", b"E"):
                        return
        except Exception:
            pass
        finally:
            stop_transport()
            try:
                with browser_lock:
                    ws.close()
            except Exception:
                pass

    def authorization_monitor():
        revalidate_every = _terminal_gateway.revalidate_interval_seconds()
        presence_every = _terminal_gateway.presence_interval_seconds()
        next_presence = time.monotonic() + presence_every
        while not stopped.wait(timeout=revalidate_every):
            if not _terminal_gateway.terminal_context_is_authorized(context):
                try:
                    send_browser(
                        _terminal_gateway.encode_frame(
                            "E",
                            b'{"error":"Terminal authorization expired"}',
                        )
                    )
                except Exception:
                    pass
                stop_transport()
                try:
                    with browser_lock:
                        ws.close(code=1008, reason="Terminal authorization expired")
                except Exception:
                    pass
                return
            if time.monotonic() >= next_presence:
                try:
                    send_upstream(_terminal_gateway.encode_frame("P"))
                except Exception:
                    stop_transport()
                    return
                next_presence = time.monotonic() + presence_every

    logger.info(
        "Terminal WebSocket started for %s session %s",
        mask_wallet_address(context.wallet_address),
        context.session_id,
    )
    workers = [
        gevent.spawn(client_to_agent),
        gevent.spawn(agent_to_client),
        gevent.spawn(authorization_monitor),
    ]
    gevent.joinall(workers)
    stop_transport()
    return []


def _handle_websockify_proxy(environ, start_response):
    """Handle /websockify WebSocket: validate wallet+token, proxy to websockify_gate on 6080."""
    ws = environ.get('wsgi.websocket')
    if not ws:
        start_response('400 Bad Request', [('Content-Type', 'text/plain')])
        return [b'WebSocket expected']

    wallet, auth_token = _extract_wallet_and_token_from_environ(environ)
    if not auth_token:
        # Prefer HttpOnly cookie when present (default production mode).
        auth_token = _extract_auth_cookie_from_environ(environ)
    if not wallet or not validate_wallet_address(wallet):
        try:
            ws.close(code=403, reason='Invalid or missing wallet')
        except Exception:
            pass
        return []

    wallet_norm = wallet.strip().lower()
    if not auth_token or not _is_gate_auth_token_valid(auth_token, wallet_norm):
        try:
            ws.close(code=403, reason='Invalid or expired auth token')
        except Exception:
            pass
        return []

    status = get_wallet_access_status(wallet_norm, consume_usage=False)
    if not status.get('verified'):
        try:
            ws.close(code=403, reason=status.get('reason') or 'Access denied')
        except Exception:
            pass
        return []

    if _session_mgr_available and not is_session_owner(wallet_norm):
        try:
            ws.close(code=403, reason='Session not owned by this wallet')
        except Exception:
            pass
        return []

    websockify_port = int(os.getenv('WEBSOCKIFY_PORT', '6080'))
    backend_url = f'ws://127.0.0.1:{websockify_port}/websockify?wallet={wallet_norm}'

    try:
        import gevent
        from websocket import create_connection
        # Loopback is a transport boundary, not wallet ownership proof. The
        # noVNC listener revalidates the same wallet-bound bearer even when a
        # local ingress or this authenticated proxy opens the connection.
        backend = create_connection(
            backend_url, header={"X-AXGT-Auth-Token": auth_token}
        )
    except Exception as e:
        logger.error("WebSocket proxy backend connect failed: %s", e, exc_info=True)
        try:
            ws.close(code=503, reason='Backend unavailable')
        except Exception:
            pass
        return []

    def client_to_backend():
        try:
            while True:
                msg = ws.receive()
                if msg is None:
                    break
                if isinstance(msg, bytes):
                    backend.send(msg, opcode=2)
                else:
                    backend.send(msg, opcode=1)
        except Exception:
            pass
        try:
            backend.close()
        except Exception:
            pass

    def backend_to_client():
        try:
            while True:
                msg = backend.recv()
                if msg is None:
                    break
                ws.send(msg)
        except Exception:
            pass
        try:
            ws.close()
        except Exception:
            pass

    logger.info("WebSocket proxy started: %s", mask_wallet_address(wallet))
    gevent.spawn(client_to_backend)
    gevent.spawn(backend_to_client).get()
    return []


_HTTP_HEADER_DEADLINE_SECONDS = 10.0
_X_CAPI_REQUEST_DEADLINE_SECONDS = 2.0
_X_CAPI_BOUNDED_POST_PATHS = frozenset(
    ("/api/x-attribution/consent", "/api/x-attribution/bind")
) | handoff_http.POST_PATHS


def _deadline_websocket_handler(base_handler, gevent_module):
    """Build the public gevent handler with absolute slow-client deadlines.

    gevent's WSGI input limits line size but does not impose an absolute read
    deadline. A client that trickles a request can otherwise retain a greenlet
    indefinitely. Timer callbacks close only that client socket; WebSocket and
    other long-lived responses are untouched after their headers are parsed.
    """

    class DeadlineWebSocketHandler(base_handler):
        def _handle_client_error(self, error):
            # gevent's default parser hook logs the exception's formatted raw
            # request line before a path/environ exists. Never pass that text
            # to logging, even for an unrecognized or deeply encoded target.
            self._parser_rejected = True
            self.log_error("Invalid HTTP request (%s; request details redacted)",
                           type(error).__name__)
            reply = handoff_http.failure(handoff_http.protocol.HandoffError("INVALID_REQUEST"))
            wire = ("HTTP/1.1 400 Bad Request\r\n" +
                    "".join(name + ": " + value + "\r\n" for name, value in reply.headers.items()) +
                    "Content-Length: " + str(len(reply.body)) + "\r\nConnection: close\r\n\r\n").encode("ascii")
            return "400", wire + reply.body

        def handle_one_request(self):
            result = super().handle_one_request()
            # gevent rejects an oversized line before read_request and before
            # its client-error hook. Preserve its transport status while adding
            # the same privacy protection, independently of path recognition.
            if isinstance(result, tuple) and result[0] == "414":
                self._parser_rejected = True
                reply = handoff_http.request_line_too_long()
                wire = ("HTTP/1.1 414 Request-URI Too Long\r\n" +
                        "".join(name + ": " + value + "\r\n" for name, value in reply.headers.items()) +
                        "Content-Length: " + str(len(reply.body)) + "\r\nConnection: close\r\n\r\n").encode("ascii")
                return "414", wire + reply.body
            return result

        def format_request(self):
            # Also sanitize the actual access-log sink. Rejection classification
            # alone cannot protect parser failures or future unrelated routes.
            original = getattr(self, "requestline", "")
            candidates = original.split()
            if getattr(self, "_parser_rejected", False):
                safe = "HTTP parser rejected request (details redacted)"
            elif any(handoff_http.is_handoff_target(target) for target in candidates):
                safe = "handoff request (target redacted)"
            else:
                safe = handoff_http.privacy_safe_http_log(redact_terminal_websocket_query(original))
            self.requestline = safe
            try:
                return super().format_request()
            finally:
                self.requestline = original

        def get_environ(self):
            environ = super().get_environ()
            # gevent decodes self.path into PATH_INFO without preserving the
            # raw target. Preserve it before Flask can accept an encoded alias.
            environ["axonos.raw_request_target"] = self.path
            return environ

        def _abort_slow_request(self):
            self.close_connection = True
            connection = getattr(self, "socket", None)
            if connection is None:
                return
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except (AttributeError, OSError):
                pass
            try:
                connection.close()
            except (AttributeError, OSError):
                pass

        @staticmethod
        def _cancel_deadline(deadline):
            try:
                deadline.kill(block=False)
            except (AttributeError, TypeError):
                pass

        def read_requestline(self):
            self._parser_rejected = False
            deadline = gevent_module.spawn_later(
                _HTTP_HEADER_DEADLINE_SECONDS, self._abort_slow_request
            )
            try:
                return super().read_requestline()
            finally:
                self._cancel_deadline(deadline)

        def read_request(self, raw_requestline):
            deadline = gevent_module.spawn_later(
                _HTTP_HEADER_DEADLINE_SECONDS, self._abort_slow_request
            )
            try:
                return super().read_request(raw_requestline)
            finally:
                self._cancel_deadline(deadline)

        def handle_one_response(self):
            environ = getattr(self, "environ", {}) or {}
            bounded = (
                str(environ.get("REQUEST_METHOD") or "").upper() == "POST"
                and str(environ.get("PATH_INFO") or "")
                in _X_CAPI_BOUNDED_POST_PATHS
            )
            if not bounded:
                return super().handle_one_response()
            deadline = gevent_module.spawn_later(
                _X_CAPI_REQUEST_DEADLINE_SECONDS, self._abort_slow_request
            )
            try:
                return super().handle_one_response()
            finally:
                self._cancel_deadline(deadline)

    DeadlineWebSocketHandler.__name__ = "DeadlineWebSocketHandler"
    return DeadlineWebSocketHandler


def _unsafe_flask_development_fallback_allowed() -> bool:
    """Allow the builtin server only for the loopback agent or explicit dev use."""
    return _env_truthy("GATE_AGENT_ONLY") or _env_truthy(
        "GATE_ALLOW_UNSAFE_FLASK_DEVELOPMENT_SERVER"
    )


def _serve_unsafe_flask_development_fallback(host: str, port: int, reason: str) -> None:
    if not _unsafe_flask_development_fallback_allowed():
        raise RuntimeError(
            "Refusing to start without the gevent/gevent-websocket public server; "
            "the Flask development server lacks /websockify support and the "
            "bounded X attribution request handler"
        )
    if _env_truthy("GATE_AGENT_ONLY"):
        logger.info("Starting internal agent-only Flask server (%s)", reason)
    else:
        logger.warning(
            "UNSAFE DEVELOPMENT MODE: starting Flask's builtin server (%s); "
            "WebSocket and bounded-request protections are unavailable",
            reason,
        )
    app.run(host=host, port=port, debug=False, use_reloader=False)


def _application(environ, start_response):
    """WSGI app: route WebSocket transports, otherwise delegate to Flask."""
    path = (environ.get('PATH_INFO') or '').strip()
    is_ws = (environ.get('HTTP_UPGRADE') or '').lower() == 'websocket'
    # WebSocket routes below bypass Flask and therefore its before_request GPC
    # hook. Preserve parity with ordinary HTTP and Websockify upgrades using
    # the same bounded, preallocated local privacy-fence observer.
    if is_ws and x_capi is not None and gpc_signal_active(environ.get('HTTP_SEC_GPC')):
        context_token = environ.get('HTTP_X_AXONOS_ATTRIBUTION')
        if context_token and len(str(context_token)) <= 2048:
            try:
                x_capi.observe_business_gpc_nonblocking(context_token)
            except Exception:
                pass
    if path == '/api/terminal/ws' and is_ws and environ.get('wsgi.websocket'):
        return _handle_terminal_proxy(environ, start_response)
    if path == '/websockify' and is_ws and environ.get('wsgi.websocket'):
        return _handle_websockify_proxy(environ, start_response)
    return app.wsgi_app(environ, start_response)


def _init_all_tables():
    """Eagerly create all DB tables at startup so the DB is ready before the first request."""
    try:
        from axonos_gate import deposit_ledger as _dl
    except ImportError:
        import deposit_ledger as _dl
    try:
        from axonos_gate import session_manager as _sm
    except ImportError:
        import session_manager as _sm
    try:
        from axonos_gate.webrtc import store as _ws
    except ImportError:
        try:
            from webrtc import store as _ws
        except ImportError:
            _ws = None

    # deposit_ledger tables (axgt_deposits, axgt_ledger, axgt_verified_deposits)
    try:
        conn = _dl._get_connection()
        if conn:
            _dl._ensure_tables(conn)
            conn.commit()
            conn.close()
            logger.info("DB init: deposit_ledger tables ready")
    except Exception as exc:
        logger.warning("DB init: deposit_ledger tables failed: %s", exc)

    # session_manager tables (axgt_sessions)
    try:
        conn = _sm._get_connection()
        if conn:
            _sm._ensure_tables(conn)
            conn.commit()
            conn.close()
            logger.info("DB init: session_manager tables ready")
    except Exception as exc:
        logger.warning("DB init: session_manager tables failed: %s", exc)

    # webrtc signaling table (axgt_webrtc_signaling)
    if _ws:
        try:
            _ws.ensure_table()
            logger.info("DB init: webrtc store table ready")
        except Exception as exc:
            logger.warning("DB init: webrtc store table failed: %s", exc)

    # auth tokens table (handled by _gate_pg_init_once, call it here too)
    _gate_pg_init_once()


def _initialize_listener_tables() -> None:
    """Initialize shared schema once, from the public control listener."""
    # The public listener owns schema initialization. Running the same migration
    # concurrently in the internal agent listener can lock both processes long
    # enough for the supervisor readiness watchdog to restart a healthy cold boot.
    if _env_truthy("GATE_AGENT_ONLY"):
        logger.info("DB init delegated to the public control listener")
    else:
        _init_all_tables()


def main():
    """Run the gate server (HTTP + WebSocket on same port)."""
    host = os.getenv('GATE_HOST', '127.0.0.1')
    port = int(os.getenv('GATE_PORT', '8889'))

    # The HTTP launcher exposes its own fail-closed health endpoint. Direct
    # docker_cli mode has no separate service, so refuse to start the gate over
    # a legacy unlabeled axgt-session-* container that could still hold a GPU
    # while the database allocator believes it is free.
    try:
        from axonos_gate import session_launcher as _session_launcher
    except ImportError:
        import session_launcher as _session_launcher
    launcher_error = _session_launcher.runtime_configuration_error()
    if launcher_error:
        raise RuntimeError(f"Session launcher preflight failed: {launcher_error}")

    logger.info(f"Starting AxonOS AXGT Gate Server on {host}:{port}")
    logger.info(f"AXGT Contract: {(os.getenv('AXGT_CONTRACT_ADDRESS') or '<unset>').strip()}")
    logger.info(f"RPC URL: {(os.getenv('AXGT_RPC_URL') or '<unset>').strip()}")
    _initialize_listener_tables()

    # Start one cleanup thread on the public/control listener only. The
    # internal agent-only process shares the DB but must not duplicate billing.
    import threading
    try:
        from axonos_gate.session_manager import (
            perform_session_cleanup,
            stamp_gate_liveness,
            gate_liveness_interval_seconds,
            prime_gate_liveness,
        )
    except ImportError:
        from session_manager import (
            perform_session_cleanup,
            stamp_gate_liveness,
            gate_liveness_interval_seconds,
            prime_gate_liveness,
        )

    def liveness_loop():
        # Stamp presence BEFORE any cleanup runs. The stale sweep measures
        # heartbeat silence in gate-observed time, so a redeploy gap must be
        # recorded as gate-absent rather than charged to live sessions.
        interval = gate_liveness_interval_seconds()
        # Measure the predecessor's downtime first, while the previous row is
        # still intact: stamping overwrites it.
        try:
            prime_gate_liveness()
        except Exception as e:
            logger.warning("Could not measure prior gate downtime: %s", e)
        logger.info("Started gate liveness loop (every %ss)", interval)
        while True:
            try:
                stamp_gate_liveness()
            except Exception as e:
                logger.warning("Could not stamp gate liveness: %s", e)
            time.sleep(interval)

    def cleanup_loop():
        # Wait on startup
        time.sleep(10)
        logger.info("Started background session cleanup loop")
        while True:
            try:
                perform_session_cleanup()
            except Exception as e:
                logger.error("Error in background session cleanup: %s", e, exc_info=True)
            time.sleep(30)

    if not _env_truthy("GATE_AGENT_ONLY"):
        liveness_thread = threading.Thread(target=liveness_loop, daemon=True)
        liveness_thread.start()
        cleanup_thread = threading.Thread(target=cleanup_loop, daemon=True)
        cleanup_thread.start()


    use_gevent = (os.getenv('GATE_USE_GEVENT', '1').strip().lower() in ('1', 'true', 'yes'))
    if use_gevent:
        try:
            import gevent
            from gevent import pywsgi
            from geventwebsocket.handler import WebSocketHandler
            logger.info("WebSocket /websockify enabled (proxy to websockify_gate on 127.0.0.1)")
            # gevent's default access writer bypasses Python logging filters and
            # includes the raw query string. Disable it; application/security
            # logs remain available without risking click/capability leakage.
            handler_class = _deadline_websocket_handler(WebSocketHandler, gevent)
            server = pywsgi.WSGIServer(
                (host, port), _application, handler_class=handler_class, log=None
            )
            server.serve_forever()
        except ImportError as e:
            _serve_unsafe_flask_development_fallback(
                host, port, f"gevent/gevent-websocket import failed: {type(e).__name__}"
            )
    else:
        _serve_unsafe_flask_development_fallback(
            host, port, "GATE_USE_GEVENT is disabled"
        )


if __name__ == '__main__':
    main()
