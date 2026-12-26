"""App accounts. A subscription and the three free Bob chats belong to the person,
not the phone. Deleting an account keeps the free-chat count on the sign-in
identity, so registering again does not refill it.
"""

import hashlib
import hmac
import os
import re
import secrets
import time
import urllib.parse
import urllib.request

if __package__:
    from . import billing
else:
    import billing

FREE_CHATS = 3
SESSION_SECONDS = 30 * 24 * 3600


class AccountError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _connect():
    return billing._connect()


def _schema(connection):
    connection.execute(
        "CREATE TABLE IF NOT EXISTS app_users (user_id TEXT PRIMARY KEY, created_at INTEGER NOT NULL, deleted_at INTEGER)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS identities ("
        "provider TEXT NOT NULL, subject TEXT NOT NULL, user_id TEXT, "
        "free_chats_used INTEGER NOT NULL DEFAULT 0, password_hash TEXT, "
        "PRIMARY KEY (provider, subject))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at INTEGER NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS phone_codes (phone TEXT PRIMARY KEY, code_hash TEXT NOT NULL, "
        "expires_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS prior_trials (subject_hash TEXT PRIMARY KEY, used INTEGER NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS sms_events (subject_hash TEXT NOT NULL, sent_at INTEGER NOT NULL)"
    )
    if "attempts" not in {row[1] for row in connection.execute("PRAGMA table_info(phone_codes)")}:
        connection.execute("ALTER TABLE phone_codes ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")


def _trial_key(provider, subject):
    return hmac.new(billing._token_secret(), f"trial:{provider}:{subject}".encode(), hashlib.sha256).hexdigest()


def _hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return f"{salt}${digest}"


def _check_password(password, stored):
    salt, digest = stored.split("$", 1)
    check = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()
    return hmac.compare_digest(check, digest)


def _session(user_id):
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    expires = int(time.time()) + SESSION_SECONDS
    connection = _connect()
    _schema(connection)
    connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))
    connection.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)", (token_hash, user_id, expires))
    connection.commit()
    return token


def _new_user():
    user_id = secrets.token_hex(16)
    connection = _connect()
    _schema(connection)
    connection.execute("INSERT INTO app_users (user_id, created_at, deleted_at) VALUES (?, ?, NULL)", (user_id, int(time.time())))
    return user_id


def _used_for(connection, provider, subject):
    row = connection.execute(
        "SELECT free_chats_used FROM identities WHERE provider = ? AND subject = ?",
        (provider, subject),
    ).fetchone()
    prior = connection.execute("SELECT used FROM prior_trials WHERE subject_hash = ?",
                               (_trial_key(provider, subject),)).fetchone()
    return max(int(row["free_chats_used"]) if row else 0, int(prior["used"]) if prior else 0)


def _attach(connection, provider, subject, user_id, password_hash=None):
    used = _used_for(connection, provider, subject)
    connection.execute(
        "INSERT INTO identities (provider, subject, user_id, free_chats_used, password_hash) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(provider, subject) DO UPDATE SET user_id = excluded.user_id, "
        "password_hash = COALESCE(excluded.password_hash, identities.password_hash)",
        (provider, subject, user_id, used, password_hash),
    )
    return used


def _sync_usage(connection, user_id):
    rows = connection.execute("SELECT free_chats_used FROM identities WHERE user_id = ?", (user_id,)).fetchall()
    used = max((int(row["free_chats_used"]) for row in rows), default=0)
    if any(row["free_chats_used"] != used for row in rows):
        connection.execute("UPDATE identities SET free_chats_used = ? WHERE user_id = ?", (used, user_id))
    return used


@billing.serialized
def profile(user_id):
    connection = _connect()
    _schema(connection)
    used = _sync_usage(connection, user_id)
    connection.commit()
    subscribed = billing.store_account_for_user(user_id) is not None
    remaining = 0 if subscribed else max(0, FREE_CHATS - used)
    return {
        "user_id": user_id,
        "subscribed": subscribed,
        "free_chats_remaining": remaining,
        "free_chats_total": FREE_CHATS,
    }


