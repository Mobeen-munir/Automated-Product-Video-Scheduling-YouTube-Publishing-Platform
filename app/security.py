"""Security helpers: password hashing, signed sessions, CSRF, and token encryption."""

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet, InvalidToken
from itsdangerous import BadSignature, URLSafeSerializer

from app.config import get_settings

PBKDF2_ITERATIONS = 600_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    hash_b64 = base64.urlsafe_b64encode(derived).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, iter_str, salt_b64, expected_b64 = stored_hash.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(expected_b64.encode("ascii"))
    except Exception:
        return False

    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_session_tokens() -> tuple[str, str, str]:
    """Return (raw_session_token, token_hash, csrf_token)."""
    raw = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    return raw, hash_token(raw), csrf


def _get_session_serializer() -> URLSafeSerializer:
    settings = get_settings()
    return URLSafeSerializer(settings.app_secret_key, salt="autovid-session-cookie")


def sign_session_cookie(raw_token: str) -> str:
    return _get_session_serializer().dumps(raw_token)


def unsign_session_cookie(cookie_value: str) -> str | None:
    try:
        data = _get_session_serializer().loads(cookie_value)
        return str(data) if isinstance(data, str) else None
    except BadSignature:
        return None


def _get_fernet() -> Fernet:
    settings = get_settings()
    raw_key = settings.token_encryption_key.strip()
    if raw_key and not raw_key.startswith("replace-with-"):
        return Fernet(raw_key.encode("utf-8"))

    if settings.is_production:
        raise RuntimeError(
            "TOKEN_ENCRYPTION_KEY must be set to a valid Fernet key in production."
        )

    # Local dev/test fallback derived deterministically from APP_SECRET_KEY
    digest = hashlib.sha256(f"fernet:{settings.app_secret_key}".encode("utf-8")).digest()
    derived_key = base64.urlsafe_b64encode(digest)
    return Fernet(derived_key)


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    try:
        return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt stored credential; check TOKEN_ENCRYPTION_KEY.") from exc


def sign_local_storage_url(storage_key: str, expires_epoch: int) -> str:
    settings = get_settings()
    payload = f"{storage_key}:{expires_epoch}".encode("utf-8")
    sig = hmac.new(settings.app_secret_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return sig


def verify_local_storage_signature(storage_key: str, expires_epoch: int, signature: str) -> bool:
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    if expires_epoch < now_epoch:
        return False
    expected = sign_local_storage_url(storage_key, expires_epoch)
    return hmac.compare_digest(expected, signature)


def sign_oauth_state(user_id: str) -> str:
    settings = get_settings()
    serializer = URLSafeSerializer(settings.app_secret_key, salt="youtube-oauth-state")
    return serializer.dumps(
        {
            "uid": user_id,
            "nonce": secrets.token_urlsafe(12),
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        }
    )


def verify_oauth_state(state: str) -> dict[str, object] | None:
    settings = get_settings()
    serializer = URLSafeSerializer(settings.app_secret_key, salt="youtube-oauth-state")
    try:
        data = serializer.loads(state)
    except BadSignature:
        return None
    if not isinstance(data, dict):
        return None
    exp = data.get("exp")
    if not isinstance(exp, int) or exp < int(datetime.now(timezone.utc).timestamp()):
        return None
    return data
