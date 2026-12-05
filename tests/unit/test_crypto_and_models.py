from datetime import datetime, timedelta

from src.backend.models import AuthSession, User
from src.backend.services import crypto


def test_password_hash_roundtrip_and_not_plain():
    h = crypto.hash_password("Secret123", 4)
    assert h != "Secret123"
    assert crypto.verify_password("Secret123", h)
    assert not crypto.verify_password("wrong", h)


def test_token_hash_is_sha256_hex_and_deterministic():
    raw = crypto.new_token()
    assert len(crypto.hash_token(raw)) == 64
    assert crypto.hash_token(raw) == crypto.hash_token(raw)
    assert raw != crypto.hash_token(raw)


def test_csrf_token_depends_on_session_token():
    assert crypto.csrf_token_for("a", "k") != crypto.csrf_token_for("b", "k")


def test_user_lock_and_active_rules():
    now = datetime(2026, 12, 1, 12, 0)
    u = User(status="ACTIVE", locked_until=now + timedelta(minutes=5))
    assert u.is_locked(now) and u.is_active()
    u.locked_until = now - timedelta(seconds=1)
    assert not u.is_locked(now)
    u.status = "SUSPENDED"
    assert not u.is_active()


def test_session_validity():
    now = datetime(2026, 12, 1, 12, 0)
    s = AuthSession(expires_at=now + timedelta(hours=1), revoked_at=None)
    assert s.is_valid(now)
    s.revoked_at = now
    assert not s.is_valid(now)
