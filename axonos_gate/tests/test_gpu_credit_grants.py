"""Grant permission, amount validation and concurrent PostgreSQL replay receipts."""

import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gpu_credit_grants as grants

OPERATOR = "0x" + "ab" * 20
RECIPIENT = "0x" + "cd" * 20
GUEST = "0x6775657374" + "f" * 30


class GrantTests(unittest.TestCase):
    def setUp(self):
        self.data = {"wallet_address": OPERATOR, "recipient_wallet": RECIPIENT,
                     "request_id": str(uuid4()), "hours": "1.25"}
        config = patch.dict(os.environ, {"AXONOS_GPU_CREDIT_GRANTERS": " , " + OPERATOR.upper() + ", " + GUEST,
                                         "AXONOS_WHITELISTED_WALLETS": RECIPIENT})
        config.start()
        self.addCleanup(config.stop)

    def test_only_explicit_wallets_can_grant(self):
        self.assertTrue(grants.can_grant(OPERATOR))
        for wallet in (GUEST, RECIPIENT, None, {}, ""):
            self.assertFalse(grants.can_grant(wallet))
        with patch.dict(os.environ, {"AXONOS_GPU_CREDIT_GRANTERS": ""}):
            self.assertFalse(grants.can_grant(OPERATOR))

    def test_ownership_and_permission_precede_ledger_access(self):
        with patch.object(grants.deposit_ledger, "grant_gpu_minutes") as ledger:
            for wallet, token, valid, expected in [
                (OPERATOR, None, True, 401), (OPERATOR, "unrelated", False, 401),
                (RECIPIENT, "valid", True, 403), (GUEST, "valid", True, 401),
                (OPERATOR, "valid", None, 503),
            ]:
                with self.subTest(wallet=wallet, valid=valid):
                    verify = Mock(return_value=valid)
                    _, status = grants.submit(dict(self.data, wallet_address=wallet), token, verify)
                    self.assertEqual(status, expected)
                    if wallet != GUEST and token:
                        verify.assert_called_once_with(token, wallet)
            ledger.assert_not_called()

    def test_validation_and_conversion(self):
        verify = Mock(return_value=True)
        with patch.object(grants.deposit_ledger, "grant_gpu_minutes", return_value=({}, 200)) as ledger:
            for field, values in {"hours": [0, -1, None, True, "NaN", "1e3", "0.001", [], "Infinity"],
                                  "request_id": [None, "", "abc"],
                                  "recipient_wallet": [None, GUEST, "0x" + "0" * 40, [], "0xabc"]}.items():
                for value in values:
                    with self.subTest(field=field, value=value):
                        self.assertEqual(grants.submit(dict(self.data, **{field: value}), "token", verify)[1], 400)
            ledger.assert_not_called()
            self.assertEqual(grants.submit(self.data, "token", verify)[1], 200)
            ledger.assert_called_once_with(OPERATOR, RECIPIENT, 75.0, self.data["request_id"])

    @unittest.skipUnless(os.getenv("AXONOS_TEST_DB_URL"), "requires a disposable PostgreSQL database")
    def test_concurrent_grant_is_atomic_and_replay_is_bound_to_payload(self):
        import psycopg2
        from psycopg2.extensions import make_dsn
        ledger = grants.deposit_ledger
        schema = "gpu_grant_" + uuid4().hex
        admin = psycopg2.connect(os.environ["AXONOS_TEST_DB_URL"])
        self.addCleanup(admin.close)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute("CREATE SCHEMA " + schema)
            self.addCleanup(lambda: admin.cursor().execute("DROP SCHEMA " + schema + " CASCADE"))
        url = make_dsn(os.environ["AXONOS_TEST_DB_URL"], options="-c search_path=" + schema)
        with patch.dict(os.environ, {"AXGT_CHALLENGE_DB_URL": url}), patch.object(ledger, "_pg_init_done", False):
            self.assertTrue(ledger.credit_wallet_minutes(RECIPIENT, 10)[0])
            def submit(_):
                return grants.submit(self.data, "token", lambda token, wallet: True)
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(submit, range(6)))
            self.assertEqual([status for _, status in results], [200] * 6)
            self.assertEqual(sum(not result["replayed"] for result, _ in results), 1)
            self.assertTrue(all(result["balance_after_minutes"] == 85 for result, _ in results))
            for change in ({"minutes": 76}, {"wallet": OPERATOR}, {"operator": RECIPIENT}):
                args = dict(operator=OPERATOR, wallet=RECIPIENT, minutes=75, request_id=self.data["request_id"])
                self.assertEqual(ledger.grant_gpu_minutes(**{**args, **change})[1], 409)
            self.assertEqual(ledger.get_remaining_minutes(RECIPIENT), 85)
            with admin.cursor() as cur:
                cur.execute("SELECT created_by, wallet_address, minutes_delta FROM " + schema +
                            ".axgt_ledger WHERE event_type = 'gpu_hour_grant'")
                self.assertEqual(cur.fetchall(), [(OPERATOR, RECIPIENT, 75)])


if __name__ == "__main__":
    unittest.main()
