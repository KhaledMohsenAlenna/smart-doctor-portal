from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column
from werkzeug.security import check_password_hash, generate_password_hash

from .base import Base, enum_column_type, utcnow
from .enums import AccountStatus, Role, TokenType
from .exceptions import InvalidStateException


class User(Base):
    __tablename__ = "users"
    # a mobile number (E.164) identifies at most one account; e-mail is optional for phone-first patients
    __table_args__ = (
        Index("uq_users_phone", "phone_e164", unique=True, postgresql_where=text("phone_e164 IS NOT NULL"),
              sqlite_where=text("phone_e164 IS NOT NULL")),
        CheckConstraint("email IS NOT NULL OR phone_e164 IS NOT NULL", name="ck_users_identifier"),
    )

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[Role] = mapped_column(enum_column_type(Role), nullable=False)
    status: Mapped[AccountStatus] = mapped_column(
        enum_column_type(AccountStatus), nullable=False, default=AccountStatus.ACTIVE
    )
    failed_logins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    email_verified_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    preferred_language: Mapped[str] = mapped_column(String(2), nullable=False, default="en")
    erased_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    phone_e164: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    phone_verified_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

    MAX_FAILED_LOGINS = 5
    LOCK_MINUTES = 15

    @staticmethod
    def hash_password(plain):
        return generate_password_hash(plain)

    @staticmethod
    def normalize_email(email):
        return (email or "").strip().lower()

    @property
    def has_usable_password(self):
        """False for desk-registered or phone-only accounts ("!" + random): they sign in with a one-time code."""
        return bool(self.password_hash) and not self.password_hash.startswith("!")

    @property
    def contact_verified(self):
        return self.email_verified_at is not None or self.phone_verified_at is not None

    @property
    def login_name(self):
        return self.email or self.phone_e164 or f"user-{self.user_id}"

    def verify_password(self, plain):
        if not plain or not self.password_hash:
            return False
        try:
            return check_password_hash(self.password_hash, plain)
        except (TypeError, ValueError):
            return False

    def register_failed_login(self, now):
        self.failed_logins = (self.failed_logins or 0) + 1
        if self.failed_logins >= self.MAX_FAILED_LOGINS:
            self.locked_until = now + timedelta(minutes=self.LOCK_MINUTES)
            self.failed_logins = 0

    def register_successful_login(self):
        self.failed_logins = 0
        self.locked_until = None

    def is_locked(self, now):
        return self.locked_until is not None and self.locked_until > now

    def is_active(self):
        return self.status == AccountStatus.ACTIVE and self.deleted_at is None


class Session(Base):
    __tablename__ = "sessions"

    session_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    def is_expired(self, now):
        return self.revoked_at is not None or self.expires_at <= now

    def is_idle(self, now, idle_minutes):
        seen = self.last_seen_at or self.created_at
        return bool(idle_minutes) and seen is not None and now - seen > timedelta(minutes=idle_minutes)

    def revoke(self, now):
        if self.revoked_at is None:
            self.revoked_at = now

    def mark_used(self, now):
        if self.revoked_at is not None:
            raise InvalidStateException("Session is already revoked.")
        self.revoked_at = now


class ConfirmationNonce(Base):
    """A used two-step confirmation token: its nonce is stored so the token cannot be replayed."""
    __tablename__ = "confirmation_nonces"

    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    used_at: Mapped[datetime] = mapped_column(nullable=False, default=utcnow)


class AuthToken(Base):
    __tablename__ = "auth_tokens"

    token_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    type: Mapped[TokenType] = mapped_column(enum_column_type(TokenType), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

    def is_expired(self, now):
        return self.used_at is not None or self.expires_at <= now

    def mark_used(self, now):
        if self.used_at is not None:
            raise InvalidStateException("Token has already been used.")
        self.used_at = now
