import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from types import SimpleNamespace

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))
import billing
import store_receipts


class BillingTests(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(prefix="bob-unit-", suffix=".sqlite", delete=False)
        handle.close()
        self.database = handle.name
        env = patch.dict(os.environ, {"BOB_BILLING_DB": self.database, "BILLING_TOKEN_SECRET": "unit-secret",
                                      "BOB_GLOBAL_MONTHLY_USD": "3.00", "RENDER": "false"})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        if billing._connection is not None:
            billing._connection.close()
            billing._connection = None
            billing._connection_path = None
        if os.path.exists(self.database):
            os.remove(self.database)

    def test_published_prices_cannot_record_more_than_the_subscription(self):
        self.assertEqual(billing.token_cost_nano("openai/gpt-oss-20b", 1_000_000, 0, 0), 170_000_000)
        self.assertEqual(billing.token_cost_nano("openai/gpt-oss-20b", 1_000_000, 1_000_000, 0), 90_000_000)
        self.assertEqual(billing.token_cost_nano("openai/gpt-oss-20b", 0, 0, 1_000_000), 360_000_000)
        output_tokens = billing.MONTHLY_BUDGET_NANO // 360
        self.assertLessEqual(billing.token_cost_nano("openai/gpt-oss-20b", 0, 0, output_tokens), billing.MONTHLY_BUDGET_NANO)
        self.assertGreater(billing.token_cost_nano("openai/gpt-oss-20b", 0, 0, output_tokens + 1), billing.MONTHLY_BUDGET_NANO)
        with self.assertRaises(billing.UnknownModelPrice):
            billing.token_cost_nano("unknown-model", 1, 0, 0)

    def test_renewal_retains_monthly_spend_until_both_limits_reset(self):
        first_end = int(time.time()) + 1000
        billing.activate_subscription("account", first_end, transaction_id="first")
        reservation = billing.reserve_ai("account", None, 1_000)
        billing.settle_ai(reservation, 400)
        self.assertEqual(billing.public_allowance("account")["spent_usd"], "0.01")
        billing.activate_subscription("account", first_end + 30 * 24 * 3600, transaction_id="second")
        self.assertEqual(billing.public_allowance("account")["remaining_usd"], "1.99")
        with patch.object(billing, "_month", return_value="2120-01"):
            self.assertEqual(billing.public_allowance("account")["remaining_usd"], "2.00")
        with self.assertRaises(billing.BudgetExceeded):
            billing.reserve_ai("account", None, billing.MONTHLY_BUDGET_NANO + 1)

    def test_subscription_limit_and_concurrent_reservations(self):
        from concurrent.futures import ThreadPoolExecutor
        billing.activate_subscription("account", int(time.time()) + 1000)
        self.assertEqual(billing.MONTHLY_BUDGET_NANO, 2_000_000_000)
        self.assertEqual(billing.MONTHLY_PRICE_USD, "4.99")
        def reserve(_):
            try:
                return billing.reserve_ai("account", None, 1_000_000_000)
            except billing.BudgetExceeded:
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(8)))
        self.assertEqual(sum(bool(result) for result in results), 2)
        with self.assertRaises(billing.BudgetExceeded):
            billing.reserve_ai("account", None, 1)
        self.assertEqual(billing.public_allowance("account")["remaining_usd"], "0.00")

    def test_settlement_stays_in_original_period_after_renewal(self):
        end = int(time.time()) + 1000
        billing.activate_subscription("account", end, transaction_id="a")
        period = billing._period_id("account")
        reservation = billing.reserve_ai("account", None, 100_000_000)
        billing.activate_subscription("account", end + 30 * 86400, transaction_id="b")
        billing.settle_ai(reservation, 20_000_000)
        self.assertEqual(billing.public_allowance("account")["spent_usd"], "0.02")
        # Replaying an old receipt cannot switch the ledger back.
        billing.activate_subscription("account", end, transaction_id="a")
        self.assertEqual(billing._period_id("account"), "paid:b")
        row = billing._connect().execute("SELECT spent_nano FROM usage WHERE period_id = ?", (period,)).fetchone()
        self.assertEqual(row["spent_nano"], 20_000_000)

    def test_render_rejects_missing_or_ephemeral_storage(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {"RENDER": "true", "BOB_BILLING_MOUNT": tempfile.gettempdir()}):
            with patch("billing.os.path.ismount", return_value=False):
                with self.assertRaisesRegex(RuntimeError, "not mounted"):
                    billing._database_path()
            with patch("billing.os.path.ismount", return_value=True):
                self.assertEqual(billing._database_path(), self.database)
            with patch.dict(os.environ, {"BOB_BILLING_DB": "relative.sqlite"}):
                with self.assertRaisesRegex(RuntimeError, "absolute path"):
                    billing._database_path()
            with patch.dict(os.environ, {"BOB_BILLING_MOUNT": self.database + "-mount"}):
                with self.assertRaisesRegex(RuntimeError, "inside"):
                    billing._database_path()

    def test_ledger_and_generated_signing_key_survive_reopening(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {"BILLING_TOKEN_SECRET": ""}):
            token = billing.activate_subscription("persistent-account", int(time.time()) + 1000)
            reservation = billing.reserve_ai("persistent-account", None, 1_000_000_000)
            billing.settle_ai(reservation, 500_000_000)
            billing._connection.close()
            billing._connection = None
            self.assertEqual(billing.authenticate(token), "persistent-account")
            self.assertEqual(billing.public_allowance("persistent-account")["remaining_usd"], "1.50")

    def test_expired_and_tampered_tokens_are_rejected(self):
        import sqlite3
        live = billing.activate_subscription("account", int(time.time()) + 100)
        self.assertEqual(billing.authenticate(live), "account")
        connection = sqlite3.connect(self.database)
        connection.execute("UPDATE subscriptions SET expires_at = ?", (int(time.time()) - 1,))
        connection.commit()
        connection.close()
        self.assertEqual(billing.access_state(live), ("expired", None))
        self.assertIsNone(billing.authenticate(live))
        self.assertIsNone(billing.authenticate(live[:-1] + ("0" if live[-1] != "0" else "1")))

    def test_deleting_an_account_does_not_refill_free_chats(self):
        import accounts
        token, info = accounts.register_email("person@example.com", "password1")
        user_id = accounts.require_user(token)
        self.assertEqual(info["free_chats_remaining"], 3)
        for _ in range(3):
            self.assertTrue(accounts.consume_free_chat(user_id))
        self.assertFalse(accounts.consume_free_chat(user_id))
        accounts.delete_account(user_id)
        _, again = accounts.register_email("person@example.com", "password1")
        self.assertEqual(again["free_chats_remaining"], 0)


