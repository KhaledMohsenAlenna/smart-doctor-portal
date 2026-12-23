"""DoctorCopilotService: Phase 5 doctor AI copilot workspace.

Every method starts from the logged-in doctor (ScheduleService.doctor_for); ids from the request
are only accepted when they belong to that doctor, otherwise ForbiddenException (403).
Writes have a preview_* method (no write) and an apply_* method, called only after confirmation.
The copilot never writes a diagnosis: the pre-visit brief is built from appointment history only,
because the schema stores no clinical notes.
"""
from datetime import datetime, time, timedelta

from ..daos.appointment_dao import AppointmentDAO
from ..daos.slot_dao import SlotDAO
from ..daos.working_hours_dao import WorkingHoursDAO
from ..models import AppointmentStatus, NotificationType, SlotStatus, utcnow
from ..models.base import local_to_utc, to_local
from ..models.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .notification_service import NotificationService
from .knowledge_governance_service import KnowledgeGovernanceService
from .schedule_service import ScheduleService, compute_slot_times
from .validation import parse_iso_date

STATUS_FILTERS = tuple(status.value for status in AppointmentStatus)
MAX_QUESTION_CHARS = 500
LOOKUP_TOP_K = 5
SLOT_ACTIONS = ("close", "reopen")


class DoctorCopilotService:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._schedule = ScheduleService(database, config)
        self._slot_minutes = config.get("SLOT_MINUTES", 30)
        self._appointments = AppointmentDAO(database)
        self._slots = SlotDAO(database)
        self._hours = WorkingHoursDAO(database)
        self._notifications = NotificationService(database, config)
        self._audit = AuditService(database)

    def doctor_for(self, actor):
        return self._schedule.doctor_for(actor)

    def _day_bounds(self, doctor, day_text, now):
        zone = doctor.clinic.timezone
        day = parse_iso_date(day_text) if day_text else self._schedule.local_today(doctor, now)
        start = local_to_utc(datetime.combine(day, time(0)), zone)
        return day, start, local_to_utc(datetime.combine(day + timedelta(days=1), time(0)), zone)

    # ---------- schedule with status filter and notice delivery ----------
    def schedule(self, actor, day_text=None, status=None, now=None):
        now = now or utcnow()
        view = self._schedule.day_schedule(actor, day_text, now)
        status = (status or "").upper()
        if status and status not in STATUS_FILTERS:
            raise ValidationException(f"Unknown status '{status}'.")
        rows = [row for row in view["appointments"] if not status or row["status"] == status]
        doctor = view["doctor"]
        _, start, end = self._day_bounds(doctor, view["date"], now)
        upcoming = {item.appointment_id for item in self._appointments.find_for_doctor_between(doctor.doctor_id, start, end)
                    if item.status == AppointmentStatus.BOOKED and item.slot.starts_at > now}
        latest = {}
        for notification in self._notifications.find_for_appointments([row["appointment_id"] for row in rows]):
            latest[notification.appointment_id] = notification  # ordered by id: the last one wins
        for row in rows:
            notice = latest.get(row["appointment_id"])
            row["notice"] = (f"{notice.type.value} · {notice.status.value}" if notice else None)
            row["can_request_reschedule"] = row["appointment_id"] in upcoming
        view.update(appointments=rows, status=status, status_filters=STATUS_FILTERS)
        return view

    # ---------- slot management ----------
    def slots(self, actor, day_text=None, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        _, start, end = self._day_bounds(doctor, day_text, now)
        zone = doctor.clinic.timezone
        return [{"slot_id": slot.slot_id, "status": slot.status.value,
                 "start": to_local(slot.starts_at, zone).strftime("%H:%M"),
                 "end": to_local(slot.ends_at, zone).strftime("%H:%M"),
                 "can_close": slot.status in (SlotStatus.OPEN, SlotStatus.BOOKED) and slot.starts_at > now,
                 "can_reopen": slot.status == SlotStatus.BLOCKED and slot.starts_at > now}
                for slot in self._slots.find_for_doctor_between(doctor.doctor_id, start, end)]

    def _own_slot(self, doctor, slot_id, for_update=False):
        slot = (self._slots.lock_for_update([slot_id]).get(slot_id) if for_update
                else self._slots.find_by_id(slot_id))
        if slot is None:
            raise NotFoundException("Slot not found.")
        if slot.doctor_id != doctor.doctor_id:
            raise ForbiddenException("This slot belongs to another doctor.")
        return slot

    def _check_slot_action(self, doctor, slot, action, now):
        if action not in SLOT_ACTIONS:
            raise ValidationException("Unknown slot action.")
        if slot.starts_at <= now:
            raise ConflictException("Past slots cannot be changed.")
        if action == "close" and slot.status not in (SlotStatus.OPEN, SlotStatus.BOOKED):
            raise ConflictException("This slot is already closed.")
        if action == "reopen":
            if slot.status != SlotStatus.BLOCKED:
                raise ConflictException("Only a closed (blocked) slot can be reopened.")
            hours = self._hours.find_by_doctor(doctor.doctor_id)
            day = to_local(slot.starts_at, doctor.clinic.timezone).date()
            valid = set(compute_slot_times(hours, day, 1, doctor.clinic.timezone, self._slot_minutes))
            if (slot.starts_at, slot.ends_at) not in valid:
                raise ConflictException("This time is outside your current working hours, so it cannot be reopened.")

    def preview_slot_action(self, actor, slot_id, action, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        slot = self._own_slot(doctor, slot_id)
        self._check_slot_action(doctor, slot, action, now)
        local = to_local(slot.starts_at, doctor.clinic.timezone)
        when = f"{local:%A %d %B %Y, %H:%M} ({doctor.clinic.timezone})"
        if action == "close" and slot.status == SlotStatus.BOOKED:
            return {"title": "Close a booked slot", "summary": [f"Slot: {when}", "A patient is booked at this time"],
                    "warnings": ["The appointment is NOT cancelled. The patient is notified to reschedule or cancel, "
                                 "and the clinic staff see it in the conflict queue until it is handled. "
                                 "The time will not be offered to anyone else."]}
        if action == "close":
            return {"title": "Close an open slot", "summary": [f"Slot: {when}", "New status: BLOCKED"],
                    "warnings": ["Patients will no longer be able to book this time."]}
        return {"title": "Reopen a closed slot", "summary": [f"Slot: {when}", "New status: OPEN"],
                "warnings": ["Patients will be able to book this time again."]}

    def apply_slot_action(self, actor, slot_id, action, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        with self._database.transaction():
            slot = self._own_slot(doctor, slot_id, for_update=True)
            self._check_slot_action(doctor, slot, action, now)  # again: the slot may have changed meanwhile
            if action == "close" and slot.status == SlotStatus.BOOKED:
                from ..models import AppointmentStatus, ConflictCause
                from .schedule_conflict_service import ScheduleConflictService

                appointment = self._appointments.find_one_by(slot_id=slot.slot_id, status=AppointmentStatus.BOOKED)
                if appointment is not None:
                    ScheduleConflictService(self._database, self._config).open_for(
                        appointment, ConflictCause.SLOT_CLOSED, actor.user_id, now)
            elif action == "close":
                slot.block()
            else:
                slot.reopen()
                from .waitlist_service import WaitlistService

                self._database.session.flush()
                WaitlistService(self._database, self._config).offer_slot(slot, now, actor.user_id)
            self._audit.record(actor.user_id, "SLOT_CLOSED" if action == "close" else "SLOT_REOPENED",
                               "availability_slot", slot.slot_id)
        return slot

    # ---------- reschedule proposal (the patient decides, UC-13 stays patient-only) ----------
    def _own_appointment(self, doctor, appointment_id, for_update=False):
        appointment = (self._appointments.find_by_id_for_update(appointment_id) if for_update
                       else self._appointments.find_by_id(appointment_id))
        if appointment is None:
            raise NotFoundException("Appointment not found.")
        if appointment.slot.doctor_id != doctor.doctor_id:
            raise ForbiddenException("This appointment belongs to another doctor.")
        return appointment

    def _check_proposal(self, appointment, now):
        if appointment.status != AppointmentStatus.BOOKED or appointment.slot.starts_at <= now:
            raise ConflictException("Only an upcoming booked appointment can get a reschedule request.")

    def preview_reschedule_request(self, actor, appointment_id, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        appointment = self._own_appointment(doctor, appointment_id)
        self._check_proposal(appointment, now)
        zone = doctor.clinic.timezone
        alternatives = [f"{to_local(slot.starts_at, zone):%a %d %b %H:%M}"
                        for slot in self._slots.find_open_by_doctor(doctor.doctor_id, now, limit=5)]
        return {"title": "Ask the patient to reschedule",
                "summary": [f"Patient: {appointment.patient.full_name}",
                            f"Current time: {to_local(appointment.slot.starts_at, zone):%A %d %B %Y, %H:%M}",
                            "Open times you can suggest: " + (", ".join(alternatives) or "none - generate slots first")],
                "warnings": ["The appointment is not moved. A SCHEDULE_CHANGED notification is queued and the "
                             "patient picks a new time themselves."]}

    def apply_reschedule_request(self, actor, appointment_id, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        with self._database.transaction():
            appointment = self._own_appointment(doctor, appointment_id, for_update=True)
            self._check_proposal(appointment, now)
            self._notifications.queue(appointment.appointment_id, appointment.patient.user_id,
                                      NotificationType.SCHEDULE_CHANGED)
            self._audit.record(actor.user_id, "RESCHEDULE_REQUESTED", "appointment", appointment.appointment_id)
        return appointment

    # ---------- pre-visit brief ----------
    def pre_visit_brief(self, actor, appointment_id, now=None):
        doctor = self.doctor_for(actor)
        now = now or utcnow()
        appointment = self._own_appointment(doctor, appointment_id)
        zone = doctor.clinic.timezone
        history = [item for item in self._appointments.find_for_patient_and_doctor(appointment.patient_id,
                                                                                   doctor.doctor_id)
                   if item.appointment_id != appointment.appointment_id]
        past = [item for item in history if item.slot.starts_at < now]
        counts = {status.value: sum(1 for item in past if item.status == status) for status in AppointmentStatus}
        completed = [item for item in past if item.status == AppointmentStatus.COMPLETED]
        flags = []
        if counts["NO_SHOW"]:
            flags.append(f"{counts['NO_SHOW']} previous no-show(s) with you")
        if appointment.reschedule_count:
            flags.append(f"This booking was rescheduled {appointment.reschedule_count} time(s)")
        others = self._appointments.find_all_by(patient_id=appointment.patient_id, status=AppointmentStatus.BOOKED)
        if any(item.appointment_id != appointment.appointment_id
               and item.slot.starts_at < appointment.slot.ends_at and appointment.slot.starts_at < item.slot.ends_at
               for item in others):
            flags.append("Overlapping booking with another doctor (details hidden)")
        with self._database.transaction():  # reading a patient's history is a PHI access: audited
            self._audit.record(actor.user_id, "PATIENT_HISTORY_VIEWED", "appointment", appointment.appointment_id)
        return {"appointment_id": appointment.appointment_id, "patient_name": appointment.patient.full_name,
                "start": f"{to_local(appointment.slot.starts_at, zone):%A %d %B %Y, %H:%M}",
                "status": appointment.status.value, "past_counts": counts,
                "last_visit": (f"{to_local(completed[-1].slot.starts_at, zone):%d %B %Y}" if completed else None),
                "flags": flags}

    # ---------- internal protocol lookup (RAG over the clinic's published documents) ----------
    def protocol_lookup(self, actor, question, now=None):
        doctor = self.doctor_for(actor)
        question = (question or "").strip()
        if not question:
            return None
        if len(question) > MAX_QUESTION_CHARS:
            raise ValidationException(f"Questions can have at most {MAX_QUESTION_CHARS} characters.")
        min_score = self._config.get("RAG_MIN_SCORE", 0.14)
        knowledge = KnowledgeGovernanceService(self._database, self._config)
        with self._database.transaction():
            results = knowledge.retrieve(doctor.clinic_id, question, top_k=LOOKUP_TOP_K, min_score=0.0,
                                         now=now or utcnow())
        passages = [{"source": document.citation_label(), "score": round(score, 3), "text": chunk.content,
                     "verified": score >= min_score} for score, chunk, document in results if score > 0]
        return {"question": question, "min_score": min_score, "passages": passages,
                "verified": any(passage["verified"] for passage in passages)}
