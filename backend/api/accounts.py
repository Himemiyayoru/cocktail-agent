"""App accounts. A subscription and the three free Bob chats belong to the person,
not the phone. Deleting an account keeps the free-chat count on the sign-in
identity, so registering again does not refill it.
"""

import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request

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
        "CREATE TABLE IF NOT EXISTS phone_codes (phone TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires_at INTEGER NOT NULL)"
    )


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
    connection.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)", (token_hash, user_id, expires))
    connection.commit()
    return token


def _new_user():
    user_id = secrets.token_hex(16)
    connection = _connect()
    _schema(connection)
    connection.execute("INSERT INTO app_users (user_id, created_at, deleted_at) VALUES (?, ?, NULL)", (user_id, int(time.time())))
    connection.commit()
    return user_id


def _used_for(connection, provider, subject):
    row = connection.execute(
        "SELECT free_chats_used FROM identities WHERE provider = ? AND subject = ?",
        (provider, subject),
    ).fetchone()
    return int(row["free_chats_used"]) if row else 0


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
    connection.execute("UPDATE identities SET free_chats_used = ? WHERE user_id = ?", (used, user_id))
    return used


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


def register_email(email, password):
    email = (email or "").strip().lower()
    if "@" not in email or len(password or "") < 8:
        raise AccountError(400, "Use a valid email and a password of at least 8 characters.")
    connection = _connect()
    _schema(connection)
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


def login_email(email, password):
    email = (email or "").strip().lower()
    connection = _connect()
    _schema(connection)
    row = connection.execute(
        "SELECT user_id, password_hash FROM identities WHERE provider = 'email' AND subject = ?",
        (email,),
    ).fetchone()
    if row is None or not row["password_hash"] or not _check_password(password or "", row["password_hash"]):
        raise AccountError(401, "Email or password is incorrect.")
    user_id = row["user_id"]
    if not user_id:
        user_id = _new_user()
        _attach(connection, "email", email, user_id)
        _sync_usage(connection, user_id)
        connection.commit()
    return _session(user_id), profile(user_id)


def start_phone(phone):
    phone = _normalize_phone(phone)
    if not os.getenv("TWILIO_ACCOUNT_SID") or not os.getenv("TWILIO_AUTH_TOKEN") or not os.getenv("TWILIO_FROM_NUMBER"):
        raise AccountError(503, "Phone sign-in is not configured yet. Use email, Google, or Apple.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    connection = _connect()
    _schema(connection)
    connection.execute(
        "INSERT INTO phone_codes (phone, code_hash, expires_at) VALUES (?, ?, ?) "
        "ON CONFLICT(phone) DO UPDATE SET code_hash = excluded.code_hash, expires_at = excluded.expires_at",
        (phone, hashlib.sha256(code.encode()).hexdigest(), int(time.time()) + 600),
    )
    connection.commit()
    _send_sms(phone, f"Your Bob's Special Blend code is {code}")
    return {"status": "success"}


def verify_phone(phone, code):
    phone = _normalize_phone(phone)
    connection = _connect()
    _schema(connection)
    row = connection.execute("SELECT code_hash, expires_at FROM phone_codes WHERE phone = ?", (phone,)).fetchone()
    digest = hashlib.sha256((code or "").encode()).hexdigest()
    if row is None or int(row["expires_at"]) <= int(time.time()) or not hmac.compare_digest(row["code_hash"], digest):
        raise AccountError(401, "That code is incorrect or expired.")
    connection.execute("DELETE FROM phone_codes WHERE phone = ?", (phone,))
    return _login_provider(connection, "phone", phone)


def login_google(id_token):
    audiences = [item.strip() for item in os.getenv("GOOGLE_OAUTH_CLIENT_IDS", "").split(",") if item.strip()]
    if not audiences:
        raise AccountError(503, "Google sign-in is not configured yet. Use email for now.")
    request = urllib.request.Request("https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(id_token))
    with urllib.request.urlopen(request, timeout=15) as response:
        claims = json.loads(response.read().decode())
    if claims.get("aud") not in audiences or not claims.get("sub"):
        raise AccountError(401, "Google did not accept that sign-in.")
    connection = _connect()
    _schema(connection)
    token, info = _login_provider(connection, "google", claims["sub"])
    email = (claims.get("email") or "").strip().lower()
    if email:
        _attach(connection, "email", email, info["user_id"])
        _sync_usage(connection, info["user_id"])
        connection.commit()
        info = profile(info["user_id"])
    return token, info


def login_apple(identity_token):
    audience = os.getenv("APPLE_SIGNIN_AUDIENCE", "")
    if not audience:
        raise AccountError(503, "Apple sign-in is not configured yet. Use email for now.")
    claims = _apple_claims(identity_token, audience)
    connection = _connect()
    _schema(connection)
    token, info = _login_provider(connection, "apple", claims["sub"])
    email = (claims.get("email") or "").strip().lower()
    if email:
        _attach(connection, "email", email, info["user_id"])
        _sync_usage(connection, info["user_id"])
        connection.commit()
        info = profile(info["user_id"])
    return token, info


def consume_free_chat(user_id):
    connection = _connect()
    _schema(connection)
    used = _sync_usage(connection, user_id)
    if used >= FREE_CHATS:
        connection.commit()
        return False
    connection.execute("UPDATE identities SET free_chats_used = ? WHERE user_id = ?", (used + 1, user_id))
    connection.commit()
    return True


def free_chats_remaining(user_id):
    return profile(user_id)["free_chats_remaining"]


def delete_account(user_id):
    connection = _connect()
    _schema(connection)
    connection.execute("UPDATE app_users SET deleted_at = ? WHERE user_id = ?", (int(time.time()), user_id))
    connection.execute("UPDATE identities SET user_id = NULL WHERE user_id = ?", (user_id,))
    connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    connection.execute("UPDATE subscriptions SET user_id = NULL WHERE user_id = ?", (user_id,))
    connection.commit()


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
    if len(digits) < 8:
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


def _apple_claims(identity_token, audience):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    parts = (identity_token or "").split(".")
    if len(parts) != 3:
        raise AccountError(401, "Apple did not accept that sign-in.")
    header = json.loads(_b64(parts[0]))
    payload = json.loads(_b64(parts[1]))
    if payload.get("aud") != audience or not payload.get("sub") or int(payload.get("exp", 0)) <= int(time.time()):
        raise AccountError(401, "Apple did not accept that sign-in.")
    request = urllib.request.Request("https://appleid.apple.com/auth/keys")
    with urllib.request.urlopen(request, timeout=15) as response:
        keys = json.loads(response.read().decode())["keys"]
    jwk = next((item for item in keys if item.get("kid") == header.get("kid")), None)
    if jwk is None:
        raise AccountError(401, "Apple did not accept that sign-in.")
    x = int.from_bytes(_b64(jwk["x"]), "big")
    y = int.from_bytes(_b64(jwk["y"]), "big")
    public_key = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    signature = _b64(parts[2])
    if len(signature) != 64:
        raise AccountError(401, "Apple did not accept that sign-in.")
    try:
        public_key.verify(
            encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")),
            f"{parts[0]}.{parts[1]}".encode(),
            ec.ECDSA(hashes.SHA256()),
        )
    except InvalidSignature as exc:
        raise AccountError(401, "Apple did not accept that sign-in.") from exc
    return payload


def _b64(data):
    import base64
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
