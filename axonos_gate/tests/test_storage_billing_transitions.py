"""Exercise real PostgreSQL transactions with synthetic volumes and a fixed clock."""

from concurrent.futures import ThreadPoolExecutor
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2.extensions import make_dsn

from axonos_gate import session_launcher_service as service


WALLET = "0x" + "a" * 40
OTHER = "0x" + "b" * 40
PREFIX = "axgt-user-storage-"
START = 1767225600  # 2026-01-01T00:00:00Z


@unittest.skipUnless(os.getenv("AXONOS_TEST_DB_URL"), "requires disposable PostgreSQL")
class StorageBillingTransitions(unittest.TestCase):
    def setUp(self):
        schema = "storage_policy_" + uuid4().hex
        url = os.environ["AXONOS_TEST_DB_URL"]
        admin = psycopg2.connect(url)
        self.addCleanup(admin.close)
        admin.autocommit = True
        self.cur = admin.cursor()
        self.cur.execute("CREATE SCHEMA " + schema)
        self.addCleanup(self.cur.execute, "DROP SCHEMA " + schema + " CASCADE")
        self.cur.execute("SET search_path TO " + schema)
        self.cur.execute("""
            CREATE TABLE axgt_deposits (
                wallet_address TEXT PRIMARY KEY, remaining_minutes DOUBLE PRECISION,
                consumed_minutes_total DOUBLE PRECISION DEFAULT 0, updated_at DOUBLE PRECISION
            );
            CREATE TABLE axgt_ledger (
                wallet_address TEXT, created_at DOUBLE PRECISION, created_by TEXT,
                event_type TEXT, minutes_delta DOUBLE PRECISION, axgt_delta NUMERIC,
                balance_after_minutes DOUBLE PRECISION, notes TEXT
            )
        """)
        self.cur.executemany(
            "INSERT INTO axgt_deposits(wallet_address, remaining_minutes) VALUES (%s, 1000)",
            [(WALLET,), (OTHER,)],
        )
        env = patch.dict(os.environ, {
            "AXGT_CHALLENGE_DB_URL": make_dsn(url, options="-c search_path=" + schema),
            "AXGT_STORAGE_MAINTENANCE_ENABLED": "false",
            "AXGT_STORAGE_BILLING_FROM": "2026-01-01T00:00:00Z",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        for target, value in [
            ("_volume_created_at_epoch", START - 86400),
            ("_get_volume_size_kb", 20 * 1024**2),  # 1 credit per hour
        ]:
            mock = patch.object(service, target, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def sweep(self, hour, exempt="", listed=True, workers=1):
        os.environ["AXONOS_TEST_CREDIT_WALLETS"] = exempt
        volumes = PREFIX + WALLET + "\n" + PREFIX + OTHER if listed else ""
        with patch.object(service.subprocess, "check_output", return_value=volumes), \
             patch.object(service.time, "time", return_value=START + hour * 3600), \
             patch.object(service, "_prune_volume") as prune, \
             self.assertNoLogs(service.logger, level="WARNING"):
            # Each invocation opens a fresh connection, including repeated sweeps.
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(lambda _: service._run_volume_cleanup(), range(workers)))
            prune.assert_not_called()

    def charges(self, wallet):
        self.cur.execute(
            "SELECT -minutes_delta FROM axgt_ledger WHERE wallet_address = %s ORDER BY created_at",
            (wallet,),
        )
        charges = [row[0] for row in self.cur.fetchall()]
        self.cur.execute(
            "SELECT remaining_minutes, consumed_minutes_total FROM axgt_deposits WHERE wallet_address = %s",
            (wallet,),
        )
        self.assertEqual(self.cur.fetchone(), (1000 - sum(charges), sum(charges)))
        return charges

    def test_add_remove_and_repeat_preserves_other_wallet_and_prior_debits(self):
        self.sweep(1)
        self.sweep(2, WALLET.upper())
        self.sweep(48, WALLET)
        self.sweep(49, workers=3)
        self.assertEqual(self.charges(WALLET), [1])
        self.sweep(49.5, workers=3)
        self.sweep(50, WALLET)
        self.sweep(77)
        self.sweep(78)
        self.assertEqual(self.charges(WALLET), [1, 0.5, 1])
        self.assertEqual(self.charges(OTHER), [1, 1, 46, 1, 0.5, 0.5, 27, 1])

    def test_first_exemption_and_removal_are_saved_even_with_no_visible_volumes(self):
        self.sweep(1, WALLET, listed=False)
        self.sweep(80, listed=False)
        self.sweep(81)
        self.assertEqual(self.charges(WALLET), [1])
        self.assertEqual(self.charges(OTHER), [81])

    def test_legacy_list_removal_and_readdition_after_redeploy(self):
        self.sweep(1)
        os.environ["AXONOS_WHITELISTED_WALLETS"] = " " + WALLET.upper() + " "
        self.sweep(2)
        self.sweep(24)
        os.environ["AXONOS_WHITELISTED_WALLETS"] = ""
        self.sweep(25)
        self.sweep(26)
        os.environ["AXONOS_WHITELISTED_WALLETS"] = WALLET
        self.sweep(27)
        self.assertEqual(self.charges(WALLET), [1, 1])
        self.assertEqual(self.charges(OTHER), [1, 1, 22, 1, 1, 1])

    def test_switching_exemptions_in_one_sweep_preserves_separate_clocks(self):
        self.sweep(1, WALLET)
        self.sweep(25, OTHER)
        self.sweep(26, OTHER)
        self.sweep(50, WALLET)
        self.sweep(51, WALLET)
        self.assertEqual(self.charges(WALLET), [1])
        self.assertEqual(self.charges(OTHER), [1, 1])


if __name__ == "__main__":
    unittest.main()
