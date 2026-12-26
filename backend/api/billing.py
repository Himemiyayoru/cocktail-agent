"""Bob subscription ledger.

Reserve before dispatch and reconcile measured usage in integer nano-dollars.
Each active member has a separate allowance. Free and sandbox users share a
UTC calendar-month pool, independent of paying members.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from hashlib import sha256

MONTHLY_PRICE_USD = "4.99"
MONTHLY_BUDGET_NANO = 2_000_000_000  # $2.00 internal cap shared by chat and voice
PRODUCT_ID = "bob_monthly"
PAYWALL_MESSAGE = "Subscribe for $4.99/month to keep talking with Bob and get cocktail recommendations. The library, search, cabinet, and saved versions stay free."
CAP_MESSAGE = "Bob's usage for this subscription period or UTC month is used up. Both limits must have room before chat can resume."
EXPIRED_MESSAGE = "Your Bob subscription has ended. Subscribe again to keep talking to Bob."
GLOBAL_CAP_MESSAGE = "Bob's monthly service limit has been reached. Please try again next month. The recipe library is still available."

# Nano-dollars (1e-9 USD) per token: uncached input, cached input, output.
_KNOWN_PRICES = {
    "openai/gpt-oss-20b": (170, 90, 360),
}

_lock = threading.RLock()
_connection = None
_connection_path = None


class UnknownModelPrice(Exception):
    pass


class BudgetExceeded(Exception):
    pass


class SubscriptionConflict(Exception):
    pass


def serialized(function):
    """Never let another FastAPI thread commit an in-flight SQLite transaction."""
    @wraps(function)
    def locked(*args, **kwargs):
        with _lock:
            try:
                return function(*args, **kwargs)
            except Exception:
                if _connection is not None and _connection.in_transaction:
                    _connection.rollback()
                raise
    return locked


def _dollars_to_nano(value):
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,9})?", value):
        return 0
    dollars, _, cents = value.partition(".")
    return int(dollars) * 1_000_000_000 + int(cents.ljust(9, "0"))


def global_budget_nano():
    """UTC calendar month. Invalid or zero budgets pause the selected scope."""
    return _dollars_to_nano(os.getenv("BOB_GLOBAL_MONTHLY_USD", "3.00").strip())


def subscriber_budget_nano():
    raw = os.getenv("BOB_SUBSCRIBER_MONTHLY_USD")
    if raw is None:
        return MONTHLY_BUDGET_NANO
    amount = _dollars_to_nano(raw.strip())
    if 0 < amount <= MONTHLY_BUDGET_NANO and amount % 10_000_000 == 0:
        return amount
    return 0


def budget_scope():
    return os.getenv("BOB_BUDGET_SCOPE", "trial").strip().lower()


def _month():
    return datetime.fromtimestamp(time.time(), timezone.utc).strftime("%Y-%m")


def _sandbox(account_id):
    return bool(account_id and account_id.startswith(("ios-sandbox:", "android-sandbox:")))


def prices_for(model):
    raw = (
        os.getenv("GROQ_INPUT_NANO_PER_TOKEN"),
        os.getenv("GROQ_CACHED_NANO_PER_TOKEN"),
        os.getenv("GROQ_OUTPUT_NANO_PER_TOKEN"),
    )
    if any(value is not None for value in raw):
        try:
            prices = tuple(int(value) for value in raw)
        except (TypeError, ValueError):
            raise UnknownModelPrice(model) from None
        if not all(0 < price <= 1_000_000_000 for price in prices):
            raise UnknownModelPrice(model)
        floor = _KNOWN_PRICES.get(model, (0, 0, 0))
        return tuple(max(price, minimum) for price, minimum in zip(prices, floor))
    prices = _KNOWN_PRICES.get(model)
    if prices is None:
        raise UnknownModelPrice(model)
    return prices


def token_cost_nano(model, prompt_tokens, cached_tokens, completion_tokens):
    input_price, cached_price, output_price = prices_for(model)
    prompt_tokens = max(0, int(prompt_tokens))
    cached_tokens = min(prompt_tokens, max(0, int(cached_tokens)))
    completion_tokens = max(0, int(completion_tokens))
    uncached = prompt_tokens - cached_tokens
    return uncached * input_price + cached_tokens * cached_price + completion_tokens * output_price


def estimate_request_nano(model, prompt_characters, max_completion_tokens):
    # Reserve a byte-token upper bound, including a generous chat-template allowance.
    uncached, cached, output = prices_for(model)
    return (max(int(prompt_characters), 1) + 4096) * max(uncached, cached) + max(int(max_completion_tokens), 0) * output


def usage_nano(model, usage):
    # Retain the full reservation for incomplete usage, including provider failures.
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    if type(prompt) is not int or type(completion) is not int or prompt <= 0 or completion < 0:
        return None
    details = getattr(usage, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", 0) or 0
    if type(cached) is not int or not 0 <= cached <= prompt:
        return None
    return token_cost_nano(model, prompt, cached, completion)


def _database_path():
    override = os.getenv("BOB_BILLING_DB")
    if os.getenv("RENDER") == "true":
        mount = os.path.realpath(os.getenv("BOB_BILLING_MOUNT", "/var/data"))
        if not override or not os.path.isabs(override):
            raise RuntimeError("BOB_BILLING_DB must be an absolute path on the persistent disk.")
        path = os.path.realpath(override)
        if os.path.commonpath([path, mount]) != mount or path == mount:
            raise RuntimeError("The billing database must be stored inside BOB_BILLING_MOUNT.")
        if not os.path.ismount(mount):
            raise RuntimeError("The billing persistent disk is not mounted.")
    if override:
        return override
    return os.path.join(os.path.dirname(__file__), "..", "data", "bob_billing.sqlite")


def _connect():
    global _connection, _connection_path
    path = os.path.abspath(_database_path())
    if _connection is not None and _connection_path == path:
        return _connection
    if _connection is not None:
        _connection.close()
        _connection = None
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    connection = sqlite3.connect(path, check_same_thread=False, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            _migrate(connection)
    except Exception:
        connection.close()
        raise
    _connection = connection
    _connection_path = path
    return connection


def _migrate(connection):
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("CREATE TABLE IF NOT EXISTS subscriptions (account_id TEXT PRIMARY KEY, expires_at INTEGER NOT NULL, user_id TEXT)")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(subscriptions)")}
    if "user_id" not in columns:
        connection.execute("ALTER TABLE subscriptions ADD COLUMN user_id TEXT")
    if "period_id" not in columns:
        # Old ledger rows used the current expiry second as period_id. Preserve
        # that key (including pending debits) until a distinct payment is proven.
        connection.execute("ALTER TABLE subscriptions ADD COLUMN period_id TEXT")
        connection.execute("ALTER TABLE subscriptions ADD COLUMN paid_tx TEXT")
        connection.execute("ALTER TABLE subscriptions ADD COLUMN purchased_ms INTEGER")
        connection.execute("UPDATE subscriptions SET period_id = CAST(expires_at AS TEXT)")
    connection.execute("CREATE INDEX IF NOT EXISTS subscriptions_member ON subscriptions(user_id, expires_at)")
    connection.execute("CREATE TABLE IF NOT EXISTS usage (account_id TEXT NOT NULL, period_id TEXT NOT NULL, spent_nano INTEGER NOT NULL, PRIMARY KEY (account_id, period_id))")
    connection.execute("CREATE TABLE IF NOT EXISTS secrets (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS ai_months (month TEXT PRIMARY KEY, "
        "spent_nano INTEGER NOT NULL CHECK(spent_nano >= 0), "
        "trial_nano INTEGER NOT NULL DEFAULT 0 CHECK(trial_nano >= 0))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS ai_pending (id TEXT PRIMARY KEY, month TEXT NOT NULL, "
        "reserved INTEGER NOT NULL, account_id TEXT, period_id TEXT, trial_user TEXT)"
    )
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paid_months'"
    ).fetchone():
        connection.execute(
            "CREATE TABLE paid_months (account_id TEXT NOT NULL, month TEXT NOT NULL, "
            "spent_nano INTEGER NOT NULL CHECK(spent_nano >= 0), PRIMARY KEY (account_id, month))"
        )
        # Before this migration, exact per-store charge timestamps did not
        # exist. Charge overlapping legacy usage to this UTC month once. This
        # may understate remaining credit, but never mints a second allowance.
        month = _month()
        start = int(datetime.fromisoformat(month + "-01T00:00:00+00:00").timestamp())
        connection.execute(
            "INSERT INTO paid_months SELECT account_id, ?, SUM(spent_nano) FROM usage "
            "WHERE CAST(period_id AS INTEGER) >= ? AND account_id NOT LIKE 'ios-sandbox:%' "
            "AND account_id NOT LIKE 'android-sandbox:%' GROUP BY account_id", (month, start),
        )
    # The previous ledger only recorded subscription end dates. On first migration
    # conservatively count all renewal periods that may overlap the current month.
    if connection.execute("SELECT 1 FROM ai_months LIMIT 1").fetchone() is None:
        month = _month()
        start = int(datetime.fromisoformat(month + "-01T00:00:00+00:00").timestamp())
        connection.execute(
            "INSERT INTO ai_months(month, spent_nano) SELECT ?, COALESCE(SUM(spent_nano), 0) FROM usage "
            "WHERE CAST(period_id AS INTEGER) >= ?", (month, start),
        )


def _token_secret():
    configured = os.getenv("BILLING_TOKEN_SECRET")
    if configured:
        return configured.encode()
    with _lock:
        connection = _connect()
        row = connection.execute("SELECT value FROM secrets WHERE name = 'token'").fetchone()
        if row:
            return row["value"].encode()
        value = sha256(os.urandom(32)).hexdigest()
        connection.execute("INSERT INTO secrets (name, value) VALUES ('token', ?)", (value,))
        connection.commit()
        return value.encode()


def _sign(payload):
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    signature = hmac.new(_token_secret(), body, hashlib.sha256).hexdigest()
    return body.hex() + "." + signature


def _read_token(token):
    try:
        body_hex, signature = token.split(".", 1)
        body = bytes.fromhex(body_hex)
    except ValueError:
        return None
    expected = hmac.new(_token_secret(), body, hashlib.sha256).hexdigest()
    if not signature.isascii() or not hmac.compare_digest(expected, signature):
        return None
    try:
        payload = json.loads(body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _paid_period(previous, account_id, expires_at, transaction_id, purchased_ms):
    """An entitlement may be extended many times without a new store charge."""
    if _sandbox(account_id):
        return str(expires_at), None, None  # sandbox usage always keys on _month()
    if previous is None:
        initial = "paid:" + transaction_id if transaction_id else str(expires_at)
        return initial, transaction_id, purchased_ms

    carry = (previous["period_id"], previous["paid_tx"], previous["purchased_ms"])
    if not transaction_id or expires_at < previous["expires_at"]:
        return carry
    old_tx = previous["paid_tx"]
    if old_tx == transaction_id:
        return carry
    if not old_tx:
        # The first restore of a legacy receipt identifies its existing usage.
        # Only a signed purchase time after the old end proves a fresh payment.
        if not purchased_ms or purchased_ms < previous["expires_at"] * 1000:
            return previous["period_id"], transaction_id, purchased_ms
    elif account_id.startswith("android:"):
        # The first Play order has no suffix, renewals follow with ..0, ..1,
        # etc. Never let delayed verification/replay move to an older order.
        def order_number(value):
            base, delimiter, suffix = value.partition("..")
            if "android:" + base != account_id or (delimiter and not suffix.isdigit()):
                raise ValueError("unexpected order number")
            return int(suffix) if delimiter else -1
        if order_number(transaction_id) <= order_number(old_tx):
            return carry
    elif previous["purchased_ms"] is not None:
        if not purchased_ms or purchased_ms <= previous["purchased_ms"]:
            return carry
    elif expires_at <= previous["expires_at"]:
        return carry
    return "paid:" + transaction_id, transaction_id, purchased_ms


@serialized
def activate_subscription(account_id, expires_at, user_id=None, *, renewal_only=False,
                          transaction_id=None, purchased_ms=None):
    expires_at = int(expires_at)
    if expires_at <= int(time.time()):
        raise ValueError("subscription is not active")
    connection = _connect()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        if user_id and connection.execute(
            "SELECT 1 FROM app_users WHERE user_id = ? AND deleted_at IS NULL", (user_id,),
        ).fetchone() is None:
            raise ValueError("account is inactive")
        # A background refresh must never attach a new, transferred, or
        # previously unclaimed store receipt. Hold the write lock until commit.
        if renewal_only and (not user_id or connection.execute(
            "SELECT 1 FROM subscriptions WHERE account_id = ? AND user_id = ?", (account_id, user_id),
        ).fetchone() is None):
            raise SubscriptionConflict()
        previous = connection.execute(
            "SELECT * FROM subscriptions WHERE account_id = ?", (account_id,),
        ).fetchone()
        period = _paid_period(previous, account_id, expires_at, transaction_id, purchased_ms)
        result = connection.execute(
            "INSERT INTO subscriptions (account_id, expires_at, user_id, period_id, paid_tx, purchased_ms) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account_id) DO UPDATE SET expires_at = MAX(subscriptions.expires_at, excluded.expires_at), "
            "period_id = excluded.period_id, paid_tx = excluded.paid_tx, purchased_ms = excluded.purchased_ms, "
            "user_id = COALESCE(subscriptions.user_id, excluded.user_id) "
            "WHERE subscriptions.user_id IS NULL OR subscriptions.user_id = excluded.user_id",
            (account_id, expires_at, user_id, *period),
        )
        if result.rowcount != 1:
            raise SubscriptionConflict()
    return _sign({"sub": account_id, "exp": expires_at})


def access_state(token):
    payload = _read_token(token or "")
    if payload is None:
        return "missing", None
    account_id = payload.get("sub")
    exp = payload.get("exp")
    if not isinstance(account_id, str) or not account_id or not isinstance(exp, int):
        return "missing", None
    now = int(time.time())
    if exp <= now:
        return "expired", None
    with _lock:
        connection = _connect()
        row = connection.execute("SELECT expires_at FROM subscriptions WHERE account_id = ? AND user_id IS NULL", (account_id,)).fetchone()
    if row is None or int(row["expires_at"]) <= now:
        return "expired", None
    return "active", account_id


def link_to_user(store_account_id, user_id):
    with _lock:
        connection = _connect()
        with connection:
            result = connection.execute(
                "UPDATE subscriptions SET user_id = ? WHERE account_id = ? AND (user_id IS NULL OR user_id = ?)",
                (user_id, store_account_id, user_id),
            )
            if result.rowcount != 1:
                raise SubscriptionConflict()


@serialized
def renewable_stores(user_id):
    rows = _connect().execute(
        "SELECT account_id FROM subscriptions WHERE user_id = ? AND expires_at <= ?",
        (user_id, int(time.time())),
    )
    stores = {row["account_id"].partition(":")[0].removesuffix("-sandbox") for row in rows}
    return sorted(stores.intersection({"ios", "android"}))


def store_account_for_user(user_id):
    with _lock:
        connection = _connect()
        row = connection.execute(
            "SELECT account_id, expires_at FROM subscriptions WHERE user_id = ? AND expires_at > ? "
            "ORDER BY (account_id LIKE 'ios-sandbox:%' OR account_id LIKE 'android-sandbox:%'), expires_at DESC",
            (user_id, int(time.time())),
        ).fetchone()
    if row is None or int(row["expires_at"]) <= int(time.time()):
        return None
    return row["account_id"]


def authenticate(token):
    state, account_id = access_state(token)
    return account_id if state == "active" else None


def _period_id(account_id):
    connection = _connect()
    row = connection.execute("SELECT expires_at, period_id FROM subscriptions WHERE account_id = ?", (account_id,)).fetchone()
    if row is None or int(row["expires_at"]) <= int(time.time()):
        return None
    return _month() if _sandbox(account_id) else row["period_id"]


def _member_spent(connection, account_id, user_id, now, month):
    """Use the stricter of the active paid-period and UTC-month balances.

    The same store ID retains spending when restored. Multiple stores attached
    to a single member cannot stack their balances. A renewed/expired member
    changes only that member's slice of the aggregate. For TestFlight and test
    purchases, include even expired receipts in this month's sandbox slice.
    """
    sandbox = _sandbox(account_id)
    # Include expired/renewed stores in this month's total, while only active
    # store periods count against the distinct paid-period ceiling. The SQL
    # predicates below are constants, not client-provided strings.
    owner = "s.user_id = ?" if user_id else "s.account_id = ?"
    if sandbox:
        return connection.execute(
            "SELECT COALESCE(SUM(u.spent_nano), 0) FROM subscriptions s "
            "JOIN usage u ON s.account_id = u.account_id AND u.period_id = ? "
            "WHERE (s.account_id LIKE 'ios-sandbox:%' OR s.account_id LIKE 'android-sandbox:%') "
            "AND " + owner, (month, user_id or account_id),
        ).fetchone()[0]
    period_total, month_total = connection.execute(
        "SELECT COALESCE(SUM(CASE WHEN s.expires_at > ? THEN u.spent_nano END), 0), "
        "COALESCE(SUM(m.spent_nano), 0) FROM subscriptions s "
        "LEFT JOIN usage u ON u.account_id = s.account_id AND u.period_id = s.period_id "
        "LEFT JOIN paid_months m ON m.account_id = s.account_id AND m.month = ? "
        "WHERE s.account_id NOT LIKE 'ios-sandbox:%' AND s.account_id NOT LIKE 'android-sandbox:%' "
        "AND " + owner, (now, month, user_id or account_id),
    ).fetchone()
    return max(period_total, month_total)


@serialized
def active_member_budget():
    """Internal aggregate. Exactly one $2 ceiling per distinct active paid member.

    Reservations enforce each summand individually under BEGIN IMMEDIATE. A
    member therefore cannot borrow another's balance or block them by expiring.
    Legacy unclaimed paid receipts each represent one existing subscription.
    """
    connection = _connect()
    now = int(time.time())
    members = connection.execute(
        "SELECT COUNT(DISTINCT COALESCE('user:' || user_id, 'legacy:' || account_id)) "
        "FROM subscriptions WHERE expires_at > ? AND account_id NOT LIKE 'ios-sandbox:%' "
        "AND account_id NOT LIKE 'android-sandbox:%'", (now,),
    ).fetchone()[0]
    return {"active_members": members, "limit_nano": members * subscriber_budget_nano()}


@serialized
def reserve_ai(account_id, user_id, estimate_nano, take_trial=None):
    """Reserve local and shared allowances before contacting any paid provider.

    There is no mutable global "current month" row. Requests settle into their
    original month and subscription period even after a concurrent renewal.
    """
    if type(estimate_nano) is not int or estimate_nano <= 0:
        raise ValueError("estimate must be positive")
    connection = _connect()
    reservation = secrets.token_hex(16)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        month = _month()
        period_id = None
        if account_id is not None:
            row = connection.execute(
                "SELECT expires_at, user_id, period_id FROM subscriptions WHERE account_id = ?", (account_id,),
            ).fetchone()
            now = int(time.time())
            if not row or row["user_id"] != user_id or row["expires_at"] <= now:
                raise BudgetExceeded(EXPIRED_MESSAGE)
            if _member_spent(connection, account_id, user_id, now, month) + estimate_nano > subscriber_budget_nano():
                raise BudgetExceeded(CAP_MESSAGE)
            period_id = month if _sandbox(account_id) else row["period_id"]
            if not _sandbox(account_id):
                connection.execute(
                    "INSERT INTO paid_months (account_id, month, spent_nano) VALUES (?, ?, ?) "
                    "ON CONFLICT(account_id, month) DO UPDATE SET spent_nano = spent_nano + excluded.spent_nano",
                    (account_id, month, estimate_nano),
                )
            connection.execute(
                "INSERT OR IGNORE INTO usage(account_id, period_id, spent_nano) VALUES (?, ?, 0)",
                (account_id, period_id),
            )
            result = connection.execute(
                "UPDATE usage SET spent_nano = spent_nano + ? WHERE account_id = ? AND period_id = ? "
                "AND spent_nano <= ?",
                (estimate_nano, account_id, period_id, subscriber_budget_nano() - estimate_nano),
            )
            if result.rowcount != 1:
                raise BudgetExceeded(CAP_MESSAGE)
        elif not user_id or not take_trial or not take_trial(connection, user_id):
            raise BudgetExceeded(PAYWALL_MESSAGE)

        # Always account for both totals so changing scopes cannot refill a budget.
        scope = budget_scope()
        if scope not in ("all", "trial"):
            raise BudgetExceeded(GLOBAL_CAP_MESSAGE)
        connection.execute("INSERT OR IGNORE INTO ai_months(month, spent_nano) VALUES (?, 0)", (month,))
        trial_amount = estimate_nano if account_id is None or _sandbox(account_id) else 0
        totals = connection.execute("SELECT * FROM ai_months WHERE month = ?", (month,)).fetchone()
        if scope == "all" and totals["spent_nano"] + estimate_nano > global_budget_nano():
            raise BudgetExceeded(GLOBAL_CAP_MESSAGE)
        if scope == "trial" and trial_amount and totals["trial_nano"] + trial_amount > global_budget_nano():
            raise BudgetExceeded(GLOBAL_CAP_MESSAGE)
        connection.execute(
            "UPDATE ai_months SET spent_nano = spent_nano + ?, trial_nano = trial_nano + ? WHERE month = ?",
            (estimate_nano, trial_amount, month),
        )
        connection.execute(
            "INSERT INTO ai_pending (id, month, account_id, period_id, reserved, trial_user) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (reservation, month, account_id, period_id, estimate_nano, None if account_id else user_id),
        )
    return reservation


@serialized
def paid_budget_available(estimate_nano):
    if not 0 < estimate_nano <= subscriber_budget_nano():
        return False
    connection = _connect()
    if budget_scope() == "trial":
        return True
    if budget_scope() != "all":
        return False
    row = connection.execute("SELECT spent_nano FROM ai_months WHERE month = ?", (_month(),)).fetchone()
    return estimate_nano <= global_budget_nano() - (row[0] if row else 0)


@serialized
def settle_ai(reservation, actual_nano=None, *, refund_trial=False):
    """Apply usage at most once. Missing usage keeps the conservative charge.

    A failed reply can restore a free turn without refunding any provider cost.
    Process crashes retain the reservation rather than enabling unmetered retries.
    """
    connection = _connect()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM ai_pending WHERE id = ?", (reservation,)).fetchone()
        if not row:
            return
        if type(actual_nano) is int and actual_nano > 0:
            delta = actual_nano - row["reserved"]
            connection.execute(
                "UPDATE ai_months SET spent_nano = spent_nano + ?, trial_nano = trial_nano + ? WHERE month = ?",
                (delta, delta if row["account_id"] is None or _sandbox(row["account_id"]) else 0, row["month"]),
            )
            if row["account_id"] is not None:
                connection.execute(
                    "UPDATE usage SET spent_nano = spent_nano + ? WHERE account_id = ? AND period_id = ?",
                    (delta, row["account_id"], row["period_id"]),
                )
                if not _sandbox(row["account_id"]):
                    connection.execute(
                        "UPDATE paid_months SET spent_nano = spent_nano + ? WHERE account_id = ? AND month = ?",
                        (delta, row["account_id"], row["month"]),
                    )
        if row["trial_user"] and refund_trial:
            connection.execute(
                "UPDATE identities SET free_chats_used = MAX(free_chats_used - 1, 0) WHERE user_id = ?",
                (row["trial_user"],),
            )
        connection.execute("DELETE FROM ai_pending WHERE id = ?", (reservation,))


def set_spent_nano(account_id, spent_nano):
    with _lock:
        connection = _connect()
        period_id = _period_id(account_id)
        if period_id is None:
            raise ValueError("no active subscription")
        connection.execute(
            "INSERT INTO usage (account_id, period_id, spent_nano) VALUES (?, ?, ?) "
            "ON CONFLICT(account_id, period_id) DO UPDATE SET spent_nano = excluded.spent_nano",
            (account_id, period_id, int(spent_nano)),
        )
        connection.commit()


def _format_usd(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def public_allowance(account_id):
    with _lock:
        connection = _connect()
        period_id = _period_id(account_id)
        spent = 0
        if period_id is not None:
            user_id = connection.execute("SELECT user_id FROM subscriptions WHERE account_id = ?",
                                         (account_id,)).fetchone()[0]
            spent = _member_spent(connection, account_id, user_id, int(time.time()), _month())
    spent_cents = 0 if spent <= 0 else (spent + 9_999_999) // 10_000_000
    limit_cents = subscriber_budget_nano() // 10_000_000
    remaining_cents = max(0, limit_cents - spent_cents)
    return {
        "budget_usd": _format_usd(limit_cents),
        "spent_usd": _format_usd(spent_cents),
        "remaining_usd": _format_usd(remaining_cents),
    }


def check_storage():
    """Verify database access without exposing customer records or signing keys."""
    with _lock:
        connection = _connect()
        connection.execute("SELECT 1").fetchone()
