"""Doctor time off and the schedule exceptions it creates (Phase 5, sequence diagram SD-3).

UC-22  doctor adds time off: OPEN slots inside it become BLOCKED; BOOKED slots are kept and every clinic admin gets a
       SCHEDULE_CHANGED notification for each affected appointment. Slot generation skips time off.
UC-30  clinic admin resolves the exceptions: cancel the appointment (patient notified, slot BLOCKED) or keep it.
"""
from datetime import datetime, time, timedelta

from ..daos.appointment_dao import AppointmentDAO
from ..daos.audit_event_dao import AuditEventDAO
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.notification_dao import NotificationDAO
from ..daos.slot_dao import SlotDAO
from ..daos.time_off_dao import TimeOffDAO
from ..models import AppointmentStatus, NotificationType, Role, TimeOff, utcnow
from ..models.base import local_to_utc, to_local
from ..models.exceptions import (ConflictException, ForbiddenException, NotFoundException, ValidationException)
from .audit_service import AuditService
from .validation import parse_hhmm, parse_iso_date

MAX_TIME_OFF_DAYS = 90
MAX_REASON = 255
EXCEPTION_KEPT = "SCHEDULE_EXCEPTION_KEPT"
RESOLUTIONS = ("cancel", "keep")


class AvailabilityService:
    def __init__(self, database, config=None):
        self._database = database
        self._doctors = DoctorDAO(database)
        self._time_off = TimeOffDAO(database)
        self._slots = SlotDAO(database)
        self._appointments = AppointmentDAO(database)
        self._notifications = NotificationDAO(database)
        self._admins = ClinicAdminDAO(database)
        self._audit_events = AuditEventDAO(database)
        self._audit = AuditService(database)

    # ---------- helpers ----------
    def _doctor(self, actor):
        if actor is None or actor.role != Role.DOCTOR:
            raise ForbiddenException("Only a doctor can manage time off.")
        doctor = self._doctors.find_by_user_id(actor.user_id)
        if doctor is None:
            raise NotFoundException("Doctor profile not found.")
        return doctor

    def _admin_clinic(self, actor):
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only a clinic admin can resolve schedule exceptions.")
        admin = self._admins.find_by_user_id(actor.user_id)
        if admin is None:
            raise ForbiddenException("No clinic is linked to this admin account.")
        return admin.clinic_id

    @staticmethod
    def time_off_view(entry, zone):
        return {"id": entry.id, "starts_at": to_local(entry.starts_at, zone).strftime("%Y-%m-%d %H:%M"),
                "ends_at": to_local(entry.ends_at, zone).strftime("%Y-%m-%d %H:%M"), "reason": entry.reason or ""}

    @staticmethod
    def parse_range(data, zone, now):
        """Local start/end (date + optional HH:MM) -> UTC range. A missing time means the whole day."""
        start_day = parse_iso_date((data.get("start_date") or "").strip())
        end_day = parse_iso_date((data.get("end_date") or data.get("start_date") or "").strip())
        start_time = parse_hhmm(data["start_time"], "start_time") if data.get("start_time") else time(0)
        if data.get("end_time"):
            end_local = datetime.combine(end_day, parse_hhmm(data["end_time"], "end_time"))
        else:
            end_local = datetime.combine(end_day + timedelta(days=1), time(0))
        starts_at = local_to_utc(datetime.combine(start_day, start_time), zone)
        ends_at = local_to_utc(end_local, zone)
        if ends_at <= starts_at:
            raise ValidationException("The time off must end after it starts.")
        if ends_at <= now:
            raise ValidationException("The time off must be in the future.")
        if ends_at - starts_at > timedelta(days=MAX_TIME_OFF_DAYS):
            raise ValidationException(f"One time off can last at most {MAX_TIME_OFF_DAYS} days.")
        return starts_at, ends_at

    # ---------- UC-22 ----------
    def list_time_off(self, actor, now=None):
        doctor = self._doctor(actor)
        zone = doctor.clinic.timezone
        return [self.time_off_view(entry, zone) for entry in self._time_off.find_by_doctor(doctor.doctor_id,
                                                                                         now or utcnow())]

    def add_time_off(self, actor, data, now=None):
        doctor = self._doctor(actor)
        now = now or utcnow()
        starts_at, ends_at = self.parse_range(data, doctor.clinic.timezone, now)
        reason = (data.get("reason") or "").strip()[:MAX_REASON] or None
        with self._database.transaction():
            if self._time_off.find_overlapping(doctor.doctor_id, starts_at, ends_at):
                raise ConflictException("This period overlaps time off you already added.")
            entry = self._time_off.save(TimeOff(doctor_id=doctor.doctor_id, starts_at=starts_at, ends_at=ends_at,
                                                reason=reason))
            blocked = 0
            for slot in self._slots.find_for_doctor_between(doctor.doctor_id, starts_at, ends_at):
                if slot.starts_at >= now and slot.block_if_open():
                    blocked += 1
            affected = [appointment for appointment in self._appointments.find_booked_for_doctor_between(
                doctor.doctor_id, max(starts_at, now), ends_at)]
            admin_user_ids = [admin.user_id for admin in self._admins.find_by_clinic(doctor.clinic_id)]
            for appointment in affected:
                for admin_user_id in admin_user_ids:
                    self._notifications.queue(appointment.appointment_id, admin_user_id,
                                              NotificationType.SCHEDULE_CHANGED)
            self._audit.record(actor.user_id, "TIME_OFF_ADDED", "time_off", entry.id)
        return {**self.time_off_view(entry, doctor.clinic.timezone), "blocked_slots": blocked,
                "affected_appointments": len(affected)}

    def is_off(self, doctor_id, starts_at, ends_at, periods=None):
        periods = periods if periods is not None else self._time_off.find_overlapping(doctor_id, starts_at, ends_at)
        return any(entry.starts_at < ends_at and starts_at < entry.ends_at for entry in periods)

    # ---------- UC-30 ----------
    def schedule_exceptions(self, actor, now=None):
        clinic_id = self._admin_clinic(actor)
        now = now or utcnow()
        kept = self._audit_events.resource_ids_with_action(EXCEPTION_KEPT, "appointment")
        rows = []
        for entry in self._time_off.find_for_clinic(clinic_id, now):
            doctor = self._doctors.find_by_id(entry.doctor_id)
            zone = doctor.clinic.timezone
            for appointment in self._appointments.find_booked_for_doctor_between(entry.doctor_id,
                                                                                 max(entry.starts_at, now),
                                                                                 entry.ends_at):
                if appointment.appointment_id in kept:
                    continue
                rows.append({
                    "appointment_id": appointment.appointment_id,
                    "doctor": doctor.full_name,
                    "patient": appointment.patient.full_name if appointment.patient else None,
                    "start": to_local(appointment.slot.starts_at, zone).strftime("%Y-%m-%d %H:%M"),
                    "time_off": self.time_off_view(entry, zone),
                })
        return rows

    def resolve_exception(self, actor, appointment_id, resolution, now=None):
        clinic_id = self._admin_clinic(actor)
        now = now or utcnow()
        if resolution not in RESOLUTIONS:
            raise ValidationException("Choose 'cancel' or 'keep'.")
        with self._database.transaction():
            appointment = self._appointments.find_by_id_for_update(appointment_id)
            if appointment is None or appointment.slot.doctor.clinic_id != clinic_id:
                raise NotFoundException("Appointment not found.")
            if appointment.status != AppointmentStatus.BOOKED:
                raise ConflictException("Only a booked appointment can be resolved.")
            if not self.is_off(appointment.slot.doctor_id, appointment.slot.starts_at, appointment.slot.ends_at):
                raise ConflictException("This appointment is not inside a time off.")
            if resolution == "cancel":
                appointment.cancel("CLINIC", "The doctor is not available at this time (time off).", now)
                appointment.slot.block()
                self._notifications.queue(appointment.appointment_id, appointment.patient.user_id,
                                          NotificationType.CANCELLED)
                self._audit.record(actor.user_id, "SCHEDULE_EXCEPTION_CANCELLED", "appointment", appointment_id)
            else:
                self._audit.record(actor.user_id, EXCEPTION_KEPT, "appointment", appointment_id)
        return {"appointment_id": appointment_id, "resolution": resolution, "status": appointment.status.value}
