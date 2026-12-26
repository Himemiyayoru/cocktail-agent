"""Production-entrypoint and cost guards. No live store, speech, or model calls."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from api import accounts, billing


class DeploymentTests(unittest.TestCase):
    def test_render_entrypoint_without_api_directory_on_sys_path(self):
        # The old tests add backend/api itself to sys.path, masking broken imports.
        with tempfile.TemporaryDirectory() as root:
            env = {
                **os.environ, "PYTHONPATH": "", "PYTHON_DOTENV_DISABLED": "1", "RENDER": "false",
                "BOB_BILLING_DB": os.path.join(root, "temp.sqlite"),
                "GROQ_API_KEY": "", "OPENAI_API_KEY": "",
            }
            check = subprocess.run(
                [sys.executable, "-B", "-c", (
                    "from uvicorn.importer import import_from_string;"
                    "from fastapi.testclient import TestClient;"
                    "app = import_from_string('api.main:app');"
                    "client = TestClient(app);"
                    "assert client.get('/health').json()['billing_storage'] == 'ready';"
                    "assert client.get('/privacy').status_code == 200;"
                    "assert client.get('/terms').status_code == 200;"
                    "assert client.get('/api/v2/auth/providers').json()['email']"
                )],
                cwd=BACKEND, env=env, capture_output=True, text=True, timeout=35,
            )
            self.assertEqual(check.returncode, 0, check.stderr)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "ledger.sqlite")
        env = patch.dict(os.environ, {
            "BOB_BILLING_DB": self.path, "RENDER": "false",
            "BOB_GLOBAL_MONTHLY_USD": "3", "GROQ_API_KEY": "", "OPENAI_API_KEY": "",
            "BOB_BUDGET_SCOPE": "all", "BOB_SUBSCRIBER_MONTHLY_USD": "2.00",
            "BOB_ENABLE_CLOUD_TRANSCRIPTION": "0", "BOB_ENABLE_PHONE_AUTH": "0",
            "BILLING_TOKEN_SECRET": "", "GROQ_MODEL": "openai/gpt-oss-20b",
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.close_db)
        with patch("dotenv.load_dotenv"):
            from api import main
        self.main = main
        self.main.IP_RATE_LIMIT.clear()
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.reply = AsyncMock(return_value=NS(
            usage=NS(prompt_tokens=1000, completion_tokens=100),
            choices=[NS(message=NS(content=json.dumps({"bob_comment": "Hello", "recommended_cocktail_name": ""})))],
        ))
        groq = patch.object(main, "groq_client", NS(chat=NS(completions=NS(create=self.reply))))
        groq.start()
        self.addCleanup(groq.stop)

    def close_db(self):
        if billing._connection:
            billing._connection.close()
            billing._connection = None

    def register(self, email="demo@example.com"):
        result = self.client.post("/api/v2/auth/email/register", json={"email": email, "password": "test-password"})
        self.assertEqual(result.status_code, 200, result.text)
        info = result.json()
        return {"Authorization": "Bearer " + info["access_token"]}, info["user_id"]

    def ask(self, headers, **options):
        return self.client.post("/api/v2/chat_with_bob", headers=headers,
                                json={"user_message": "hello", **options})

    def spent(self, month=None):
        row = billing._connect().execute(
            "SELECT spent_nano FROM ai_months WHERE month = ?", (month or billing._month(),)
        ).fetchone()
        return row[0] if row else 0

    def test_refresh_only_accepts_the_same_previously_linked_store_receipt(self):
        first, member = self.register()
        second, _ = self.register("other@example.com")
        payload = {"platform": "ios", "product_id": "bob_monthly", "purchase_token": "receipt"}
        path = "/api/v2/bob/subscription/renew"
        self.assertEqual(self.client.get("/api/v2/account", headers=first).json()["renewable_stores"], [])
        with patch.object(self.main.store_receipts, "verify", return_value=self.main.store_receipts.VerifiedSubscription("ios:123", int(time.time()) + 500)):
            self.assertEqual(self.client.post(path, headers=first, json=payload).status_code, 409)
            billing.activate_subscription("ios:123", int(time.time()) + 200, member)
            with billing._connect() as db:
                db.execute("UPDATE subscriptions SET expires_at=1 WHERE account_id='ios:123'")
            self.assertEqual(self.client.get("/api/v2/account", headers=first).json()["renewable_stores"], ["ios"])
            self.assertEqual(self.client.post(path, headers=second, json=payload).status_code, 409)
            self.assertTrue(self.client.post(path, headers=first, json=payload).json()["subscribed"])
            self.assertEqual(self.client.get("/api/v2/account", headers=first).json()["renewable_stores"], [])
            billing.set_spent_nano("ios:123", 500_000_000)
            self.assertEqual(self.client.post(path, headers=first, json=payload).json()["remaining_usd"], "1.50")

    def test_free_turns_count_only_usable_replies_and_block_fourth(self):
        headers, user_id = self.register()
        self.assertEqual(self.ask({}).status_code, 401)
        self.assertEqual(self.ask(headers, use_inventory=True, inventory=[]).json()["free_chats_remaining"], 3)
        with patch.object(self.main, "groq_client", None):
            self.assertEqual(self.ask(headers).status_code, 503)
        self.assertEqual(self.spent(), 0)
        self.assertEqual(accounts.free_chats_remaining(user_id), 3)
        for left in (2, 1, 0):
            response = self.ask(headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["free_chats_remaining"], left)
            self.assertEqual(response.json()["bob_says"], "Hello")
        self.assertEqual(self.ask(headers).status_code, 402)
        self.assertEqual(self.reply.await_count, 3)
        self.assertEqual(self.spent(), 3 * (170 * 1000 + 360 * 100))

    def test_timeout_refunds_trial_but_holds_provider_reservation(self):
        headers, user_id = self.register()
        self.reply.side_effect = TimeoutError()
        self.assertEqual(self.ask(headers).status_code, 502)
        self.assertGreater(self.spent(), 0)
        self.assertEqual(accounts.free_chats_remaining(user_id), 3)

    def test_invalid_or_exhausted_limit_blocks_provider_and_rolls_back_trial(self):
        headers, user_id = self.register()
        for limit in ("", "-1", "NaN", "0", "0.000000001"):
            with patch.dict(os.environ, {"BOB_GLOBAL_MONTHLY_USD": limit}):
                self.assertEqual(self.ask(headers).status_code, 503)
        self.assertEqual(self.spent(), 0)
        self.assertEqual(accounts.free_chats_remaining(user_id), 3)
        self.reply.assert_not_awaited()

    def test_trial_and_paid_share_one_cap_even_with_concurrent_requests(self):
        headers, user_id = self.register()
        self.assertEqual(self.ask(headers).status_code, 200)
        free_cost = self.spent()
        for i in range(8):
            billing.activate_subscription(f"paid-{i}", int(time.time()) + 3600)

        def ask_with_budget(i):
            try:
                return billing.reserve_ai(f"paid-{i}", None, 1_000_000_000)
            except billing.BudgetExceeded as exc:
                self.assertEqual(str(exc), billing.GLOBAL_CAP_MESSAGE)
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(ask_with_budget, range(8)))
        self.assertEqual(sum(bool(item) for item in results), 2)
        self.assertEqual(self.spent(), 2_000_000_000 + free_cost)
        for i, item in enumerate(results):
            if item is None:
                self.assertEqual(billing.public_allowance(f"paid-{i}")["spent_usd"], "0.00")
        self.close_db()
        self.assertEqual(self.spent(), 2_000_000_000 + free_cost)

    def test_parallel_trial_reservations_cannot_exceed_three(self):
        _, user_id = self.register()

        def take_turn(_):
            try:
                return billing.reserve_ai(None, user_id, 10, accounts.consume_trial_locked)
            except billing.BudgetExceeded:
                return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(take_turn, range(12)))
        self.assertEqual(sum(bool(item) for item in results), 3)
        self.assertEqual(accounts.free_chats_remaining(user_id), 0)
        self.assertEqual(self.spent(), 30)

    def test_trial_only_mode_metering_survives_scope_switches(self):
        headers, user_id = self.register()
        paid, paid_user = self.register("paid@example.com")
        billing.activate_subscription("subscriber", int(time.time()) + 3600, paid_user)
        reservation = billing.reserve_ai(None, user_id, 3_000_000_000, accounts.consume_trial_locked)
        billing.settle_ai(reservation, 3_000_000_000)
        self.assertEqual(self.ask(paid).status_code, 503)
        with patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "trial"}):
            self.assertEqual(self.ask(headers).status_code, 503)
            self.assertEqual(accounts.free_chats_remaining(user_id), 2)
            self.assertTrue(billing.paid_budget_available(1))
            self.assertEqual(self.ask(paid).status_code, 200)
            self.assertGreater(self.spent(), 3_000_000_000)
            trial = billing._connect().execute("SELECT trial_nano FROM ai_months WHERE month = ?",
                                              (billing._month(),)).fetchone()[0]
            self.assertEqual(trial, 3_000_000_000)
        self.assertEqual(self.ask(paid).status_code, 503)
        self.assertEqual(self.reply.await_count, 1)

    def test_environment_overrides_reject_unsafe_limits_and_incomplete_prices(self):
        with patch.dict(os.environ, {"BOB_SUBSCRIBER_MONTHLY_USD": "1.50"}):
            self.assertEqual(billing.subscriber_budget_nano(), 1_500_000_000)
        for invalid in ("0", "2.50", "2.001", "3.01", "", "bad"):
            with patch.dict(os.environ, {"BOB_SUBSCRIBER_MONTHLY_USD": invalid}):
                self.assertFalse(billing.paid_budget_available(1))
        with patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "unknown"}):
            self.assertFalse(billing.paid_budget_available(1))
        with patch.dict(os.environ, {"GROQ_INPUT_NANO_PER_TOKEN": ""}):
            with self.assertRaises(billing.UnknownModelPrice):
                billing.estimate_request_nano("openai/gpt-oss-20b", 100, 512)
        with patch.dict(os.environ, {"GROQ_INPUT_NANO_PER_TOKEN": "75",
                                    "GROQ_CACHED_NANO_PER_TOKEN": "38", "GROQ_OUTPUT_NANO_PER_TOKEN": "300"}):
            self.assertEqual(billing.prices_for("openai/gpt-oss-20b"), (170, 90, 360))

    def test_production_default_scales_per_member_with_separate_exhausted_trial_pool(self):
        for key in ("BOB_SUBSCRIBER_MONTHLY_USD", "BOB_BUDGET_SCOPE", "BOB_GLOBAL_MONTHLY_USD"):
            os.environ.pop(key, None)
        self.assertEqual(billing.budget_scope(), "trial")
        self.assertEqual(billing.global_budget_nano(), 3_000_000_000)
        self.assertEqual(billing.subscriber_budget_nano(), 2_000_000_000)
        _, trial = self.register("trial@example.com")
        credit = billing.reserve_ai(None, trial, 3_000_000_000, accounts.consume_trial_locked)
        billing.settle_ai(credit)
        with self.assertRaises(billing.BudgetExceeded):
            billing.reserve_ai(None, trial, 1, accounts.consume_trial_locked)
        expiry = int(time.time()) + 3600
        for i in range(3):
            _, uid = self.register(f"paid{i}@example.com")
            billing.activate_subscription(f"ios:{i}", expiry, uid)
            billing.settle_ai(billing.reserve_ai(f"ios:{i}", uid, 2_000_000_000))
            self.assertEqual(billing.active_member_budget(), {
                "active_members": i + 1, "limit_nano": (i + 1) * 2_000_000_000,
            })
            with self.assertRaises(billing.BudgetExceeded):
                billing.reserve_ai(f"ios:{i}", uid, 1)
        self.assertEqual(self.spent(), 9_000_000_000)
        self.assertTrue(billing.paid_budget_available(1))

    @patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "trial"})
    @patch.object(billing, "_month", return_value="2026-12")
    def test_store_overlap_does_not_stack_and_renewal_does_not_starve_other_member(self, _month):
        _, first = self.register()
        _, second = self.register("second@example.com")
        end = int(time.time()) + 600
        billing.activate_subscription("ios:1", end, first, transaction_id="order-1")
        billing.activate_subscription("android:1", end, first)
        billing.activate_subscription("ios:2", end + 30 * 86400, second)
        self.assertEqual(billing.active_member_budget()["limit_nano"], 4_000_000_000)
        with ThreadPoolExecutor(max_workers=2) as pool:
            def reserve(store):
                try:
                    return billing.reserve_ai(store, first, 1_500_000_000)
                except billing.BudgetExceeded:
                    return None
            self.assertEqual(sum(bool(x) for x in pool.map(reserve, ("ios:1", "android:1"))), 1)
        self.assertEqual(billing.public_allowance("ios:1")["remaining_usd"], "0.50")
        self.assertEqual(billing.public_allowance("android:1")["remaining_usd"], "0.50")
        with patch.object(billing.time, "time", return_value=end + 1):
            self.assertEqual(billing.active_member_budget()["limit_nano"], 2_000_000_000)
            billing.reserve_ai("ios:2", second, 2_000_000_000)
            billing.activate_subscription("ios:1", end + 30 * 86400, first, transaction_id="order-2")
            self.assertEqual(billing.active_member_budget()["limit_nano"], 4_000_000_000)
            billing.reserve_ai("ios:1", first, 500_000_000)
            with self.assertRaises(billing.BudgetExceeded):
                billing.reserve_ai("ios:1", first, 1)
            with self.assertRaises(billing.BudgetExceeded):
                billing.reserve_ai("ios:2", second, 1)

    @patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "trial"})
    def test_accelerated_sandbox_renewal_never_mints_real_budget(self):
        _, tester = self.register("tester@example.com")
        _, trial = self.register("free@example.com")
        _, paying = self.register("paid@example.com")
        expiry = int(time.time()) + 300
        billing.activate_subscription("ios-sandbox:x", expiry, tester)
        pending = billing.reserve_ai("ios-sandbox:x", tester, 2_000_000_000)
        billing.settle_ai(pending, 1_500_000_000)
        billing.activate_subscription("ios-sandbox:x", expiry + 300, tester)
        billing.activate_subscription("android-sandbox:y", expiry + 600, tester)
        self.assertEqual(billing.active_member_budget()["active_members"], 0)
        billing.reserve_ai("android-sandbox:y", tester, 500_000_000)
        with self.assertRaises(billing.BudgetExceeded):
            billing.reserve_ai("ios-sandbox:x", tester, 1)
        billing.reserve_ai(None, trial, 1_000_000_000, accounts.consume_trial_locked)
        with self.assertRaises(billing.BudgetExceeded):
            billing.reserve_ai(None, trial, 1, accounts.consume_trial_locked)
        billing.activate_subscription("ios:paid", expiry, paying)
        billing.reserve_ai("ios:paid", paying, 2_000_000_000)
        self.assertEqual(billing.active_member_budget()["active_members"], 1)

    @patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "trial"})
    def test_google_grace_defer_and_old_receipt_never_refill_paid_period(self):
        _, uid = self.register()
        android = self.main.store_receipts
        expiry = int(time.time()) + 86400
        def verify(days, success, state="ACTIVE"):
            line = {"productId": "bob_monthly", "expiryTime": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(expiry + days * 86400))}
            if success:
                line["latestSuccessfulOrderId"] = success
            receipt = android.parse_google_subscription({
                "subscriptionState": "SUBSCRIPTION_STATE_" + state,
                "latestOrderId": "GPA.42..99", "lineItems": [line],
            }, "bob_monthly", int(time.time() * 1000))
            billing.activate_subscription(receipt.account_id, receipt.expires_at, uid,
                                          transaction_id=receipt.transaction_id)
        with patch.object(billing, "_month", return_value="2026-12"):
            verify(0, "GPA.42")
            billing.reserve_ai("android:GPA.42", uid, 2_000_000_000)
        with patch.object(billing, "_month", return_value="2027-01"):
            verify(1, "GPA.42..0", "IN_GRACE_PERIOD")
            verify(2, None)
            verify(3, "GPA.42")
            with self.assertRaises(billing.BudgetExceeded):
                billing.reserve_ai("android:GPA.42", uid, 1)
            verify(30, "GPA.42..0")
            billing.reserve_ai("android:GPA.42", uid, 100_000_000)
            verify(30, "GPA.42..0")
            verify(31, "GPA.42")
            self.assertEqual(billing._period_id("android:GPA.42"), "paid:GPA.42..0")
            self.assertEqual(billing.public_allowance("android:GPA.42")["remaining_usd"], "1.90")

    @patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "trial"})
    def test_apple_extension_keeps_debits_after_month_rollover_and_successful_renewal(self):
        headers, uid = self.register()
        module = self.main.store_receipts
        now = int(time.time())
        def submit(days, transaction, purchased):
            info = NS(bundleId=module.BUNDLE_ID, productId=module.PRODUCT_ID,
                      revocationDate=None, originalTransactionId="42", transactionId=transaction,
                      purchaseDate=purchased * 1000, expiresDate=(now + days * 86400) * 1000)
            with patch.object(module, "_verified_transaction", return_value=(info, False)):
                result = self.client.post("/api/v2/bob/subscription", headers=headers, json={
                    "platform": "ios", "product_id": module.PRODUCT_ID, "purchase_token": "a.b.c"})
            self.assertEqual(result.status_code, 200, result.text)
            return result.json()["remaining_usd"]
        with patch.object(billing, "_month", return_value="2026-12"):
            submit(1, "tx1", now - 86400)
            first = billing.reserve_ai("ios:42", uid, 1_700_000_000)
        with patch.object(billing, "_month", return_value="2027-01"):
            self.assertEqual(submit(2, "tx1", now - 86400), "0.30")
            billing.settle_ai(first, 1_500_000_000)
            self.assertEqual(submit(3, "tx1", now - 86400), "0.50")
            billing.reserve_ai("ios:42", uid, 500_000_000)
            self.assertEqual(submit(32, "tx2", now), "1.50")
            self.assertEqual(submit(33, "tx1", now - 86400), "1.50")
            def reserve(_):
                try:
                    return billing.reserve_ai("ios:42", uid, 500_000_000)
                except billing.BudgetExceeded:
                    return None
            with ThreadPoolExecutor(max_workers=8) as pool:
                self.assertEqual(sum(bool(x) for x in pool.map(reserve, range(8))), 3)
            self.assertEqual(self.spent("2026-12"), 1_500_000_000)
            self.assertEqual(self.spent("2027-01"), 2_000_000_000)
            self.assertEqual(billing.public_allowance("ios:42")["remaining_usd"], "0.00")
        with patch.object(billing, "_month", return_value="2027-02"):
            self.assertEqual(billing.public_allowance("ios:42")["remaining_usd"], "0.50")

    @patch.dict(os.environ, {"BOB_BUDGET_SCOPE": "trial"})
    def test_pre_upgrade_ledger_migrates_once_without_restoring_spent_budget(self):
        end = int(time.time()) + 3600
        conn = sqlite3.connect(self.path)
        with conn:
            conn.execute("CREATE TABLE subscriptions(account_id TEXT PRIMARY KEY, expires_at INTEGER, user_id TEXT)")
            conn.execute("INSERT INTO subscriptions VALUES ('ios:42', ?, NULL)", (end,))
            conn.execute("CREATE TABLE usage(account_id TEXT, period_id TEXT, spent_nano INTEGER, PRIMARY KEY(account_id, period_id))")
            conn.execute("INSERT INTO usage VALUES ('ios:42', ?, 1200000000)", (str(end),))
        conn.close()
        billing.activate_subscription("ios:42", end + 600, transaction_id="prior")
        self.assertEqual(billing.public_allowance("ios:42")["remaining_usd"], "0.80")
        self.close_db()
        billing.activate_subscription("ios:42", end + 30 * 86400, transaction_id="next")
        self.assertEqual(billing.public_allowance("ios:42")["remaining_usd"], "0.80")
        with self.assertRaises(billing.BudgetExceeded):
            billing.reserve_ai("ios:42", None, 800_000_001)
        billing.reserve_ai("ios:42", None, 800_000_000)
        self.close_db()
        self.assertEqual(billing.public_allowance("ios:42")["remaining_usd"], "0.00")
        with patch.object(billing, "_month", return_value="2120-01"):
            self.assertEqual(billing.public_allowance("ios:42")["remaining_usd"], "1.20")

    def test_utc_month_rollover_and_idempotent_settlement(self):
        billing.activate_subscription("a", int(time.time()) + 3600)
        with patch.object(billing, "_month", return_value="2026-12"):
            reservation = billing.reserve_ai("a", None, 1000)
        with patch.object(billing, "_month", return_value="2027-01"):
            billing.reserve_ai("a", None, 700)
            billing.settle_ai(reservation, 200)
            billing.settle_ai(reservation, 150)
            self.assertEqual(self.spent("2026-12"), 200)
            self.assertEqual(self.spent("2027-01"), 700)
        self.assertIsNone(billing.usage_nano("openai/gpt-oss-20b", NS(prompt_tokens=100)))

    def test_upgrade_preserves_legacy_subscription_and_spending_then_locks_ownership(self):
        expiry = int(time.time()) + 3600
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE subscriptions(account_id TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)")
            conn.execute("INSERT INTO subscriptions VALUES ('legacy', ?)", (expiry,))
            conn.execute("CREATE TABLE usage(account_id TEXT, period_id TEXT, spent_nano INTEGER, PRIMARY KEY(account_id, period_id))")
            conn.execute("INSERT INTO usage VALUES ('legacy', ?, 10000)", (str(expiry),))
        conn.close()
        self.assertEqual(self.spent(), 10000)
        old = billing.activate_subscription("legacy", expiry)
        legacy_headers = {"Authorization": "Bearer " + old}
        self.assertEqual(self.ask(legacy_headers).status_code, 200)
        headers, owner = self.register()
        other, _ = self.register("other@example.com")
        with patch.object(self.main.store_receipts, "verify", return_value=self.main.store_receipts.VerifiedSubscription("legacy", expiry)):
            receipt = {"platform": "ios", "product_id": "bob_monthly", "purchase_token": "mock"}
            path = "/api/v2/bob/subscription"
            self.assertEqual(self.client.post(path, headers=headers, json=receipt).status_code, 200)
            self.assertEqual(self.client.post(path, headers=other, json=receipt).status_code, 409)
        self.assertEqual(billing.store_account_for_user(owner), "legacy")
        self.assertEqual(self.ask(legacy_headers).status_code, 401)

    def test_cloud_speech_off_by_default_and_only_paid_when_explicitly_enabled(self):
        headers, user_id = self.register()
        transcribe = Mock(return_value=NS(text="Hi"))
        url = "/api/v2/transcribe"
        with patch.object(self.main, "openai_client", NS(audio=NS(transcriptions=NS(create=transcribe)))):
            def call():
                return self.client.post(url, headers=headers, files={"audio_file": ("a.wav", b"test")})

            self.assertEqual(call().status_code, 503)
            with patch.dict(os.environ, {"BOB_ENABLE_CLOUD_TRANSCRIPTION": "1"}), \
                    patch("api.audio_meter.prepare_audio", return_value=(b"test", 2.1)):
                self.assertEqual(call().status_code, 402)
                billing.activate_subscription("voice", int(time.time()) + 3600, user_id)
                with patch.dict(os.environ, {"BOB_GLOBAL_MONTHLY_USD": "0"}):
                    self.assertEqual(call().status_code, 503)
                transcribe.assert_not_called()
                self.assertEqual(call().status_code, 200)
                transcribe.assert_called_once()
                self.assertEqual(self.spent(), 300000)

    def test_checkout_guard_checks_store_config_and_global_budget(self):
        get = lambda: self.client.get("/api/v2/auth/providers").json()
        with patch.object(self.main.store_receipts, "configured", side_effect=lambda platform: platform == "ios", create=True):
            self.assertTrue(get()["ios_purchases"])
            self.assertFalse(get()["android_purchases"])
            self.assertFalse(get()["phone"])
            with patch.dict(os.environ, {"BOB_GLOBAL_MONTHLY_USD": "0"}):
                self.assertFalse(get()["ios_purchases"])
            with patch.object(self.main, "groq_client", None):
                self.assertFalse(get()["ios_purchases"])

    def test_account_erasure_purges_email_password_and_sessions_preserves_trial_history(self):
        headers, user_id = self.register()
        self.ask(headers)
        self.assertEqual(self.client.delete("/api/v2/account", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/v2/account", headers=headers).status_code, 401)
        for table in ("app_users", "sessions", "identities"):
            self.assertEqual(billing._connect().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        _, new_id = self.register("DEMO@EXAMPLE.COM")
        self.assertNotEqual(new_id, user_id)
        self.assertEqual(accounts.free_chats_remaining(new_id), 2)

    def test_phone_codes_are_opt_in_rate_limited_and_single_use(self):
        phone = "+15035550123"
        with self.assertRaises(accounts.AccountError):
            accounts.start_phone(phone)
        with patch.dict(os.environ, {"BOB_ENABLE_PHONE_AUTH": "1", "TWILIO_ACCOUNT_SID": "mock",
                                    "TWILIO_AUTH_TOKEN": "mock", "TWILIO_FROM_NUMBER": "mock"}), \
                patch.object(accounts, "_send_sms") as send:
            accounts.start_phone(phone)
            code = send.call_args.args[1].split()[-1]
            with self.assertRaises(accounts.AccountError):
                accounts.start_phone(phone)
            send.assert_called_once()
            self.assertEqual(accounts.verify_phone(phone, code)[1]["free_chats_remaining"], 3)
            with self.assertRaises(accounts.AccountError):
                accounts.verify_phone(phone, code)
