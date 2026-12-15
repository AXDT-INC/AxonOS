#!/usr/bin/env python3
"""
Volume cleanup utility for AxonOS hosts.
Finds users whose credit balance has fallen below the negative debt threshold,
and prunes their persistent Docker storage volumes to reclaim disk space.
"""

import argparse
import math
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from axonos_gate.storage_cleanup import prune_home
from axonos_gate.wallet_policy import storage_billing_exempt

try:
    import psycopg2
except ImportError:
    print("Error: 'psycopg2' package is required to connect to the database.", file=sys.stderr)
    print("Please install it on the host (e.g., pip install psycopg2-binary).", file=sys.stderr)
    sys.exit(1)


def get_debt_limit_exceeded_wallets(db_url: str, min_balance_limit: float):
    try:
        conn = psycopg2.connect(db_url)
        with conn.cursor() as cur:
            # Find wallets whose remaining_minutes has fallen below the debt threshold
            cur.execute(
                """
                SELECT wallet_address, remaining_minutes, updated_at
                FROM axgt_deposits
                WHERE remaining_minutes < %s
                """,
                (min_balance_limit,)
            )
            rows = cur.fetchall()
            # Check the same normalized owner that names the Docker volume.
            return [
                {"wallet": wallet, "remaining": remaining, "updated_at": updated_at}
                for wallet, remaining, updated_at in rows
                if re.fullmatch(r'0x[0-9a-f]{40}', wallet.lower()) and not storage_billing_exempt(wallet)
            ]
    except psycopg2.Error:
        sys.exit("Could not query storage debt. No cleanup performed.")
    finally:
        if 'conn' in locals() and conn:
            conn.close()


def main():
    default_limit = os.getenv("AXGT_PERSISTENT_STORAGE_MIN_BALANCE_LIMIT_MINUTES", "-1440.0")

    parser = argparse.ArgumentParser(description="Prune persistent storage volumes for AxonOS wallets exceeding debt limit.")
    parser.add_argument("--debt-limit", type=float, default=default_limit, help=f"Debt threshold limit in minutes (default: {default_limit})")
    parser.add_argument("--prefix", type=str, default=os.getenv("AXGT_PERSISTENT_STORAGE_VOLUME_PREFIX", "axgt-user-storage-"), help="Docker volume prefix (default: axgt-user-storage-)")
    parser.add_argument("--dry-run", action="store_true", help="Perform a dry run without deleting volumes")

    args = parser.parse_args()
    if not math.isfinite(args.debt_limit) or args.debt_limit >= 0:
        parser.error("The debt threshold must be a finite negative number.")

    db_url = os.getenv("AXGT_CHALLENGE_DB_URL")
    if not db_url:
        print("Error: AXGT_CHALLENGE_DB_URL environment variable is not set.", file=sys.stderr)
        sys.exit(1)
    # A host shell may have just the database URL. It cannot infer which
    # homes are protected from debt, even when the launcher has the list.
    if not any(key in os.environ for key in ("AXONOS_TEST_CREDIT_WALLETS", "AXONOS_WHITELISTED_WALLETS")):
        parser.error("Supply the launcher's wallet list before scanning homes. "
                     "Use an explicit empty AXONOS_TEST_CREDIT_WALLETS if there are no exemptions.")

    print(f"Querying database for wallets with balance below debt limit ({args.debt_limit} minutes)...")

    expired_users = get_debt_limit_exceeded_wallets(db_url, args.debt_limit)
    if not expired_users:
        print("No wallets exceeding debt limit criteria were found.")
        return

    print(f"Found {len(expired_users)} wallets exceeding debt limit. Processing volumes...")
    cleaned = failed = 0
    for user in expired_users:
        wallet = user["wallet"]
        last_active = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(user["updated_at"]))
        print(f"Wallet: {wallet} (Remaining: {user['remaining']:.2f} mins, Last Update: {last_active})")
        conn = None
        try:
            conn = psycopg2.connect(db_url, connect_timeout=5)
            if prune_home(conn, wallet, args.prefix, args.debt_limit, dry_run=args.dry_run):
                cleaned += 1
                action = "Would remove" if args.dry_run else "Removed"
                print(f"{action} {args.prefix}{wallet.lower()} and its ext4 image")
            else:
                print("Skipped ineligible or unregistered home")
        except Exception as exc:
            failed += 1
            print(f"Cleanup failed ({type(exc).__name__}). Inspect the volume and backing image.", file=sys.stderr)
        finally:
            if conn is not None:
                conn.close()
    action = "eligible for removal" if args.dry_run else "removed"
    print(f"Checked {len(expired_users)} wallets, {cleaned} {action}, {failed} failures")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
