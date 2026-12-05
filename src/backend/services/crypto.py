"""Password and token helpers (no Flask, no DB)."""
import hashlib
import hmac
import secrets

import bcrypt

MAX_PASSWORD_LEN = 64  # keeps us safely below bcrypt's 72-byte input limit


def hash_password(plain: str, rounds: int = 12) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt(rounds)).decode("ascii")


def verify_password(plain: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), password_hash.encode("ascii"))
    except (ValueError, TypeError):
        return False


def new_token() -> str:
    """Random URL-safe token; only its SHA-256 hash is stored in the database."""
    return secrets.token_urlsafe(32)


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()  # 64 hex chars


def csrf_token_for(session_token: str, secret_key: str) -> str:
    return hmac.new(secret_key.encode("utf-8"), session_token.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
