"""Confirm a store subscription before any model allowance is issued.

Apple transactions are signed by a certificate chain that must end at Apple's
root. Android purchase tokens are checked with the Play Developer API. Neither
path trusts the phone's claim by itself.
"""

import base64
import json
import hashlib
from functools import lru_cache
from pathlib import Path
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

PRODUCT_ID = "bob_monthly"
BUNDLE_ID = os.getenv("APPLE_BUNDLE_ID", "com.bob.specialblend")
PACKAGE_NAME = os.getenv("GOOGLE_PLAY_PACKAGE", "com.bob.specialblend")
ACTIVE_GOOGLE_STATES = {
    "SUBSCRIPTION_STATE_ACTIVE",
    "SUBSCRIPTION_STATE_CANCELED",
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD",
}


class BillingNotConfigured(Exception):
    pass


class InvalidReceipt(Exception):
    pass


class VerifiedSubscription(NamedTuple):
    """Only populated by the store verifier, never by the requesting client."""
    account_id: str
    expires_at: int
    transaction_id: Optional[str] = None
    purchased_ms: Optional[int] = None


def verify(platform, product_id, purchase_token):
    if product_id != PRODUCT_ID or not purchase_token:
        raise InvalidReceipt("unknown subscription")
    if platform == "ios":
        return verify_apple(purchase_token)
    if platform == "android":
        return verify_google(purchase_token)
    raise InvalidReceipt("unknown store")


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# Apple's public G3 root, available at https://www.apple.com/certificateauthority/
# Pin the shipped certificate. An explicit path is an operator-managed trust root.
_G3_FINGERPRINT = "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179"


def _apple_root_der():
    custom = os.getenv("APPLE_ROOT_CA_PATH")
    path = Path(custom) if custom else Path(__file__).with_name("certs") / "AppleRootCA-G3.pem"
    try:
        data = path.read_bytes()
        root = (x509.load_pem_x509_certificate(data) if b"-----BEGIN CERTIFICATE-----" in data
                else x509.load_der_x509_certificate(data))
        data = root.public_bytes(serialization.Encoding.DER)
        if not custom and hashlib.sha256(data).hexdigest() != _G3_FINGERPRINT:
            raise ValueError("Unexpected trust root")
        return data
    except (OSError, ValueError) as exc:
        raise BillingNotConfigured("Apple receipt verification is unavailable.") from exc


@lru_cache(maxsize=2)
def _apple_verifier(sandbox):
    try:
        from appstoreserverlibrary.models.Environment import Environment
        from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier
        environment = Environment.SANDBOX if sandbox else Environment.PRODUCTION
        app_id = int(os.getenv("APPLE_APP_ID", "6829929204"))
        return SignedDataVerifier([_apple_root_der()], True, environment, BUNDLE_ID, app_id)
    except (ImportError, ValueError, TypeError) as exc:
        raise BillingNotConfigured("Apple purchase verification is unavailable.") from exc


def configured(platform):
    """Local preflight only. A store product and valid external agreements are also required."""
    try:
        if platform == "ios":
            _apple_verifier(False)
            return True
        if platform == "android":
            info = _google_account_info()
            key = serialization.load_pem_private_key(info["private_key"].encode(), password=None)
            return isinstance(key, rsa.RSAPrivateKey)
    except (BillingNotConfigured, ValueError, TypeError, OSError, AttributeError):
        pass
    return False


def _verified_transaction(jws):
    verifier = _apple_verifier(False)
    from appstoreserverlibrary.signed_data_verifier import VerificationException, VerificationStatus
    try:
        try:
            return verifier.verify_and_decode_transaction(jws), False
        except VerificationException as exc:
            if exc.status != VerificationStatus.INVALID_ENVIRONMENT:
                raise
            # TestFlight and App Review operate against Apple's sandbox.
            # Both paths require an Apple signature and the correct bundle.
            return _apple_verifier(True).verify_and_decode_transaction(jws), True
    except VerificationException as exc:
        if exc.status == getattr(VerificationStatus, "RETRYABLE_VERIFICATION_FAILURE", None):
            raise BillingNotConfigured("Apple verification is temporarily unavailable. Try restoring later.") from exc
        raise InvalidReceipt("Apple could not verify the subscription.") from exc
    except (TypeError, ValueError, KeyError, AttributeError, IndexError) as exc:
        raise InvalidReceipt("Unreadable Apple transaction.") from exc


