"""Server-side sessions, e-mail verification and password reset.

Sessions: the browser cookie (signed by Flask) holds a random session id; the database keeps only its SHA-256 in the
`sessions` table. Logout, a password reset and an account being disabled revoke it at once; a session idle for
SESSION_IDLE_MINUTES ends too. A stolen copy of an old cookie is therefore useless after logout.

Tokens (auth_tokens): 32 random bytes, sent only inside the link; the database stores the SHA-256. One use each,
VERIFY_EMAIL lasts 48 hours, RESET_PASSWORD 30 minutes, and issuing a new token invalidates the older ones.
"Forgot password" answers the same way whether or not the e-mail exists (no account enumeration).
Messages are sent after the transaction commits, so a rollback never mails a dead link.
"""
import hashlib
import logging
import secrets
from datetime import timedelta

from flask import url_for

from ..adapters.notify import DeliveryError, OutgoingMessage
from ..daos.base_dao import BaseDAO
from ..daos.patient_dao import PatientDAO
from ..daos.user_dao import UserDAO
from ..models import AuthToken, Channel, Session, TokenType, User, utcnow
from ..models.exceptions import ValidationException
from . import notification_templates
from .audit_service import AuditService

logger = logging.getLogger(__name__)

TOKEN_LIFETIME = {TokenType.VERIFY_EMAIL: timedelta(hours=48), TokenType.RESET_PASSWORD: timedelta(minutes=30)}
TOUCH_EVERY = timedelta(minutes=5)
INVALID_LINK = "This link is invalid or has expired. Ask for a new one."


def token_hash(raw):
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


