"""Clinic-admin management screens (Phase 5).

UC-28  manage users and roles: list the clinic's accounts, suspend / disable / re-activate, unlock after lockout
UC-29  set the clinic booking policy (cancel window, reschedule limit, active limit, booking horizon)
UC-33  reports for a date range: appointments by status, no-show and cancellation rates, per-doctor load,
       slot utilisation and notification delivery; CSV export
Every admin sees only the clinic linked to their account.
"""
import csv
import io
from datetime import datetime, time, timedelta

from ..daos.appointment_dao import AppointmentDAO
from ..daos.booking_policy_dao import BookingPolicyDAO
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.notification_dao import NotificationDAO
from ..daos.patient_dao import PatientDAO
from ..daos.slot_dao import SlotDAO
from ..daos.user_dao import UserDAO
from ..models import AccountStatus, AppointmentStatus, BookingPolicy, Role, utcnow
from ..models.base import local_to_utc, to_local
from ..models.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .validation import parse_iso_date

POLICY_LIMITS = {  # field: (minimum, maximum, label)
    "cancel_window_hours": (0, 168, "Cancellation window (hours)"),
    "max_reschedules": (0, 10, "Reschedules per appointment"),
    "max_active_per_patient": (1, 20, "Active appointments per patient"),
    "booking_horizon_days": (1, 180, "Booking horizon (days)"),
}
MAX_REPORT_DAYS = 366


def rate(part, whole):
    return round(100.0 * part / whole, 1) if whole else 0.0


