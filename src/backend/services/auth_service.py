"""AuthService: registration, login with lockout, sessions, logout.
Owns the transactions. Never touches SQLAlchemy directly (DAOs only).
"""
import logging
import re
from datetime import date, datetime, timedelta

from src.backend.daos.auth_token_dao import AuthTokenDAO
from src.backend.daos.base_dao import transaction
from src.backend.daos.patient_dao import PatientDAO
from src.backend.daos.session_dao import SessionDAO
from src.backend.daos.user_dao import UserDAO
from src.backend.exceptions import (ConflictException, ForbiddenException,
                                    TooManyRequestsException,
                                    UnauthenticatedException, ValidationException)
from src.backend.models import AuthSession, AuthToken, Patient, User
from . import crypto

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")
INVALID_CREDENTIALS = "Invalid email or password."


def utcnow() -> datetime:
    """Naive UTC (the database stores UTC, see data design 4.4.2)."""
    return datetime.utcnow()


class LoggingNotifier:
    """Default notifier used until EmailSmsAdapter (Mai) is wired in.
    Never logs the token itself in production-like configs."""

    def send_verification(self, email: str, raw_token: str) -> None:
        log.info("verification e-mail queued for %s", email)


class AuthService:
    def __init__(self, settings: dict, notifier=None, users=None, patients=None,
                 sessions=None, tokens=None):
        self.s = settings
        self.notifier = notifier or LoggingNotifier()
        self.users = users or UserDAO()
        self.patients = patients or PatientDAO()
        self.sessions = sessions or SessionDAO()
        self.tokens = tokens or AuthTokenDAO()
        # constant-time defence: verify against a dummy hash for unknown e-mails
        self._dummy_hash = crypto.hash_password("dummy-password-1", self.s["BCRYPT_ROUNDS"])

    # ------------------------------------------------------------ validation
    @staticmethod
    def normalize_email(email) -> str:
        return (email or "").strip().lower()

    def _validate_registration(self, dto: dict) -> dict:
        email = self.normalize_email(dto.get("email"))
        password = dto.get("password") or ""
        full_name = (dto.get("full_name") or "").strip()
        phone = (dto.get("phone") or "").strip() or None
        dob_raw = (dto.get("date_of_birth") or "").strip() or None
        errors = {}

        if not EMAIL_RE.match(email) or len(email) > 255:
            errors["email"] = "Enter a valid e-mail address."
        if not (8 <= len(password) <= crypto.MAX_PASSWORD_LEN):
            errors["password"] = "Password must be 8 to 64 characters."
        elif not (re.search(r"[A-Za-z]", password) and re.search(r"[0-9]", password)):
            errors["password"] = "Password must contain letters and digits."
        if not (2 <= len(full_name) <= 120):
            errors["full_name"] = "Full name must be 2 to 120 characters."
        if phone and not PHONE_RE.match(phone):
            errors["phone"] = "Enter a valid phone number."
        dob = None
        if dob_raw:
            try:
                dob = date.fromisoformat(dob_raw)
                if dob >= date.today():
                    raise ValueError
            except ValueError:
                errors["date_of_birth"] = "Enter a valid past date (YYYY-MM-DD)."
        if errors:
            exc = ValidationException("Please correct the highlighted fields.")
            exc.details = errors
            raise exc
        return dict(email=email, password=password, full_name=full_name,
                    phone=phone, dob=dob)

    # -------------------------------------------------------------- register
    def register(self, dto: dict) -> dict:
        """UC-01. The role is ALWAYS PATIENT: any role in the request is ignored."""
        v = self._validate_registration(dto)
        if self.users.email_exists(v["email"]):
            raise ConflictException("An account with this e-mail already exists.",
                                    code="EMAIL_TAKEN")
        now = utcnow()
        raw_verify = crypto.new_token()
        with transaction():
            user = self.users.save(User(
                email=v["email"],
                password_hash=crypto.hash_password(v["password"], self.s["BCRYPT_ROUNDS"]),
                role="PATIENT", status="ACTIVE", failed_logins=0))
            self.patients.save(Patient(user_id=user.user_id, full_name=v["full_name"],
                                       phone=v["phone"], date_of_birth=v["dob"]))
            self.tokens.save(AuthToken(
                user_id=user.user_id, type="VERIFY_EMAIL",
                token_hash=crypto.hash_token(raw_verify),
                expires_at=now + timedelta(hours=self.s["VERIFY_TOKEN_TTL_HOURS"])))
            result = self._user_dict(user, v["full_name"])
        # after COMMIT: sending e-mail never blocks/rolls back the registration
        try:
            self.notifier.send_verification(v["email"], raw_verify)
        except Exception:  # pragma: no cover
            log.exception("could not send verification e-mail")
        return result

    # ----------------------------------------------------------------- login
    def authenticate(self, email, password, now=None):
        """UC-03. Returns (user_dict, raw_session_token) or raises."""
        now = now or utcnow()
        email = self.normalize_email(email)
        password = password or ""
        user = self.users.find_by_email(email) if email else None

        if user is None:
            crypto.verify_password(password, self._dummy_hash)  # equalise timing
            raise UnauthenticatedException(INVALID_CREDENTIALS, code="INVALID_CREDENTIALS")

        if user.is_locked(now):
            raise TooManyRequestsException(
                "Too many failed attempts. Try again later.", code="ACCOUNT_LOCKED")

        if not crypto.verify_password(password, user.password_hash):
            with transaction():  # committed even though we raise afterwards
                user.failed_logins = (user.failed_logins or 0) + 1
                if user.failed_logins >= self.s["MAX_FAILED_LOGINS"]:
                    user.locked_until = now + timedelta(minutes=self.s["LOCK_MINUTES"])
                    user.failed_logins = 0
                self.users.update(user)
            raise UnauthenticatedException(INVALID_CREDENTIALS, code="INVALID_CREDENTIALS")

        if not user.is_active():
            raise ForbiddenException("This account is not active.", code="ACCOUNT_INACTIVE")

        raw = crypto.new_token()
        with transaction():
            user.failed_logins = 0
            user.locked_until = None
            self.users.update(user)
            self.sessions.save(AuthSession(
                user_id=user.user_id, token_hash=crypto.hash_token(raw),
                expires_at=now + timedelta(hours=self.s["SESSION_TTL_HOURS"])))
            result = self._user_dict(user)
        return result, raw

    # --------------------------------------------------------------- session
    def resolve_session(self, raw_token, now=None):
        """Used by the auth middleware. Returns (user, session) or None."""
        if not raw_token:
            return None
        now = now or utcnow()
        sess = self.sessions.find_active_by_hash(crypto.hash_token(raw_token), now)
        if sess is None:
            return None
        user = self.users.find_by_id(sess.user_id)
        if user is None or not user.is_active():
            return None
        return user, sess

    def logout(self, session_id: int) -> None:
        """UC-04. The session can never be reused after this."""
        with transaction():
            self.sessions.revoke(session_id, utcnow())

    def describe_user(self, user) -> dict:
        return self._user_dict(user)

    # --------------------------------------------------------------- helpers
    def _user_dict(self, user, full_name=None) -> dict:
        if full_name is None:
            patient = self.patients.find_by_user_id(user.user_id)
            full_name = patient.full_name if patient else None
        return {"user_id": user.user_id, "email": user.email, "role": user.role,
                "full_name": full_name, "email_verified": user.is_email_verified()}
