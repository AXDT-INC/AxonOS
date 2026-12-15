"""Operator wallet membership shared by the gate, launcher and cleanup CLI."""

from functools import lru_cache
import os
import re


@lru_cache(maxsize=4)
def _parse_wallets(raw: str) -> frozenset:
    wallets = (part.strip().lower() for part in raw.split(","))
    return frozenset(wallet for wallet in wallets if re.fullmatch(r"0x[0-9a-f]{40}", wallet))


def configured_wallets(environ=None) -> frozenset:
    """Use the legacy list only when the primary list is empty."""
    env = os.environ if environ is None else environ
    primary = (env.get("AXONOS_TEST_CREDIT_WALLETS") or "").strip()
    return _parse_wallets(primary or env.get("AXONOS_WHITELISTED_WALLETS") or "")


def storage_billing_exempt(wallet: str) -> bool:
    # Turning test grants on or off must never change a home's protection.
    return (wallet or "").strip().lower() in configured_wallets()