class ClinicManagementService:
    def __init__(self, database, config=None):
        self._database = database
        self._admins = ClinicAdminDAO(database)
        self._users = UserDAO(database)
        self._patients = PatientDAO(database)
        self._doctors = DoctorDAO(database)
        self._policies = BookingPolicyDAO(database)
        self._appointments = AppointmentDAO(database)
        self._slots = SlotDAO(database)
        self._notifications = NotificationDAO(database)
        self._audit = AuditService(database)

    def clinic_of(self, actor):
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only a clinic admin can use this page.")
        admin = self._admins.find_by_user_id(actor.user_id)
        if admin is None:
            raise ForbiddenException("No clinic is linked to this admin account.")
        return admin.clinic_id

    # ---------- UC-28 users and roles ----------
    def _display_name(self, user):
        if user.role == Role.PATIENT:
            profile = self._patients.find_by_user_id(user.user_id)
        elif user.role == Role.DOCTOR:
            profile = self._doctors.find_by_user_id(user.user_id)
        else:
            profile = None
        return profile.full_name if profile else user.email

    def list_users(self, actor, now=None):
        clinic_id = self.clinic_of(actor)
        now = now or utcnow()
        return [{"user_id": user.user_id, "email": user.email, "name": self._display_name(user),
                 "role": user.role.value, "status": user.status.value, "locked": user.is_locked(now),
                 "email_verified": user.email_verified_at is not None, "is_me": user.user_id == actor.user_id}
                for user in self._users.find_for_clinic(clinic_id)]

    def _clinic_user(self, actor, user_id):
        clinic_id = self.clinic_of(actor)
        user = next((user for user in self._users.find_for_clinic(clinic_id) if user.user_id == user_id), None)
        if user is None:
            raise NotFoundException("User not found in your clinic.")
        return user

    def set_status(self, actor, user_id, status):
        try:
            status = AccountStatus(str(status or "").upper())
        except ValueError:
            raise ValidationException("Status must be ACTIVE, SUSPENDED or DISABLED.")
        user = self._clinic_user(actor, user_id)
        if user.user_id == actor.user_id:
            raise ConflictException("You cannot change the status of your own account.")
        with self._database.transaction():
            user.status = status
            self._audit.record(actor.user_id, f"USER_{status.value}", "user", user.user_id)
        return {"user_id": user.user_id, "status": user.status.value}

    def unlock(self, actor, user_id):
        user = self._clinic_user(actor, user_id)
        with self._database.transaction():
            user.register_successful_login()  # failed_logins = 0, locked_until = None
            self._audit.record(actor.user_id, "USER_UNLOCKED", "user", user.user_id)
        return {"user_id": user.user_id, "locked": False}

    # ---------- UC-29 booking policy ----------
    @staticmethod
    def policy_view(policy):
        return {field: getattr(policy, field) for field in POLICY_LIMITS}

    def get_policy(self, actor):
        return self.policy_view(self._policies.get_or_default(self.clinic_of(actor)))

    def save_policy(self, actor, data):
        clinic_id = self.clinic_of(actor)
        values, errors = {}, {}
        for field, (low, high, label) in POLICY_LIMITS.items():
            try:
                value = int(str(data.get(field, "")).strip())
            except (TypeError, ValueError):
                errors[field] = f"{label} must be a whole number."
                continue
            if not low <= value <= high:
                errors[field] = f"{label} must be between {low} and {high}."
            values[field] = value
        if errors:
            raise ValidationException("Check the highlighted values.", errors)
        with self._database.transaction():
            policy = self._policies.find_by_clinic(clinic_id)
            if policy is None:
                policy = self._policies.save(BookingPolicy(clinic_id=clinic_id, **values))
            else:
                for field, value in values.items():
                    setattr(policy, field, value)
            self._audit.record(actor.user_id, "BOOKING_POLICY_UPDATED", "booking_policy", policy.policy_id)
        return self.policy_view(policy)

    # ---------- UC-33 reports ----------
    def report(self, actor, from_text=None, to_text=None, now=None):
        clinic_id = self.clinic_of(actor)
        now = now or utcnow()
        zone = "UTC"
        clinic_doctors = self._doctors.find_by_clinic(clinic_id)
        if clinic_doctors and clinic_doctors[0].clinic is not None:
            zone = clinic_doctors[0].clinic.timezone
        today = to_local(now, zone).date()
        # default: the last 30 days and the next 30 days (past results and the booked load ahead)
        end_day = parse_iso_date(to_text) if to_text else today + timedelta(days=30)
        start_day = parse_iso_date(from_text) if from_text else today - timedelta(days=30)
        if start_day > end_day:
            raise ValidationException("'From' must be on or before 'To'.")
        if (end_day - start_day).days >= MAX_REPORT_DAYS:
            raise ValidationException(f"A report covers at most {MAX_REPORT_DAYS} days.")
        from_utc = local_to_utc(datetime.combine(start_day, time(0)), zone)
        to_utc = local_to_utc(datetime.combine(end_day + timedelta(days=1), time(0)), zone)

        appointments = self._appointments.find_for_clinic_between(clinic_id, from_utc, to_utc)
        by_status = {status.value: 0 for status in AppointmentStatus}
        per_doctor = {}
        for appointment in appointments:
            by_status[appointment.status.value] += 1
            doctor = appointment.slot.doctor
            row = per_doctor.setdefault(doctor.doctor_id, {"doctor": doctor.full_name, "total": 0,
                                                           **{status.value: 0 for status in AppointmentStatus}})
            row["total"] += 1
            row[appointment.status.value] += 1
        finished = by_status["COMPLETED"] + by_status["NO_SHOW"]
        slots = self._slots.count_for_clinic_between(clinic_id, from_utc, to_utc)
        total_slots = sum(slots.values())
        delivery = {}
        for notification, _ in self._notifications.find_for_scope(clinic_id=clinic_id, limit=10000):
            delivery[notification.status.value] = delivery.get(notification.status.value, 0) + 1
        for row in per_doctor.values():
            row["no_show_rate"] = rate(row["NO_SHOW"], row["COMPLETED"] + row["NO_SHOW"])
        return {
            "from": start_day.isoformat(), "to": end_day.isoformat(), "timezone": zone,
            "total_appointments": len(appointments), "by_status": by_status,
            "no_show_rate": rate(by_status["NO_SHOW"], finished),
            "cancellation_rate": rate(by_status["CANCELLED"], len(appointments)),
            "slots": slots, "slot_utilisation": rate(slots.get("BOOKED", 0), total_slots),
            "per_doctor": sorted(per_doctor.values(), key=lambda row: (-row["total"], row["doctor"])),
            "notifications": delivery,
        }

    def report_csv(self, actor, from_text=None, to_text=None, now=None):
        data = self.report(actor, from_text, to_text, now)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        statuses = [status.value for status in AppointmentStatus]
        writer.writerow(["Report", f"{data['from']} to {data['to']} ({data['timezone']})"])
        writer.writerow(["Doctor", "Total", *statuses, "No-show rate %"])
        for row in data["per_doctor"]:
            writer.writerow([row["doctor"], row["total"], *[row[status] for status in statuses], row["no_show_rate"]])
        writer.writerow(["All doctors", data["total_appointments"], *[data["by_status"][s] for s in statuses],
                         data["no_show_rate"]])
        return buffer.getvalue()