class ReceiptTests(unittest.TestCase):
    def test_apple_root_and_store_identity(self):
        import hashlib
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(hashlib.sha256(store_receipts._apple_root_der()).hexdigest(),
                             "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179")
            self.assertFalse(store_receipts.configured("android"))
        with patch.dict(os.environ, {"APPLE_ROOT_CA_PATH": "path-that-does-not-exist"}):
            with self.assertRaises(store_receipts.BillingNotConfigured):
                store_receipts._apple_root_der()

    def test_apple_transaction_requires_verified_product_and_unexpired_date(self):
        info = SimpleNamespace(bundleId=store_receipts.BUNDLE_ID, productId=store_receipts.PRODUCT_ID,
                               expiresDate=8000000, originalTransactionId="1000001", revocationDate=None,
                               transactionId="123", purchaseDate=1)
        with patch.object(store_receipts, "_verified_transaction", return_value=(info, False)) as decode:
            self.assertEqual(store_receipts.verify_apple("a.b.c", now_ms=1), ("ios:1000001", 8000, "123", 1))
            decode.assert_called_once_with("a.b.c")
            decode.return_value = (info, True)
            self.assertEqual(store_receipts.verify_apple("a.b.c", now_ms=1), ("ios-sandbox:1000001", 8000, "123", 1))
            for key, value in (("bundleId", "other"), ("productId", "other"), ("expiresDate", 1),
                               ("revocationDate", 1), ("originalTransactionId", None), ("isUpgraded", True)):
                original = getattr(info, key, None)
                setattr(info, key, value)
                with self.subTest(key=key), self.assertRaises(store_receipts.InvalidReceipt):
                    store_receipts.verify_apple("a.b.c", now_ms=2)
                setattr(info, key, original)

    def test_apple_transaction_requires_apple_verification(self):
        with patch.object(store_receipts, "_verified_transaction", side_effect=store_receipts.InvalidReceipt()):
            with self.assertRaises(store_receipts.InvalidReceipt):
                store_receipts.verify_apple("a.b.c")
        with self.assertRaises(store_receipts.InvalidReceipt):
            store_receipts.verify_apple("not-a-transaction")

    def test_apple_sdk_when_installed_rejects_untrusted_transactions(self):
        from importlib.util import find_spec
        if find_spec("appstoreserverlibrary") is None:
            self.skipTest("Apple Server Library is not installed on this host")
        self.assertTrue(store_receipts.configured("ios"))
        with self.assertRaises(store_receipts.InvalidReceipt):
            store_receipts.verify_apple("e30.e30.e30")

    def test_play_test_purchase_does_not_issue_a_revenue_subscription(self):
        payload = {
            "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE", "testPurchase": {},
            "lineItems": [{"productId": "bob_monthly", "expiryTime": "2031-05-01T00:00:00Z",
                           "latestSuccessfulOrderId": "GPA.123..5"}],
        }
        account, _, tx, _ = store_receipts.parse_google_subscription(payload, "bob_monthly", 1)
        self.assertEqual(account, "android-sandbox:GPA.123")
        self.assertEqual(tx, "GPA.123..5")

    def test_google_subscription_uses_the_base_order_for_renewals(self):
        expiry = (datetime.now(timezone.utc) + timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        account, expires, tx, _ = store_receipts.parse_google_subscription({
            "subscriptionState": "SUBSCRIPTION_STATE_CANCELED",
            "latestOrderId": "GPA.1234-5678-9012-34567..1",
            "lineItems": [{"productId": "bob_monthly", "expiryTime": expiry}],
        }, "bob_monthly", int(time.time() * 1000))
        self.assertEqual(account, "android:GPA.1234-5678-9012-34567")
        self.assertGreater(expires, int(time.time()))
        self.assertIsNone(tx)
        with self.assertRaises(store_receipts.InvalidReceipt):
            store_receipts.parse_google_subscription({
                "subscriptionState": "SUBSCRIPTION_STATE_ON_HOLD",
                "latestOrderId": "GPA.1",
                "lineItems": [{"productId": "bob_monthly", "expiryTime": expiry}],
            }, "bob_monthly", int(time.time() * 1000))


if __name__ == "__main__":
    unittest.main()