def verify_apple(jws, now_ms=None):
    if not isinstance(jws, str) or jws.count(".") != 2:
        raise InvalidReceipt("unreadable Apple transaction")
    info, sandbox = _verified_transaction(jws)
    if info.bundleId != BUNDLE_ID or info.productId != PRODUCT_ID:
        raise InvalidReceipt("Apple transaction is for a different app or product")
    if info.revocationDate is not None or getattr(info, "isUpgraded", False):
        raise InvalidReceipt("Apple transaction is no longer valid")
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    try:
        expires_ms = int(info.expiresDate)
        account = str(info.originalTransactionId or "")
        transaction = str(getattr(info, "transactionId", None) or "").strip()
        purchased_ms = int(getattr(info, "purchaseDate", None) or 0)
    except (ValueError, TypeError, AttributeError) as exc:
        raise InvalidReceipt("Apple subscription details are missing") from exc
    if not account or expires_ms <= now_ms:
        raise InvalidReceipt("Apple subscription is not active")
    prefix = "ios-sandbox" if sandbox else "ios"
    # An extended entitlement alone is not evidence of a second paid period.
    return VerifiedSubscription(f"{prefix}:{account}", expires_ms // 1000,
                                transaction or None, purchased_ms or None)


def parse_google_subscription(payload, product_id, now_ms):
    if payload.get("subscriptionState") not in ACTIVE_GOOGLE_STATES:
        raise InvalidReceipt("Google Play subscription is not active")
    matched = next((item for item in payload.get("lineItems") or [] if item.get("productId") == product_id), None)
    if matched is None:
        raise InvalidReceipt("Google Play subscription is for a different product")
    expiry = matched.get("expiryTime")
    successful = str(matched.get("latestSuccessfulOrderId") or "").strip()
    # The deprecated latestOrderId may describe an unsuccessful attempt. It
    # can locate an old entitlement but it must never be used to refresh funds.
    order_id = successful or str(payload.get("latestOrderId") or "")
    base_order = order_id.split("..", 1)[0]
    if not expiry or not base_order:
        raise InvalidReceipt("Google Play subscription is missing its period")
    try:
        expires_at = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidReceipt("Google Play subscription expiry is unreadable") from exc
    expires_ms = int(expires_at.timestamp() * 1000)
    if expires_ms <= int(now_ms):
        raise InvalidReceipt("Google Play subscription is not active")
    # Play represents test purchases by the presence of an empty object.
    prefix = "android-sandbox" if payload.get("testPurchase") is not None else "android"
    if payload.get("subscriptionState") == "SUBSCRIPTION_STATE_IN_GRACE_PERIOD":
        successful = ""
    return VerifiedSubscription(f"{prefix}:{base_order}", expires_ms // 1000, successful or None)


def _google_account_info():
    raw = os.getenv("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON")
    if not raw:
        raise BillingNotConfigured("Google Play receipt verification is not configured.")
    if raw.lstrip().startswith("{"):
        info = json.loads(raw)
    else:
        with open(raw, "r", encoding="utf-8") as handle:
            info = json.load(handle)
    if not info.get("client_email") or not info.get("private_key"):
        raise BillingNotConfigured("Google Play receipt verification is not configured.")
    return info


def _google_access_token(info):
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = _b64url(json.dumps({
        "iss": info["client_email"],
        "scope": "https://www.googleapis.com/auth/androidpublisher",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": now,
        "exp": now + 3600,
    }).encode())
    signing_input = f"{header}.{claim}".encode()
    key = serialization.load_pem_private_key(info["private_key"].encode(), password=None)
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    assertion = f"{header}.{claim}.{_b64url(signature)}"
    body = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }).encode()
    request = urllib.request.Request("https://oauth2.googleapis.com/token", data=body)
    with urllib.request.urlopen(request, timeout=15) as response:
        token = json.loads(response.read().decode())
    access = token.get("access_token")
    if not access:
        raise InvalidReceipt("Google Play did not accept the server credential")
    return access


def verify_google(purchase_token, now_ms=None):
    if not configured("android"):
        raise BillingNotConfigured("Google Play receipt verification is not configured.")
    info = _google_account_info()
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    try:
        access = _google_access_token(info)
    except (OSError, ValueError, InvalidReceipt) as exc:
        raise BillingNotConfigured("Google Play verification is unavailable. Try restoring later.") from exc
    url = (
        "https://androidpublisher.googleapis.com/androidpublisher/v3/applications/"
        f"{PACKAGE_NAME}/purchases/subscriptionsv2/tokens/{urllib.parse.quote(purchase_token, safe='')}"
    )
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {access}"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404, 410):
            raise InvalidReceipt("Google Play rejected the purchase token") from exc
        raise BillingNotConfigured("Google Play verification is unavailable. Try restoring later.") from exc
    except (OSError, ValueError) as exc:
        raise BillingNotConfigured("Google Play verification is unavailable. Try restoring later.") from exc
    return parse_google_subscription(payload, PRODUCT_ID, now_ms)
