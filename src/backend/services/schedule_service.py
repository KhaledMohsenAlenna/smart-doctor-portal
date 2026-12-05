"""ScheduleService: business rules of the doctor workspace.

UC-21 manage working hours, UC-40 generate slots, UC-19 day schedule, UC-20 update status.
Working hours are in the clinic time zone (clinic.timezone). Slots are built in that zone and
converted to UTC before saving, so daylight-saving changes never move an appointment.
"""
from datetime import datetime, time, timedelta

from ..daos.appointment_dao import AppointmentDAO
from ..daos.booking_policy_dao import BookingPolicyDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.slot_dao import SlotDAO
from ..daos.working_hours_dao import WorkingHoursDAO
from ..models import AppointmentStatus, AvailabilitySlot, Role, SlotStatus, WorkingHours, utcnow
from ..models.base import local_to_utc, to_local
from ..models.exceptions import ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .validation import parse_hhmm, parse_iso_date

MAX_WORKING_HOUR_ROWS = 50
DOCTOR_STATUS_CHOICES = {AppointmentStatus.COMPLETED.value, AppointmentStatus.NO_SHOW.value}


def compute_slot_times(hours, start_date, days, timezone_name, slot_minutes):
    """Pure function: every (start_utc, end_utc) for `days` days from `start_date`,
    built from the weekly working hours in the clinic time zone."""
    step = timedelta(minutes=slot_minutes)
    result = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        for row in hours:
            if row.weekday != day.weekday():
                continue
            cursor = datetime.combine(day, row.start_time)
            end = datetime.combine(day, row.end_time)
            while cursor + step <= end:
                result.append((local_to_utc(cursor, timezone_name), local_to_utc(cursor + step, timezone_name)))
                cursor += step
    return sorted(result)


def find_overlap(rows):
    for index, first in enumerate(rows):
        for second in rows[index + 1:]:
            if first.overlaps(second):
                return first, second
    return None


