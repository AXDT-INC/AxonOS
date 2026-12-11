"""Wallet-authorized workspace GPU-hour grants, shared by both gate listeners."""

import os
import re
from decimal import Decimal
from uuid import UUID

try:
    from . import deposit_ledger, guest_mode
    from .axgt_verifier import validate_wallet_address
except ImportError:
    import deposit_ledger
    import guest_mode
    from axgt_verifier import validate_wallet_address


def _wallet(value):
    wallet = value.strip().lower() if isinstance(value, str) else ""
    return wallet if validate_wallet_address(wallet) and not guest_mode.is_guest_identity(wallet) else ""


def can_grant(wallet):
    wallet = _wallet(wallet)
    configured = os.getenv("AXONOS_GPU_CREDIT_GRANTERS", "")
    return bool(wallet) and any(wallet == item.strip().lower() for item in configured.split(","))


def submit(data, token, validate_token):
    """The explicit sign-in token must belong to the operator on this request."""
    if not isinstance(data, dict):
        return {"error": "A JSON object is required."}, 400
    operator = _wallet(data.get("wallet_address"))
    if not operator or not token:
        return {"error": "Sign in with your operator wallet."}, 401
    authenticated = validate_token(token, operator)
    if authenticated is None:
        return {"error": "Wallet authentication is temporarily unavailable."}, 503
    if not authenticated:
        return {"error": "Sign in with your operator wallet."}, 401
    if not can_grant(operator):
        return {"error": "This wallet cannot grant GPU hours."}, 403

    recipient = _wallet(data.get("recipient_wallet"))
    if not recipient or recipient == "0x" + "0" * 40:
        return {"error": "Enter a valid recipient wallet."}, 400
    hours = str(data.get("hours", ""))
    if not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", hours) or Decimal(hours) <= 0:
        return {"error": "Enter positive GPU hours with up to two decimal places (maximum 999999999.99)."}, 400
    try:
        request_id = str(UUID(str(data.get("request_id", ""))))
    except ValueError:
        return {"error": "A valid grant request ID is required."}, 400

    minutes = float(Decimal(hours) * 60)
    return deposit_ledger.grant_gpu_minutes(operator, recipient, minutes, request_id)
