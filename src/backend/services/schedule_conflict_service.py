"""Schedule conflicts: a doctor's schedule change never cancels a booked appointment silently.

When time off, a closed slot or new working hours hit a booked appointment:
  1. the appointment stays BOOKED (the patient keeps the time until they or the clinic act),
  2. a ScheduleConflict opens in the clinic's admin / reception queue,
  3. the patient gets a SCHEDULE_CHANGED notification with a link to reschedule or cancel; because the clinic caused
     the change, the patient may then reschedule or cancel even inside the cancellation window and without using
     one of their reschedules (BookingService asks has_open_conflict),
  4. when the appointment is cancelled or rescheduled the conflict resolves itself, and the freed slot is BLOCKED
     (the doctor is not available), never reopened for booking.
Staff can also resolve a conflict from the queue: "keep" (the doctor will see the patient after all) or "cancel" (the
patient was contacted), both through the two-step confirmation gate and audited.
"""
from datetime import datetime, time, timedelta

from sqlalchemy import select

from ..daos.base_dao import BaseDAO
from ..daos.doctor_dao import DoctorDAO
from ..models import (Appointment, AppointmentStatus, AvailabilitySlot, ConflictCause, ConflictStatus, Doctor, Role,
                      ScheduleConflict, SlotStatus, TimeOff, utcnow)
from ..models.base import local_to_utc, to_local
from ..models.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .notification_service import NotificationService
from .validation import parse_hhmm, parse_iso_date

MAX_TIME_OFF_DAYS = 60
MAX_REASON = 255
CAUSE_LABELS = {ConflictCause.TIME_OFF: "Doctor time off", ConflictCause.SLOT_CLOSED: "Booked slot closed",
                ConflictCause.HOURS_CHANGED: "Working hours changed"}
STAFF_ROLES = (Role.CLINIC_ADMIN, Role.SUPPORT)