class ScheduleService:
    def __init__(self, database, config):
        self._database = database
        self._slot_minutes = config.get("SLOT_MINUTES", 30)
        self._doctors = DoctorDAO(database)
        self._hours = WorkingHoursDAO(database)
        self._slots = SlotDAO(database)
        self._appointments = AppointmentDAO(database)
        self._policies = BookingPolicyDAO(database)
        self._audit = AuditService(database)

    # ---------- helpers ----------
    def doctor_for(self, actor):
        """The doctor profile of the logged-in user. The id never comes from the request."""
        if actor is None or actor.role != Role.DOCTOR:
            raise ForbiddenException("Only doctors can use the doctor workspace.")
        doctor = self._doctors.find_by_user_id(actor.user_id)
        if doctor is None:
            raise ForbiddenException("This account has no doctor profile.")
        return doctor

    @staticmethod
    def local_today(doctor, now=None):
        return to_local(now or utcnow(), doctor.clinic.timezone).date()

    # ---------- UC-21 working hours ----------
    def get_working_hours(self, actor):
        return self._hours.find_by_doctor(self.doctor_for(actor).doctor_id)

    def set_working_hours(self, actor, rows):
        """Replaces the whole weekly schedule. rows: [{"weekday": 6, "start": "09:00", "end": "13:00"}]."""
        doctor = self.doctor_for(actor)
        if not isinstance(rows, list):
            raise ValidationException("'hours' must be a list.")
        if len(rows) > MAX_WORKING_HOUR_ROWS:
            raise ValidationException(f"At most {MAX_WORKING_HOUR_ROWS} rows are allowed.")

        new_rows = [self._parse_row(doctor.doctor_id, row) for row in rows]
        for row in new_rows:
            row.validate()
        clash = find_overlap(new_rows)
        if clash:
            first, second = clash
            raise ValidationException(f"Working hours overlap: {first.label()} and {second.label()}.")

        with self._database.transaction():
            self._hours.delete_by_doctor(doctor.doctor_id)
            for row in new_rows:
                self._hours.save(row)
            self._audit.record(actor.user_id, "WORKING_HOURS_UPDATED", "doctor", doctor.doctor_id)
        return self._hours.find_by_doctor(doctor.doctor_id)

    @staticmethod
    def _parse_row(doctor_id, row):
        if not isinstance(row, dict):
            raise ValidationException("Each working-hours row must be an object.")
        try:
            weekday = int(row.get("weekday"))
        except (TypeError, ValueError):
            raise ValidationException("'weekday' must be a number from 0 (Monday) to 6 (Sunday).")
        return WorkingHours(doctor_id=doctor_id, weekday=weekday,
                            start_time=parse_hhmm(row.get("start"), "start"),
                            end_time=parse_hhmm(row.get("end"), "end"))

    # ---------- UC-40 generate slots ----------
    def generate_slots(self, actor, days=None, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        horizon = self._policies.get_or_default(doctor.clinic_id).booking_horizon_days
        if days in (None, ""):
            days = horizon
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise ValidationException("'days' must be a whole number.")
        if days < 1:
            raise ValidationException("'days' must be at least 1.")
        days = min(days, horizon)

        hours = self._hours.find_by_doctor(doctor.doctor_id)
        if not hours:
            raise ValidationException("Set your working hours before generating slots.")

        start_date = self.local_today(doctor, now)
        candidates = [(start, end) for start, end in compute_slot_times(
            hours, start_date, days, doctor.clinic.timezone, self._slot_minutes) if start > now]
        created = 0
        with self._database.transaction():
            if candidates:
                existing = self._slots.find_start_times(doctor.doctor_id, candidates[0][0],
                                                        candidates[-1][0] + timedelta(seconds=1))
                new_slots = [AvailabilitySlot(doctor_id=doctor.doctor_id, starts_at=start, ends_at=end,
                                              status=SlotStatus.OPEN, version=0)
                             for start, end in candidates if start not in existing]
                self._slots.save_all(new_slots)
                created = len(new_slots)
            self._audit.record(actor.user_id, "SLOTS_GENERATED", "doctor", doctor.doctor_id)
        return {
            "created": created,
            "already_existed": len(candidates) - created,
            "from": start_date.isoformat(),
            "to": (start_date + timedelta(days=days - 1)).isoformat(),
            "slot_minutes": self._slot_minutes,
            "upcoming_by_status": self._slots.count_by_status(doctor.doctor_id, now),
        }

    # ---------- UC-19 day schedule ----------
    def day_schedule(self, actor, day_text=None, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        zone = doctor.clinic.timezone
        day = parse_iso_date(day_text) if day_text else self.local_today(doctor, now)
        from_utc = local_to_utc(datetime.combine(day, time(0)), zone)
        to_utc = local_to_utc(datetime.combine(day + timedelta(days=1), time(0)), zone)
        rows = self._appointments.find_for_doctor_between(doctor.doctor_id, from_utc, to_utc)
        return {
            "doctor": doctor,
            "date": day.isoformat(),
            "previous_date": (day - timedelta(days=1)).isoformat(),
            "next_date": (day + timedelta(days=1)).isoformat(),
            "timezone": zone,
            "appointments": [self.appointment_view(row, zone, now) for row in rows],
        }

    @staticmethod
    def appointment_view(appointment, zone, now):
        return {
            "appointment_id": appointment.appointment_id,
            "patient_name": appointment.patient.full_name if appointment.patient else None,
            "start": to_local(appointment.slot.starts_at, zone).strftime("%H:%M"),
            "end": to_local(appointment.slot.ends_at, zone).strftime("%H:%M"),
            "status": appointment.status.value,
            "can_update": appointment.status == AppointmentStatus.BOOKED and now >= appointment.slot.starts_at,
        }

    # ---------- UC-20 update status ----------
    def update_status(self, actor, appointment_id, new_status, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        if new_status not in DOCTOR_STATUS_CHOICES:
            raise ValidationException("A doctor can set the status to COMPLETED or NO_SHOW only.")
        with self._database.transaction():
            appointment = self._appointments.find_by_id_for_update(appointment_id)
            if appointment is None:
                raise NotFoundException("Appointment not found.")
            if appointment.slot.doctor_id != doctor.doctor_id:
                raise ForbiddenException("This appointment belongs to another doctor.")
            if new_status == AppointmentStatus.COMPLETED.value:
                appointment.complete(now)
            else:
                appointment.mark_no_show(now)
            self._audit.record(actor.user_id, f"APPOINTMENT_{new_status}", "appointment", appointment_id)
        return self.appointment_view(appointment, doctor.clinic.timezone, now)