class SessionService:
    def __init__(self, database, config):
        self._database = database
        self._lifetime = config.get("PERMANENT_SESSION_LIFETIME") or timedelta(hours=8)
        self._idle_minutes = config.get("SESSION_IDLE_MINUTES", 120)
        self._sessions = BaseDAO(database, Session)

    def start(self, user_id, ip_address=None, user_agent=None, now=None):
        now = now or utcnow()
        raw = secrets.token_urlsafe(32)
        with self._database.transaction():
            self._sessions.save(Session(user_id=user_id, token_hash=token_hash(raw), expires_at=now + self._lifetime,
                                        created_at=now, last_seen_at=now, ip_address=(ip_address or None) and
                                        ip_address[:45], user_agent=(user_agent or "")[:200] or None))
        return raw

    def validate(self, raw, user_id, now=None):
        """True when the session id belongs to this user and is neither revoked, expired nor idle."""
        if not raw:
            return False
        now = now or utcnow()
        row = self._sessions.find_one_by(token_hash=token_hash(raw))
        if row is None or row.user_id != user_id or row.is_expired(now):
            return False
        if row.is_idle(now, self._idle_minutes):
            with self._database.transaction():
                row.revoke(now)
            return False
        if row.last_seen_at is None or now - row.last_seen_at > TOUCH_EVERY:
            with self._database.transaction():
                row.last_seen_at = now
        return True

    def revoke(self, raw, now=None):
        if not raw:
            return
        with self._database.transaction():
            row = self._sessions.find_one_by(token_hash=token_hash(raw))
            if row is not None:
                row.revoke(now or utcnow())

    def revoke_all(self, user_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            for row in self._sessions.find_all_by(user_id=user_id, revoked_at=None):
                row.revoke(now)


class AccountService:
    def __init__(self, database, config, senders):
        self._database = database
        self._config = config
        self._senders = senders
        self._users = UserDAO(database)
        self._patients = PatientDAO(database)
        self._tokens = BaseDAO(database, AuthToken)
        self._audit = AuditService(database)

    # ---------- tokens ----------
    def _issue(self, user, token_type, now):
        for old in self._tokens.find_all_by(user_id=user.user_id, type=token_type, used_at=None):
            old.used_at = now  # only the newest link works
        raw = secrets.token_urlsafe(32)
        self._tokens.save(AuthToken(user_id=user.user_id, type=token_type, token_hash=token_hash(raw),
                                    expires_at=now + TOKEN_LIFETIME[token_type]))
        return raw

    def _valid_token(self, raw, token_type, now, for_update=False):
        if not raw or len(raw) > 128:
            return None
        token = self._tokens.find_one_by(token_hash=token_hash(raw), type=token_type)
        if token is not None and for_update:
            token = self._tokens.find_by_id_for_update(token.token_id)
        if token is None or token.is_expired(now):
            return None
        return token

    def _send_email(self, user, kind, link, **context):
        if not user.email:
            return False  # phone-only account: codes go by SMS / WhatsApp instead
        sender = self._senders.get(Channel.EMAIL)
        if sender is None:
            logger.warning("account_email_not_sent kind=%s reason=email_channel_not_configured", kind)
            return False
        patient = self._patients.find_by_user_id(user.user_id)
        name = patient.full_name if patient else user.login_name
        subject, body = notification_templates.render(kind, user.preferred_language or "en", name=name, link=link,
                                                      **context)
        try:
            sender.send(OutgoingMessage(Channel.EMAIL, user.email, body, subject))
        except DeliveryError as error:
            logger.warning("account_email_failed kind=%s reason=%s", kind, error.reason)
            return False
        return True

    def _link(self, endpoint, raw):
        return self._config.get("PUBLIC_BASE_URL", "").rstrip("/") + url_for(endpoint, token=raw)

    # ---------- e-mail verification ----------
    def send_verification(self, user_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            user = self._users.find_by_id(user_id)
            if user is None or not user.email or user.email_verified_at is not None:
                return False
            raw = self._issue(user, TokenType.VERIFY_EMAIL, now)
        return self._send_email(user, "VERIFY_EMAIL", self._link("auth.verify_email_link", raw),
                                hours=int(TOKEN_LIFETIME[TokenType.VERIFY_EMAIL].total_seconds() // 3600))

    def verify_email(self, raw, now=None):
        now = now or utcnow()
        with self._database.transaction():
            token = self._valid_token(raw, TokenType.VERIFY_EMAIL, now, for_update=True)
            if token is None:
                raise ValidationException(INVALID_LINK)
            token.mark_used(now)
            user = self._users.find_by_id(token.user_id)
            if user is None:
                raise ValidationException(INVALID_LINK)
            if user.email_verified_at is None:
                user.email_verified_at = now
                self._audit.record(user.user_id, "EMAIL_VERIFIED", "user", user.user_id)
        return user

    # ---------- password reset ----------
    def request_password_reset(self, email, now=None):
        """Always returns None and behaves the same for unknown e-mails (no enumeration)."""
        now = now or utcnow()
        email = User.normalize_email(email)[:255]
        if not email:
            raise ValidationException("Enter your e-mail address.")
        with self._database.transaction():
            user = self._users.find_by_email(email)
            if user is None or not user.is_active():
                return None
            raw = self._issue(user, TokenType.RESET_PASSWORD, now)
            self._audit.record(user.user_id, "PASSWORD_RESET_REQUESTED", "user", user.user_id)
        self._send_email(user, "RESET_PASSWORD", self._link("auth.reset_password_link", raw),
                         minutes=int(TOKEN_LIFETIME[TokenType.RESET_PASSWORD].total_seconds() // 60))
        return None

    def reset_token_is_valid(self, raw, now=None):
        return self._valid_token(raw, TokenType.RESET_PASSWORD, now or utcnow()) is not None

    def reset_password(self, raw, password, confirm_password, now=None):
        from .auth_service import validate_password

        now = now or utcnow()
        validate_password(password)
        if password != confirm_password:
            raise ValidationException("The two passwords do not match.")
        with self._database.transaction():
            token = self._valid_token(raw, TokenType.RESET_PASSWORD, now, for_update=True)
            if token is None:
                raise ValidationException(INVALID_LINK)
            token.mark_used(now)
            user = self._users.find_by_id(token.user_id)
            if user is None or not user.is_active():
                raise ValidationException(INVALID_LINK)
            user.password_hash = User.hash_password(password)
            user.register_successful_login()  # clears a lockout: the owner proved access to the mailbox
            if user.email_verified_at is None:
                user.email_verified_at = now  # the reset link reached the mailbox, which proves it
            self._audit.record(user.user_id, "PASSWORD_RESET", "user", user.user_id)
        SessionService(self._database, self._config).revoke_all(user.user_id, now)  # sign out every device
        return user
