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
from .privacy_service import PrivacyService
from .validation import optional_text, required_text

INVALID_LOGIN = "Invalid email or password."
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
        full_name = required_text(data, "full_name", 120)
        email = User.normalize_email(required_text(data, "email", 255))
        if not EMAIL_PATTERN.match(email):
            raise ValidationException("Enter a valid email address.")
        password = validate_password(data.get("password"))
        if "confirm_password" in data and data.get("confirm_password") != password:
            raise ValidationException("The two passwords do not match.")
        phone = optional_text(data, "phone", 20)
        if phone and not PHONE_PATTERN.match(phone):
            raise ValidationException("Enter the phone number with digits only, e.g. +201001234567.")
        privacy = PrivacyService(self._database, self._config)
        privacy.check_registration(data)  # PDPL: notice + explicit health-data consent, before anything is written

        with self._database.transaction():
            if self._users.find_by_email(email) is not None:
                raise ConflictException("An account with this email already exists.")
            language = data.get("language") if data.get("language") in ("en", "ar") else "en"
            user = self._users.save(User(email=email, password_hash=User.hash_password(password), role=Role.PATIENT,
                                         status=AccountStatus.ACTIVE, failed_logins=0, preferred_language=language))
            self._patients.save(Patient(user_id=user.user_id, full_name=full_name, phone=phone))
            privacy.record_registration(user.user_id, data)
            self._audit.record(user.user_id, "USER_REGISTERED", "user", user.user_id)
        return self.session_identity(user)

    # ---------- UC-03 login ----------
    def login(self, email, password, now=None):
        now = now or utcnow()
        email = User.normalize_email(email)
        if not email or not password:
            raise ValidationException("Enter your email and password.")
        error = None
        with self._database.transaction():
            user = self._users.find_by_email(email)
            if user is None:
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
        clinic_id, display_name = self._default_clinic_id, user.email
        if user.role == Role.PATIENT:
            patient = self._patients.find_by_user_id(user.user_id)
            display_name = patient.full_name if patient else user.email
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
                "display_name": display_name, "email": user.email}
