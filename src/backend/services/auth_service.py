"""AuthService: patient registration (UC-01), login with lockout (UC-03), logout (UC-04).

Passwords are stored as salted hashes (werkzeug). After User.MAX_FAILED_LOGINS wrong passwords
the account is locked for User.LOCK_MINUTES. Unknown e-mail and wrong password give the same
message, so the login form does not reveal which e-mails are registered.
"""
import re

from werkzeug.security import check_password_hash, generate_password_hash

from ..daos.base_dao import BaseDAO
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.patient_dao import PatientDAO
from ..daos.user_dao import UserDAO
from ..models import AccountStatus, Patient, Role, SupportStaff, User, utcnow
from ..models.exceptions import (AccountLockedException, ConflictException, ForbiddenException,
                                 UnauthenticatedException, ValidationException)
from .audit_service import AuditService
from .phone import normalize_phone
from .privacy_service import PrivacyService
from .validation import optional_text, required_text

INVALID_LOGIN = "Invalid email, mobile number or password."
CLAIM_HINT = ("This mobile number already has a record at the clinic. Sign in with a code sent to it to activate "
              "your account.")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_PATTERN = re.compile(r"^\+?[0-9 ]{7,20}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
# Checked when the e-mail is unknown, so both failure paths take about the same time.
_DUMMY_HASH = generate_password_hash("not-a-real-password")


def validate_password(password):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise ValidationException(f"The password must have at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValidationException(f"The password must have at most {MAX_PASSWORD_LENGTH} characters.")
    if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
        raise ValidationException("The password must contain letters and numbers.")
    return password


class AuthService:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._default_clinic_id = config.get("DEFAULT_CLINIC_ID", 1)
        self._users = UserDAO(database)
        self._patients = PatientDAO(database)
        self._doctors = DoctorDAO(database)
        self._admins = ClinicAdminDAO(database)
        self._support_staff = BaseDAO(database, SupportStaff)
        self._audit = AuditService(database)

    # ---------- UC-01 register ----------
    def register_patient(self, data):
        """E-mail and/or mobile (at least one). A mobile that already has a record (e.g. registered at the desk) is
        not duplicated: the patient is told to sign in with a code, which claims that record."""
        full_name = required_text(data, "full_name", 120)
        email = User.normalize_email(optional_text(data, "email", 255) or "") or None
        if email and not EMAIL_PATTERN.match(email):
            raise ValidationException("Enter a valid email address.")
        raw_phone = optional_text(data, "phone", 30)
        phone = normalize_phone(raw_phone) if raw_phone else None
        if raw_phone and phone is None:
            raise ValidationException("Enter a valid mobile number, e.g. 01001234567 or +201001234567.")
        if not email and not phone:
            raise ValidationException("Enter your e-mail or your mobile number.")
        password = validate_password(data.get("password"))
        if "confirm_password" in data and data.get("confirm_password") != password:
            raise ValidationException("The two passwords do not match.")
        privacy = PrivacyService(self._database, self._config)
        privacy.check_registration(data)  # PDPL: notice + explicit health-data consent, before anything is written

        with self._database.transaction():
            if email and self._users.find_by_email(email) is not None:
                raise ConflictException("An account with this email already exists.")
            if phone and (self._users.find_by_phone(phone) is not None or self._patients.find_one_by(phone=phone)):
                raise ConflictException(CLAIM_HINT, details={"claim_url": "/login/code"})
            language = data.get("language") if data.get("language") in ("en", "ar") else "en"
            user = self._users.save(User(email=email, phone_e164=phone, password_hash=User.hash_password(password),
                                         role=Role.PATIENT, status=AccountStatus.ACTIVE, failed_logins=0,
                                         preferred_language=language))
            self._patients.save(Patient(user_id=user.user_id, full_name=full_name, phone=phone))
            privacy.record_registration(user.user_id, data)
            self._audit.record(user.user_id, "USER_REGISTERED", "user", user.user_id)
        return self.session_identity(user)

    def find_by_identifier(self, identifier):
        """An e-mail address or a mobile number (any common Egyptian / international format)."""
        identifier = (identifier or "").strip()
        if "@" in identifier:
            return self._users.find_by_email(identifier)
        phone = normalize_phone(identifier)
        return self._users.find_by_phone(phone) if phone else None

    # ---------- UC-03 login ----------
    def login(self, identifier, password, now=None):
        now = now or utcnow()
        identifier = (identifier or "").strip()
        if not identifier or not password:
            raise ValidationException("Enter your email or mobile number and your password.")
        error = None
        with self._database.transaction():
            user = self.find_by_identifier(identifier)
            if user is None or not user.has_usable_password:
                check_password_hash(_DUMMY_HASH, password)
                raise UnauthenticatedException(INVALID_LOGIN)
            if user.is_locked(now):
                error = AccountLockedException(self._locked_message(user, now))
            elif not user.verify_password(password):
                user.register_failed_login(now)
                locked = user.is_locked(now)
                self._audit.record(user.user_id, "ACCOUNT_LOCKED" if locked else "LOGIN_FAILED", "user", user.user_id)
                error = AccountLockedException(self._locked_message(user, now)) if locked \
                    else UnauthenticatedException(INVALID_LOGIN)
            elif not user.is_active():
                error = ForbiddenException("This account is disabled. Please contact the clinic.")
            else:
                user.register_successful_login()
                self._audit.record(user.user_id, "LOGIN_SUCCEEDED", "user", user.user_id)
        # raised after the commit, so the failed-attempt counter is saved
        if error is not None:
            raise error
        return self.session_identity(user)

    def login_with_code(self, otp, now=None):
        """After OtpService.verify(LOGIN): signs the number's account in. The first code sign-in of a record made at
        the desk (no password yet) is its claim: audited ACCOUNT_CLAIMED."""
        now = now or utcnow()
        with self._database.transaction():
            user = self._users.find_by_phone(otp.phone_e164)
            if user is None:
                raise UnauthenticatedException("That code is not valid or has expired. Ask for a new one.")
            if not user.is_active():
                raise ForbiddenException("This account is disabled. Please contact the clinic.")
            claimed = user.phone_verified_at is None and not user.has_usable_password
            if user.phone_verified_at is None:
                user.phone_verified_at = now  # the code reached this number
            user.register_successful_login()
            self._audit.record(user.user_id, "ACCOUNT_CLAIMED" if claimed else "LOGIN_CODE_SUCCEEDED", "user",
                               user.user_id)
        return {**self.session_identity(user), "claimed": claimed}

    def verify_phone(self, user_id, otp, now=None):
        with self._database.transaction():
            user = self._users.find_by_id(user_id)
            if user is None or user.phone_e164 != otp.phone_e164:
                raise ValidationException("That code is not valid or has expired. Ask for a new one.")
            user.phone_verified_at = user.phone_verified_at or (now or utcnow())
            self._audit.record(user.user_id, "PHONE_VERIFIED", "user", user.user_id)
        return user

    def set_password(self, user_id, current, new, confirm):
        """Accounts made at the desk or by code have no password; others must give the current one."""
        password = validate_password(new)
        if password != confirm:
            raise ValidationException("The two passwords do not match.")
        with self._database.transaction():
            user = self._users.find_by_id(user_id)
            if user is None:
                raise UnauthenticatedException()
            if user.has_usable_password and not user.verify_password(current or ""):
                raise ValidationException("Your current password is not correct.")
            user.password_hash = User.hash_password(password)
            self._audit.record(user.user_id, "PASSWORD_CHANGED", "user", user.user_id)
        return user

    @staticmethod
    def _locked_message(user, now):
        minutes = max(1, int((user.locked_until - now).total_seconds() // 60) + 1)
        return f"Too many failed attempts. Try again in {minutes} minute(s)."

    # ---------- UC-04 logout ----------
    def record_logout(self, actor):
        if actor is None:
            return
        with self._database.transaction():
            self._audit.record(actor.user_id, "LOGOUT", "user", actor.user_id)

    def is_session_user_valid(self, user_id, role):
        user = self._users.find_by_id(user_id)  # skips soft-deleted users
        return user is not None and user.is_active() and user.role == role

    # ---------- what goes into the session ----------
    def session_identity(self, user):
        clinic_id, display_name = self._default_clinic_id, user.login_name
        if user.role == Role.PATIENT:
            patient = self._patients.find_by_user_id(user.user_id)
            display_name = patient.full_name if patient else user.login_name
        elif user.role == Role.DOCTOR:
            doctor = self._doctors.find_by_user_id(user.user_id)
            if doctor:
                clinic_id, display_name = doctor.clinic_id, doctor.full_name
        elif user.role == Role.CLINIC_ADMIN:
            admin = self._admins.find_by_user_id(user.user_id)
            if admin:
                clinic_id = admin.clinic_id
        elif user.role == Role.SUPPORT:
            staff = self._support_staff.find_one_by(user_id=user.user_id)
            if staff:
                clinic_id, display_name = staff.clinic_id, staff.full_name
        return {"user_id": user.user_id, "role": user.role.value, "clinic_id": clinic_id,
                "display_name": display_name, "email": user.email, "phone": user.phone_e164}