class ScheduleConflictService:
    def __init__(self, database, config=None):
        self._database = database
        self._config = config or {}
        self._conflicts = BaseDAO(database, ScheduleConflict)
        self._time_off = BaseDAO(database, TimeOff)
        self._doctors = DoctorDAO(database)
        self._notifications = NotificationService(database, self._config)
        self._audit = AuditService(database)

    # ---------- used by the other services, inside their transaction ----------
    def open_for(self, appointment, cause, actor_user_id, now=None):
        """Opens (once) a conflict for a booked appointment and notifies the patient. Returns the conflict."""
        existing = self.open_conflict(appointment.appointment_id)
        if existing is not None:
            return existing
        conflict = self._conflicts.save(ScheduleConflict(
            appointment_id=appointment.appointment_id, clinic_id=appointment.slot.doctor.clinic_id, cause=cause,
            status=ConflictStatus.OPEN, created_by=actor_user_id, created_at=now or utcnow()))
        from ..models import NotificationType

        self._notifications.queue(appointment.appointment_id, appointment.patient.user_id,
                                  NotificationType.SCHEDULE_CHANGED)
        self._audit.record(actor_user_id, "SCHEDULE_CONFLICT_OPENED", "appointment", appointment.appointment_id)
        return conflict

    def open_conflict(self, appointment_id):
        return self._conflicts.find_one_by(appointment_id=appointment_id, status=ConflictStatus.OPEN)

    def has_open_conflict(self, appointment_id):
        return self.open_conflict(appointment_id) is not None

    def on_released(self, appointment, resolution, actor_user_id, now=None):
        """Call after a booked appointment was cancelled / moved. Resolves its conflict; returns True when the freed
        slot must stay BLOCKED (the doctor is unavailable at that time)."""
        conflict = self.open_conflict(appointment.appointment_id)
        unavailable = self.doctor_unavailable(appointment.slot.doctor_id, appointment.slot.starts_at,
                                              appointment.slot.ends_at)
        if conflict is not None:
            conflict.resolve(actor_user_id, resolution, now)
            self._audit.record(actor_user_id, "SCHEDULE_CONFLICT_RESOLVED", "appointment", appointment.appointment_id)
            unavailable = True
        return unavailable

    def doctor_unavailable(self, doctor_id, starts_at, ends_at):
        statement = select(TimeOff.id).where(TimeOff.doctor_id == doctor_id, TimeOff.starts_at < ends_at,
                                             TimeOff.ends_at > starts_at).limit(1)
        return self._database.session.execute(statement).first() is not None

    def time_off_ranges(self, doctor_id, from_utc, to_utc):
        statement = select(TimeOff.starts_at, TimeOff.ends_at).where(
            TimeOff.doctor_id == doctor_id, TimeOff.starts_at < to_utc, TimeOff.ends_at > from_utc)
        return [tuple(row) for row in self._database.session.execute(statement)]

    # ---------- doctor time off ----------
    def _doctor(self, actor, doctor_id=None):
        if actor.role == Role.DOCTOR:
            doctor = self._doctors.find_by_user_id(actor.user_id)
            if doctor is None:
                raise ForbiddenException("This account has no doctor profile.")
            return doctor
        if actor.role in STAFF_ROLES and doctor_id is not None:
            doctor = self._doctors.find_by_id(doctor_id)
            if doctor is None or doctor.clinic_id != actor.clinic_id:
                raise NotFoundException("Doctor not found.")  # other clinics look the same as missing
            return doctor
        raise ForbiddenException("Only the doctor or the clinic staff can add time off.")

    def parse_period(self, doctor, data, now):
        """{start_date, end_date[, start_time, end_time]} in the clinic time zone -> (start_utc, end_utc)."""
        zone = doctor.clinic.timezone
        start_day = parse_iso_date(data.get("start_date"))
        end_day = parse_iso_date(data.get("end_date") or data.get("start_date"))
        start_clock = parse_hhmm(data.get("start_time"), "start_time") if data.get("start_time") else time(0)
        end_clock = parse_hhmm(data.get("end_time"), "end_time") if data.get("end_time") else None
        start = local_to_utc(datetime.combine(start_day, start_clock), zone)
        end = local_to_utc(datetime.combine(end_day, end_clock) if end_clock
                           else datetime.combine(end_day + timedelta(days=1), time(0)), zone)
        if end <= start:
            raise ValidationException("The time off must end after it starts.")
        if end <= now:
            raise ValidationException("The time off is in the past.")
        if end - start > timedelta(days=MAX_TIME_OFF_DAYS):
            raise ValidationException(f"Add at most {MAX_TIME_OFF_DAYS} days at a time.")
        return max(start, now), end

    def _affected(self, doctor, start, end):
        session = self._database.session
        booked = list(session.execute(
            select(Appointment).join(AvailabilitySlot, Appointment.slot_id == AvailabilitySlot.slot_id)
            .where(AvailabilitySlot.doctor_id == doctor.doctor_id, Appointment.status == AppointmentStatus.BOOKED,
                   AvailabilitySlot.starts_at < end, AvailabilitySlot.ends_at > start)
            .order_by(AvailabilitySlot.starts_at)).unique().scalars().all())
        open_slots = list(session.execute(
            select(AvailabilitySlot).where(AvailabilitySlot.doctor_id == doctor.doctor_id,
                                           AvailabilitySlot.status == SlotStatus.OPEN,
                                           AvailabilitySlot.starts_at < end, AvailabilitySlot.ends_at > start)
        ).scalars().all())
        return booked, open_slots

    def preview_time_off(self, actor, data, doctor_id=None, now=None):
        now = now or utcnow()
        doctor = self._doctor(actor, doctor_id)
        start, end = self.parse_period(doctor, data, now)
        booked, open_slots = self._affected(doctor, start, end)
        zone = doctor.clinic.timezone
        warnings = [f"{len(open_slots)} open slot(s) in this period will be closed for booking."]
        if booked:
            warnings.insert(0, f"{len(booked)} booked appointment(s) fall in this period. They are NOT cancelled: "
                               "each patient is notified to reschedule or cancel, and each appointment appears in the "
                               "clinic's conflict queue until it is handled.")
        return {"title": "Add time off",
                "summary": [f"Doctor: {doctor.full_name}",
                            f"From: {to_local(start, zone):%a %d %b %Y, %H:%M} ({zone})",
                            f"To: {to_local(end, zone):%a %d %b %Y, %H:%M} ({zone})",
                            f"Reason: {(data.get('reason') or '-')[:MAX_REASON]}"],
                "warnings": warnings, "booked": len(booked), "open_slots": len(open_slots)}

    def apply_time_off(self, actor, data, doctor_id=None, now=None):
        now = now or utcnow()
        doctor = self._doctor(actor, doctor_id)
        start, end = self.parse_period(doctor, data, now)
        with self._database.transaction():
            self._doctors.find_by_id_for_update(doctor.doctor_id)  # one schedule change per doctor at a time
            booked, open_slots = self._affected(doctor, start, end)
            self._time_off.save(TimeOff(doctor_id=doctor.doctor_id, starts_at=start, ends_at=end,
                                        reason=(data.get("reason") or "").strip()[:MAX_REASON] or None))
            for slot in open_slots:
                slot.block()
            for appointment in booked:
                self.open_for(appointment, ConflictCause.TIME_OFF, actor.user_id, now)
            self._audit.record(actor.user_id, "TIME_OFF_ADDED", "doctor", doctor.doctor_id)
        return {"blocked_slots": len(open_slots), "conflicts": len(booked)}

    def upcoming_time_off(self, actor, doctor_id=None, now=None):
        now = now or utcnow()
        doctor = self._doctor(actor, doctor_id)
        zone = doctor.clinic.timezone
        rows = self._database.session.execute(
            select(TimeOff).where(TimeOff.doctor_id == doctor.doctor_id, TimeOff.ends_at > now)
            .order_by(TimeOff.starts_at)).scalars().all()
        return [{"from": f"{to_local(row.starts_at, zone):%a %d %b %Y, %H:%M}",
                 "to": f"{to_local(row.ends_at, zone):%a %d %b %Y, %H:%M}", "reason": row.reason} for row in rows]

    # ---------- staff queue ----------
    def _check_staff(self, actor):
        if actor is None or actor.role not in STAFF_ROLES or actor.clinic_id is None:
            raise ForbiddenException("The conflict queue is for clinic staff.")

    def queue(self, actor, now=None):
        self._check_staff(actor)
        now = now or utcnow()
        rows = self._database.session.execute(
            select(ScheduleConflict).where(ScheduleConflict.clinic_id == actor.clinic_id,
                                           ScheduleConflict.status == ConflictStatus.OPEN)
            .order_by(ScheduleConflict.created_at)).unique().scalars().all()
        return [self.view(row, now) for row in rows]

    @staticmethod
    def view(conflict, now):
        appointment = conflict.appointment
        slot = appointment.slot
        zone = slot.doctor.clinic.timezone
        hours_left = (slot.starts_at - now).total_seconds() / 3600
        return {"conflict_id": conflict.conflict_id, "appointment_id": appointment.appointment_id,
                "cause": conflict.cause.value, "cause_label": CAUSE_LABELS[conflict.cause],
                "patient": appointment.patient.full_name, "phone": appointment.patient.phone,
                "doctor": slot.doctor.full_name, "when": f"{to_local(slot.starts_at, zone):%a %d %b %Y, %H:%M}",
                "urgent": hours_left < 24, "past": hours_left <= 0}

    def _own_conflict(self, actor, conflict_id, for_update=False):
        self._check_staff(actor)
        conflict = (self._conflicts.find_by_id_for_update(conflict_id) if for_update
                    else self._conflicts.find_by_id(conflict_id))
        if conflict is None or conflict.clinic_id != actor.clinic_id:
            raise NotFoundException("Conflict not found.")
        return conflict

    def preview_resolution(self, actor, conflict_id, action, now=None):
        conflict = self._own_conflict(actor, conflict_id)
        if not conflict.is_open():
            raise ConflictException("This conflict is already resolved.")
        view = self.view(conflict, now or utcnow())
        summary = [f"Patient: {view['patient']}", f"Doctor: {view['doctor']}", f"Time: {view['when']}",
                   f"Cause: {view['cause_label']}"]
        if action == "keep":
            return {"title": "Keep the appointment", "summary": summary,
                    "warnings": ["The appointment stays booked: confirm the doctor will see this patient."]}
        if action == "cancel":
            return {"title": "Cancel for the patient", "summary": summary,
                    "warnings": ["Do this after you contacted the patient. The patient is notified, the time stays "
                                 "closed for booking. This cannot be undone."]}
        raise ValidationException("Unknown action.")

    def apply_resolution(self, actor, conflict_id, action, now=None):
        now = now or utcnow()
        if action not in ("keep", "cancel"):
            raise ValidationException("Unknown action.")
        with self._database.transaction():
            conflict = self._own_conflict(actor, conflict_id, for_update=True)
            if not conflict.is_open():
                raise ConflictException("This conflict is already resolved.")
            appointment = BaseDAO(self._database, Appointment).find_by_id_for_update(conflict.appointment_id)
            if action == "cancel" and appointment.status == AppointmentStatus.BOOKED:
                from ..daos.slot_dao import SlotDAO
                from ..models import NotificationType

                SlotDAO(self._database).lock_for_update([appointment.slot_id])
                appointment.cancel("CLINIC", "Doctor unavailable (cancelled by the clinic)", now)
                appointment.slot.release()
                appointment.slot.block()
                self._notifications.queue(appointment.appointment_id, appointment.patient.user_id,
                                          NotificationType.CANCELLED)
            conflict.resolve(actor.user_id, "STAFF_CANCELLED" if action == "cancel" else "STAFF_KEPT", now)
            self._audit.record(actor.user_id, f"SCHEDULE_CONFLICT_{action.upper()}", "appointment",
                               appointment.appointment_id)
        return conflict
