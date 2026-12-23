"""AdminOpsService: Phase 5 multi-clinic operations console for clinic admins.

Scope: an admin only sees and changes the clinic(s) they manage (ClinicAdmin.clinic_id). In the
Phase 4 schema an admin manages exactly one clinic, so the overview has one row per managed clinic.
Data the schema does not record is reported as not tracked, never estimated: wait times (no
check-in time), waitlists (no waitlist table) and specialty activation (no is_active column).
"""
from datetime import datetime, time, timedelta

from ..daos.appointment_dao import AppointmentDAO
from ..daos.clinic_dao import ClinicDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.slot_dao import SlotDAO
from ..daos.specialty_dao import SpecialtyDAO
from ..models import ConflictCause, AppointmentStatus, NotificationType, SlotStatus, utcnow
from ..models.base import local_to_utc, to_local
from ..models.exceptions import ConflictException, NotFoundException, ValidationException
from .audit_service import AuditService
from .schedule_conflict_service import ScheduleConflictService
from .notification_service import NotificationService
from .doctor_directory_service import DoctorDirectoryService
from .validation import parse_iso_date

HISTORY_DAYS = 30
OCCUPANCY_DAYS = 7
NOT_TRACKED = "Not tracked"


def rate(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


class AdminOpsService:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._directory = DoctorDirectoryService(database)
        self._clinics = ClinicDAO(database)
        self._doctors = DoctorDAO(database)
        self._specialties = SpecialtyDAO(database)
        self._appointments = AppointmentDAO(database)
        self._slots = SlotDAO(database)
        self._notifications = NotificationService(database, config)
        self._audit = AuditService(database)

    def clinic_id_of(self, actor):
        return self._directory.admin_profile(actor).clinic_id  # 403 for any other role

    def _own_doctor(self, actor, doctor_id):
        doctor = self._doctors.find_by_id(doctor_id)
        if doctor is None or doctor.clinic_id != self.clinic_id_of(actor):
            raise NotFoundException("Doctor not found.")  # same rule as DoctorDirectoryService: no cross-clinic probing
        return doctor

    # ---------- multi-clinic overview ----------
    def overview(self, actor, now=None):
        now = now or utcnow()
        clinic = self._clinics.find_by_id(self.clinic_id_of(actor))
        history = self._appointments.find_for_clinic_between(clinic.clinic_id, now - timedelta(days=HISTORY_DAYS), now)
        counts = {status: sum(1 for item in history if item.status == status) for status in AppointmentStatus}
        total = len(history)
        slots = self._slots.count_for_clinic_between(clinic.clinic_id, now, now + timedelta(days=OCCUPANCY_DAYS))
        bookable = slots.get(SlotStatus.BOOKED.value, 0) + slots.get(SlotStatus.OPEN.value, 0)
        return [{"clinic_id": clinic.clinic_id, "name": clinic.name, "timezone": clinic.timezone,
                 "is_active": clinic.is_active, "doctors": len(self._doctors.find_by_clinic(clinic.clinic_id)),
                 "appointments": total, "completed": counts[AppointmentStatus.COMPLETED],
                 "cancelled": counts[AppointmentStatus.CANCELLED], "no_show": counts[AppointmentStatus.NO_SHOW],
                 "cancel_rate": rate(counts[AppointmentStatus.CANCELLED], total),
                 "no_show_rate": rate(counts[AppointmentStatus.NO_SHOW], total),
                 "occupancy": rate(slots.get(SlotStatus.BOOKED.value, 0), bookable),
                 "booked_slots": slots.get(SlotStatus.BOOKED.value, 0), "open_slots": slots.get(SlotStatus.OPEN.value, 0),
                 "wait_time_delta": NOT_TRACKED}]

    # ---------- catalog pre-checks ----------
    def specialty_precheck(self, actor, specialty_id, now=None):
        now = now or utcnow()
        clinic_id = self.clinic_id_of(actor)
        specialty = self._specialties.find_by_id(specialty_id)
        if specialty is None:
            raise NotFoundException("Specialty not found.")
        doctors = [doctor for doctor in self._doctors.find_by_clinic(clinic_id) if doctor.specialty_id == specialty_id]
        rows = [{"doctor_id": doctor.doctor_id, "full_name": doctor.full_name, "is_active": doctor.is_active,
                 "future_booked": len(self._appointments.find_booked_for_doctor_after(doctor.doctor_id, now))}
                for doctor in doctors]
        future = sum(row["future_booked"] for row in rows)
        return {"specialty": specialty.name, "doctors": rows, "future_booked": future,
                "warning": (f"{future} upcoming booked appointment(s) depend on this specialty in your clinic."
                            if future else None),
                "can_deactivate": False,
                "gap": "Specialties have no active flag in the Phase 4 schema and are shared by all clinics, so "
                       "they cannot be deactivated here. Deactivate the affected doctors instead."}

    def preview_doctor_deactivation(self, actor, doctor_id, now=None):
        now = now or utcnow()
        doctor = self._own_doctor(actor, doctor_id)
        if not doctor.is_active:
            raise ConflictException(f"{doctor.full_name} is already inactive.")
        future = self._appointments.find_booked_for_doctor_after(doctor.doctor_id, now)
        warnings = ["Patients will no longer find this doctor or book new appointments."]
        if future:
            warnings.insert(0, f"{len(future)} upcoming booked appointment(s) stay booked and need follow-up "
                               "(use the sudden-absence preview to notify the patients).")
        return {"title": "Deactivate a doctor",
                "summary": [f"Doctor: {doctor.full_name} ({doctor.specialty.name})", "New state: inactive"],
                "warnings": warnings}

    def apply_doctor_deactivation(self, actor, doctor_id):
        return self._directory.set_doctor_active(actor, doctor_id, False)  # audited there (DOCTOR_DEACTIVATED)

    # ---------- sudden absence (reassignment preview) ----------
    def absence_preview(self, actor, doctor_id, day_text, now=None):
        now = now or utcnow()
        doctor = self._own_doctor(actor, doctor_id)
        zone = doctor.clinic.timezone
        day = parse_iso_date(day_text) if day_text else to_local(now, zone).date()
        start = local_to_utc(datetime.combine(day, time(0)), zone)
        end = local_to_utc(datetime.combine(day + timedelta(days=1), time(0)), zone)
        affected = [item for item in self._appointments.find_for_doctor_between(doctor.doctor_id, start, end)
                    if item.status == AppointmentStatus.BOOKED and item.slot.starts_at > now]
        colleagues = [other for other in self._doctors.find_by_clinic(doctor.clinic_id)
                      if other.doctor_id != doctor.doctor_id and other.is_active
                      and other.specialty_id == doctor.specialty_id]
        open_slots = []
        for other in colleagues:
            open_slots += [(slot, other) for slot in self._slots.find_open_by_doctor(other.doctor_id, now, limit=200,
                                                                                    to_utc=end) if slot.starts_at >= start]
        rows = []
        for item in affected:
            best = min(open_slots, key=lambda pair: abs((pair[0].starts_at - item.slot.starts_at).total_seconds()),
                       default=None)
            rows.append({"appointment_id": item.appointment_id, "patient_name": item.patient.full_name,
                         "time": f"{to_local(item.slot.starts_at, zone):%H:%M}",
                         "suggestion": (f"{best[1].full_name} at {to_local(best[0].starts_at, zone):%H:%M}"
                                        if best else "No open slot with a same-specialty colleague that day")})
        return {"doctor_id": doctor.doctor_id, "doctor": doctor.full_name, "date": day.isoformat(), "rows": rows,
                "waitlist": "Not configured: the Phase 4 schema has no waitlist table."}

    def preview_absence_notice(self, actor, doctor_id, day_text, now=None):
        preview = self.absence_preview(actor, doctor_id, day_text, now)
        if not preview["rows"]:
            raise ValidationException("No upcoming booked appointments for this doctor on that day.")
        return {"title": "Notify patients about a sudden absence",
                "summary": [f"Doctor: {preview['doctor']}", f"Date: {preview['date']}",
                            f"Patients to notify: {len(preview['rows'])}"],
                "warnings": ["Appointments are not moved automatically. Each patient gets a SCHEDULE_CHANGED "
                             "notification and reschedules or books a suggested colleague themselves."]}

    def apply_absence_notice(self, actor, doctor_id, day_text, now=None):
        preview = self.absence_preview(actor, doctor_id, day_text, now)
        with self._database.transaction():
            for row in preview["rows"]:
                appointment = self._appointments.find_by_id_for_update(row["appointment_id"])
                if appointment.status != AppointmentStatus.BOOKED:
                    continue
                # notifies the patient (SCHEDULE_CHANGED) and keeps the appointment in the conflict queue
                ScheduleConflictService(self._database, self._config).open_for(
                    appointment, ConflictCause.TIME_OFF, actor.user_id)
            self._audit.record(actor.user_id, "ABSENCE_NOTICE_QUEUED", "doctor", preview["doctor_id"])
        return len(preview["rows"])
