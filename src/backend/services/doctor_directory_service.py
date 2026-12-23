"""DoctorDirectoryService: the clinic catalog managed by a clinic admin.

UC-25 clinics, UC-26 doctors, UC-27 specialties.
Rules: only a clinic admin changes the catalog; an admin edits only their own clinic and its
doctors; new doctors are always created in the admin's clinic.
"""
from ..daos.booking_policy_dao import BookingPolicyDAO
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.clinic_dao import ClinicDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.specialty_dao import SpecialtyDAO
from ..daos.user_dao import UserDAO
from ..models import AccountStatus, BookingPolicy, Clinic, Doctor, Role, Specialty, SupportStaff, User, utcnow
from ..models.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .validation import as_bool, optional_text, required_int, required_text, valid_timezone

MIN_PASSWORD_LENGTH = 8


class DoctorDirectoryService:
    def __init__(self, database):
        self._database = database
        self._clinics = ClinicDAO(database)
        self._specialties = SpecialtyDAO(database)
        self._doctors = DoctorDAO(database)
        self._users = UserDAO(database)
        self._admins = ClinicAdminDAO(database)
        self._policies = BookingPolicyDAO(database)
        self._audit = AuditService(database)

    def admin_profile(self, actor):
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only clinic admins can manage the catalog.")
        profile = self._admins.find_by_user_id(actor.user_id)
        if profile is None:
            raise ForbiddenException("This account has no clinic to manage.")
        return profile

    # ---------- clinics (UC-25) ----------
    def list_clinics(self):
        return self._clinics.find_all()

    def save_clinic(self, actor, data, clinic_id=None):
        profile = self.admin_profile(actor)
        name = required_text(data, "name", 120)
        zone = valid_timezone(required_text(data, "timezone", 50))
        with self._database.transaction():
            if clinic_id is None:
                if self._clinics.find_by_name(name):
                    raise ConflictException(f"A clinic named '{name}' already exists.")
                clinic = self._clinics.save(Clinic(name=name, timezone=zone, is_active=True))
                self._policies.save(BookingPolicy.default_for(clinic.clinic_id))
                action = "CLINIC_CREATED"
            else:
                clinic = self._clinics.find_by_id(clinic_id)
                if clinic is None:
                    raise NotFoundException("Clinic not found.")
                if not profile.can_manage(clinic.clinic_id):
                    raise ForbiddenException("You can only edit your own clinic.")
                same_name = self._clinics.find_by_name(name)
                if same_name and same_name.clinic_id != clinic.clinic_id:
                    raise ConflictException(f"A clinic named '{name}' already exists.")
                clinic.name, clinic.timezone = name, zone
                if "is_active" in data:
                    clinic.is_active = as_bool(data["is_active"])
                action = "CLINIC_UPDATED"
            self._audit.record(actor.user_id, action, "clinic", clinic.clinic_id)
        return clinic

    # ---------- specialties (UC-27) ----------
    def list_specialties(self):
        return self._specialties.find_all()

    def save_specialty(self, actor, data, specialty_id=None):
        self.admin_profile(actor)
        name = required_text(data, "name", 80)
        with self._database.transaction():
            same_name = self._specialties.find_by_name(name)
            if specialty_id is None:
                if same_name:
                    raise ConflictException(f"Specialty '{name}' already exists.")
                specialty = self._specialties.save(Specialty(name=name))
            else:
                specialty = self._specialties.find_by_id(specialty_id)
                if specialty is None:
                    raise NotFoundException("Specialty not found.")
                if same_name and same_name.specialty_id != specialty.specialty_id:
                    raise ConflictException(f"Specialty '{name}' already exists.")
                specialty.name = name
            self._audit.record(actor.user_id, "SPECIALTY_SAVED", "specialty", specialty.specialty_id)
        return specialty

    # ---------- doctors (UC-26) ----------
    def list_doctors(self, actor):
        return self._doctors.find_by_clinic(self.admin_profile(actor).clinic_id)

    def save_doctor(self, actor, data, doctor_id=None):
        profile = self.admin_profile(actor)
        full_name = required_text(data, "full_name", 120)
        specialty = self._specialties.find_by_id(required_int(data, "specialty_id"))
        if specialty is None:
            raise ValidationException("The selected specialty does not exist.")
        bio = optional_text(data, "bio", 2000)

        with self._database.transaction():
            if doctor_id is None:
                doctor = self._create_doctor(profile, data, full_name, specialty, bio)
                action = "DOCTOR_CREATED"
            else:
                doctor = self._own_doctor(profile, doctor_id)
                doctor.full_name = full_name
                doctor.specialty_id = specialty.specialty_id
                doctor.update_profile(bio)
                action = "DOCTOR_UPDATED"
            self._audit.record(actor.user_id, action, "doctor", doctor.doctor_id)
        return self._doctors.find_by_id(doctor.doctor_id)

    def _create_doctor(self, profile, data, full_name, specialty, bio):
        email = User.normalize_email(required_text(data, "email", 255))
        if "@" not in email or email.startswith("@") or email.endswith("@"):
            raise ValidationException("'email' is not a valid e-mail address.")
        password = data.get("password") or ""
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValidationException(f"The temporary password must be at least {MIN_PASSWORD_LENGTH} characters.")
        if self._users.find_by_email(email):
            raise ConflictException("An account with this e-mail already exists.")
        user = self._users.save(User(email=email, password_hash=User.hash_password(password), role=Role.DOCTOR,
                                     status=AccountStatus.ACTIVE, failed_logins=0, email_verified_at=utcnow()))
        return self._doctors.save(Doctor(user_id=user.user_id, clinic_id=profile.clinic_id,
                                         specialty_id=specialty.specialty_id, full_name=full_name, bio=bio,
                                         is_active=True))

    # ---------- reception staff (role SUPPORT) ----------
    def list_reception(self, actor):
        from sqlalchemy import select

        profile = self.admin_profile(actor)
        rows = self._database.session.execute(
            select(SupportStaff, User).join(User, SupportStaff.user_id == User.user_id)
            .where(SupportStaff.clinic_id == profile.clinic_id).order_by(SupportStaff.full_name)).all()
        return [{"user_id": user.user_id, "full_name": staff.full_name, "email": user.email,
                 "active": user.status == AccountStatus.ACTIVE} for staff, user in rows]

    def add_reception(self, actor, data):
        """Creates a receptionist of the admin's clinic with no usable password: the caller e-mails a link to set one,
        so no password is ever chosen or shared by the admin. Returns the new user's e-mail."""
        import secrets

        profile = self.admin_profile(actor)
        full_name = required_text(data, "full_name", 120)
        email = User.normalize_email(required_text(data, "email", 255))
        if "@" not in email or email.startswith("@") or email.endswith("@"):
            raise ValidationException("'email' is not a valid e-mail address.")
        with self._database.transaction():
            if self._users.find_by_email(email):
                raise ConflictException("An account with this e-mail already exists.")
            user = self._users.save(User(email=email, password_hash="!" + secrets.token_hex(16), role=Role.SUPPORT,
                                         status=AccountStatus.ACTIVE, failed_logins=0, email_verified_at=utcnow()))
            self._database.session.add(SupportStaff(user_id=user.user_id, clinic_id=profile.clinic_id,
                                                    full_name=full_name))
            self._database.session.flush()
            self._audit.record(actor.user_id, "RECEPTION_STAFF_CREATED", "user", user.user_id)
        return email

    def _own_doctor(self, profile, doctor_id):
        doctor = self._doctors.find_by_id(doctor_id)
        # 404 (not 403) so an admin cannot find out which doctors exist in other clinics.
        if doctor is None or not profile.can_manage(doctor.clinic_id):
            raise NotFoundException("Doctor not found.")
        return doctor

    def set_doctor_active(self, actor, doctor_id, active):
        profile = self.admin_profile(actor)
        with self._database.transaction():
            doctor = self._own_doctor(profile, doctor_id)
            doctor.is_active = as_bool(active)
            self._audit.record(actor.user_id, "DOCTOR_ACTIVATED" if doctor.is_active else "DOCTOR_DEACTIVATED",
                               "doctor", doctor.doctor_id)
        return doctor