@billing.serialized
def require_user(token):
    token_hash = hashlib.sha256((token or "").encode()).hexdigest()
    connection = _connect()
    _schema(connection)
    row = connection.execute(
        "SELECT user_id, expires_at FROM sessions WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    if row is None or int(row["expires_at"]) <= int(time.time()):
        return None
    user = connection.execute("SELECT deleted_at FROM app_users WHERE user_id = ?", (row["user_id"],)).fetchone()
    if user is None or user["deleted_at"] is not None:
        return None
    return row["user_id"]


@billing.serialized
def register_email(email, password):
    email = (email or "").strip().lower()
    if (len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
            or not 8 <= len(password or "") <= 512):
        raise AccountError(400, "Use a valid email and a password of at least 8 characters.")
    connection = _connect()
    _schema(connection)
    billing._token_secret()
    connection.execute("BEGIN IMMEDIATE")
    existing = connection.execute(
        "SELECT user_id FROM identities WHERE provider = 'email' AND subject = ?",
        (email,),
    ).fetchone()
    if existing and existing["user_id"]:
        raise AccountError(409, "An account with this email already exists. Sign in instead.")
    user_id = _new_user()
    _attach(connection, "email", email, user_id, _hash_password(password))
    _sync_usage(connection, user_id)
    connection.commit()
    return _session(user_id), profile(user_id)


@billing.serialized
def login_email(email, password):
    email = (email or "").strip().lower()
    connection = _connect()
    _schema(connection)
    row = connection.execute(
        "SELECT user_id, password_hash FROM identities WHERE provider = 'email' AND subject = ?",
        (email,),
    ).fetchone()
    if row is None or not row["user_id"] or not row["password_hash"] or not _check_password(password or "", row["password_hash"]):
        raise AccountError(401, "Email or password is incorrect.")
    user_id = row["user_id"]
    return _session(user_id), profile(user_id)


def providers():
    # Never advertise a login button before its native implementation is ready.
    phone = os.getenv("BOB_ENABLE_PHONE_AUTH") == "1" and all(
        os.getenv(name) for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM_NUMBER")
    )
    return {"email": True, "phone": phone, "google": False, "apple": False}


def _phone_enabled():
    if not providers()["phone"]:
        raise AccountError(503, "Phone sign-in is unavailable. Use email instead.")


@billing.serialized
def _reserve_sms(phone, code):
    connection = _connect()
    _schema(connection)
    now = int(time.time())
    key = _trial_key("phone", phone)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM sms_events WHERE sent_at <= ?", (now - 86400,))
        connection.execute("DELETE FROM phone_codes WHERE expires_at <= ?", (now,))
        count, last = connection.execute(
            "SELECT COUNT(*), MAX(sent_at) FROM sms_events WHERE subject_hash = ?", (key,),
        ).fetchone()
        total = connection.execute("SELECT COUNT(*) FROM sms_events").fetchone()[0]
        if count >= 5 or (last and last + 60 > now) or total >= 50:
            raise AccountError(429, "Too many codes requested. Try again later or use email.")
        connection.execute("INSERT INTO sms_events VALUES (?, ?)", (key, now))
        connection.execute(
            "INSERT OR REPLACE INTO phone_codes (phone, code_hash, expires_at, attempts) VALUES (?, ?, ?, 0)",
            (phone, _trial_key("otp", phone + ":" + code), now + 600),
        )


def start_phone(phone):
    _phone_enabled()
    phone = _normalize_phone(phone)
    code = f"{secrets.randbelow(1_000_000):06d}"
    _reserve_sms(phone, code)
    try:
        _send_sms(phone, f"Your Bob's Special Blend code is {code}")
    except OSError:
        raise AccountError(503, "The code could not be sent. Use email instead.") from None
    return {"status": "success"}


@billing.serialized
def verify_phone(phone, code):
    _phone_enabled()
    phone = _normalize_phone(phone)
    connection = _connect()
    _schema(connection)
    digest = _trial_key("otp", phone + ":" + (code or ""))
    connection.execute("BEGIN IMMEDIATE")
    row = connection.execute("SELECT * FROM phone_codes WHERE phone = ?", (phone,)).fetchone()
    if (not row or row["expires_at"] <= int(time.time()) or row["attempts"] >= 5
            or not hmac.compare_digest(row["code_hash"], digest)):
        connection.execute("UPDATE phone_codes SET attempts = attempts + 1 WHERE phone = ?", (phone,))
        connection.commit()
        raise AccountError(401, "That code is incorrect or expired.")
    connection.execute("DELETE FROM phone_codes WHERE phone = ?", (phone,))
    return _login_provider(connection, "phone", phone)


def consume_trial_locked(connection, user_id):
    """Caller holds a BEGIN IMMEDIATE transaction also covering the AI budgets."""
    used = _sync_usage(connection, user_id)
    if used >= FREE_CHATS:
        return False
    result = connection.execute(
        "UPDATE identities SET free_chats_used = ? WHERE user_id = ?", (used + 1, user_id),
    )
    return result.rowcount > 0


@billing.serialized
def consume_free_chat(user_id):
    connection = _connect()
    _schema(connection)
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        return consume_trial_locked(connection, user_id)


def free_chats_remaining(user_id):
    return profile(user_id)["free_chats_remaining"]


@billing.serialized
def delete_account(user_id):
    connection = _connect()
    _schema(connection)
    billing._token_secret()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        identities = connection.execute("SELECT * FROM identities WHERE user_id = ?", (user_id,)).fetchall()
        for row in identities:
            if row["provider"] == "phone":
                connection.execute("DELETE FROM phone_codes WHERE phone = ?", (row["subject"],))
            connection.execute(
                "INSERT INTO prior_trials VALUES (?, ?) ON CONFLICT(subject_hash) "
                "DO UPDATE SET used = MAX(used, excluded.used)",
                (_trial_key(row["provider"], row["subject"]), row["free_chats_used"]),
            )
        connection.execute("DELETE FROM identities WHERE user_id = ?", (user_id,))
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        connection.execute("DELETE FROM app_users WHERE user_id = ?", (user_id,))
        connection.execute("UPDATE ai_pending SET trial_user = NULL WHERE trial_user = ?", (user_id,))
        connection.execute("UPDATE subscriptions SET user_id = NULL WHERE user_id = ?", (user_id,))


def _login_provider(connection, provider, subject):
    row = connection.execute(
        "SELECT user_id FROM identities WHERE provider = ? AND subject = ?",
        (provider, subject),
    ).fetchone()
    if row and row["user_id"]:
        user_id = row["user_id"]
    else:
        user_id = _new_user()
        _attach(connection, provider, subject, user_id)
    _sync_usage(connection, user_id)
    connection.commit()
    return _session(user_id), profile(user_id)


def _normalize_phone(phone):
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if not digits.isascii() or not 8 <= len(digits) <= 15:
        raise AccountError(400, "Enter a phone number with the country code.")
    return "+" + digits


def _send_sms(phone, body):
    sid = os.environ["TWILIO_ACCOUNT_SID"]
    token = os.environ["TWILIO_AUTH_TOKEN"]
    sender = os.environ["TWILIO_FROM_NUMBER"]
    data = urllib.parse.urlencode({"To": phone, "From": sender, "Body": body}).encode()
    request = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
        data=data,
    )
    import base64
    request.add_header("Authorization", "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode())
    urllib.request.urlopen(request, timeout=15).read()
