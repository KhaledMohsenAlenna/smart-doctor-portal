"""BookingService: patient side of the schedule.

UC-07 search doctors, UC-09 view free slots, UC-10 book, UC-11 view my appointments,
UC-12 cancel, UC-13 reschedule. Clinic rules come from booking_policies:
cancel window, max reschedules, max active appointments per patient, booking horizon.
Booking locks the slot row, so two patients can never book the same slot
(plus the partial unique index uq_appointments_active_slot in the database).
"""
from datetime import timedelta

from ..daos.appointment_dao import AppointmentDAO
from ..daos.booking_policy_dao import BookingPolicyDAO
from ..daos.clinic_dao import ClinicDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.patient_dao import PatientDAO
from ..daos.slot_dao import SlotDAO
from ..daos.specialty_dao import SpecialtyDAO
from ..daos.user_dao import UserDAO
from ..models import Appointment, AppointmentStatus, NotificationType, Role, utcnow
from ..models.base import to_local
from ..models.exceptions import (ConflictException, ForbiddenException, NotFoundException,
                                 PolicyViolationException, SlotUnavailableException, ValidationException)
from .audit_service import AuditService
from .notification_service import NotificationService

MAX_SLOTS_SHOWN = 200
MAX_REASON_LENGTH = 255


def _overlaps(first, second):
    """Two slots overlap when each starts before the other ends (any doctor, any slot length)."""
    return first.starts_at < second.ends_at and second.starts_at < first.ends_at


class BookingService:
    def __init__(self, database, config=None):
        self._database = database
        self._config = config or {}
        self._require_verified_email = self._config.get("REQUIRE_EMAIL_VERIFICATION", True)
        self._doctors = DoctorDAO(database)
        self._clinics = ClinicDAO(database)
        self._specialties = SpecialtyDAO(database)
        self._slots = SlotDAO(database)
        self._appointments = AppointmentDAO(database)
        self._patients = PatientDAO(database)
        self._users = UserDAO(database)
        self._policies = BookingPolicyDAO(database)
        self._notifications = NotificationService(database, self._config)
        self._audit = AuditService(database)
        from .schedule_conflict_service import ScheduleConflictService

        self._conflicts = ScheduleConflictService(database, self._config)

    # ---------- helpers ----------
    def patient_for(self, actor):
        if actor is None or actor.role != Role.PATIENT:
            raise ForbiddenException("Only patients can book appointments.")
        patient = self._patients.find_by_user_id(actor.user_id)
        if patient is None:
            raise ForbiddenException("This account has no patient profile.")
        return patient

    def _discoverable_doctor(self, doctor_id):
        doctor = self._doctors.find_by_id(doctor_id)
        if doctor is None or not doctor.is_discoverable():
            raise NotFoundException("Doctor not found.")
        return doctor

    def _own_appointment(self, patient, appointment_id, for_update=False):
        finder = self._appointments.find_by_id_for_update if for_update else self._appointments.find_by_id
        appointment = finder(appointment_id)
        # Another patient's appointment looks the same as a missing one (no information leak).
        if appointment is None or appointment.patient_id != patient.patient_id:
            raise NotFoundException("Appointment not found.")
        return appointment

    @staticmethod
    def slot_view(slot, zone):
        local = to_local(slot.starts_at, zone)
        return {"slot_id": slot.slot_id, "date": local.date().isoformat(), "time": local.strftime("%H:%M"),
                "day": local.strftime("%d"), "month": local.strftime("%b"),
                "label": local.strftime("%a %d %b %Y, %H:%M"), "starts_at_utc": slot.starts_at.isoformat() + "Z"}

    @staticmethod
    def doctor_view(doctor):
        return {"doctor_id": doctor.doctor_id, "full_name": doctor.full_name, "bio": doctor.bio,
                "specialty": doctor.specialty.name if doctor.specialty else None,
                "clinic": doctor.clinic.name if doctor.clinic else None,
                "clinic_id": doctor.clinic_id, "timezone": doctor.clinic.timezone if doctor.clinic else "UTC"}

    def appointment_view(self, appointment, now):
        slot = appointment.slot
        doctor = slot.doctor
        zone = doctor.clinic.timezone
        policy = self._policies.get_or_default(doctor.clinic_id)
        is_booked = appointment.status == AppointmentStatus.BOOKED
        in_future = slot.starts_at > now
        clinic_changed = is_booked and in_future and self._conflicts.has_open_conflict(appointment.appointment_id)
        inside_window = is_booked and in_future and (clinic_changed or policy.is_cancellation_allowed(slot.starts_at, now))
        view = {
            "appointment_id": appointment.appointment_id,
            "status": appointment.status.value,
            "doctor": doctor.full_name,
            "doctor_id": doctor.doctor_id,
            "specialty": doctor.specialty.name if doctor.specialty else None,
            "clinic": doctor.clinic.name,
            "timezone": zone,
            "reschedule_count": appointment.reschedule_count,
            "upcoming": is_booked and in_future,
            "can_cancel": inside_window,
            "can_reschedule": inside_window and (clinic_changed or policy.can_reschedule(appointment.reschedule_count)),
            "action_needed": clinic_changed,
            "cancel_window_hours": policy.cancel_window_hours,
        }
        view.update({key: value for key, value in self.slot_view(slot, zone).items() if key != "slot_id"})
        return view

    # ---------- UC-07 search ----------
    def search_filters(self):
        return {"clinics": [c for c in self._clinics.find_all() if c.is_active],
                "specialties": self._specialties.find_all()}

    def search_doctors(self, clinic_id=None, specialty_id=None, name=None, now=None):
        now = now or utcnow()
        name = (name or "").strip()[:80] or None
        results = []
        for doctor in self._doctors.search_discoverable(clinic_id or None, specialty_id or None, name):
            view = self.doctor_view(doctor)
            next_slot = self._slots.find_open_by_doctor(doctor.doctor_id, now, limit=1)
            view["next_slot"] = self.slot_view(next_slot[0], view["timezone"]) if next_slot else None
            results.append(view)
        return results

    # ---------- UC-09 free slots ----------
    def available_slots(self, doctor_id, now=None, exclude_slot_id=None):
        now = now or utcnow()
        doctor = self._discoverable_doctor(doctor_id)
        horizon = self._policies.get_or_default(doctor.clinic_id).booking_horizon_days
        slots = self._slots.find_open_by_doctor(doctor.doctor_id, now, limit=MAX_SLOTS_SHOWN,
                                                to_utc=now + timedelta(days=horizon))
        days = {}
        for slot in slots:
            if slot.slot_id == exclude_slot_id:
                continue
            view = self.slot_view(slot, doctor.clinic.timezone)
            day = days.setdefault(view["date"], {"date": view["date"], "label": view["label"].rsplit(",", 1)[0],
                                                 "slots": []})
            day["slots"].append(view)
        return {"doctor": self.doctor_view(doctor), "horizon_days": horizon, "days": list(days.values())}

    def slot_details(self, slot_id, now=None):
        now = now or utcnow()
        slot = self._slots.find_by_id(slot_id)
        if slot is None or not slot.is_open() or slot.starts_at <= now or not slot.doctor.is_discoverable():
            raise SlotUnavailableException()
        return {"doctor": self.doctor_view(slot.doctor), "slot": self.slot_view(slot, slot.doctor.clinic.timezone)}

    # ---------- UC-10 book ----------
    def book(self, actor, slot_id, now=None):
        patient = self.patient_for(actor)
        now = now or utcnow()
        with self._database.transaction():
            user = self._users.find_by_id(actor.user_id)
            if user is None or (self._require_verified_email and user.email_verified_at is None):
                raise ForbiddenException("Confirm your e-mail before booking: open the link we sent you, or use "
                                         "'Send the link again'.")
            # one booking at a time per patient, otherwise parallel requests all pass the limit below
            self._patients.find_by_id_for_update(patient.patient_id)
            slot = self._lock_bookable_slot(slot_id, now)
            policy = self._policies.get_or_default(slot.doctor.clinic_id)
            active = self._appointments.find_all_by(patient_id=patient.patient_id, status=AppointmentStatus.BOOKED)
            upcoming = [item for item in active if item.slot.starts_at > now]
            if len(upcoming) >= policy.max_active_per_patient:
                raise PolicyViolationException(
                    f"You already have {len(upcoming)} upcoming appointments; the clinic allows "
                    f"{policy.max_active_per_patient}. Cancel one first.")
            if any(_overlaps(item.slot, slot) for item in upcoming):
                raise ConflictException("You already have another appointment at this time.")
            slot.reserve()
            appointment = self._appointments.save(Appointment(
                patient_id=patient.patient_id, slot_id=slot.slot_id, status=AppointmentStatus.BOOKED,
                reschedule_count=0, created_at=now))
            self._notifications.queue(appointment.appointment_id, actor.user_id, NotificationType.BOOKED)
            self._audit.record(actor.user_id, "APPOINTMENT_BOOKED", "appointment", appointment.appointment_id)
        return self.appointment_view(appointment, now)

    def _lock_bookable_slot(self, slot_id, now):
        return self._check_bookable(self._slots.find_by_id_for_update(slot_id), now)

    def _check_bookable(self, slot, now):
        if slot is None or not slot.is_open() or slot.starts_at <= now or not slot.doctor.is_discoverable():
            raise SlotUnavailableException()
        horizon = self._policies.get_or_default(slot.doctor.clinic_id).booking_horizon_days
        if slot.starts_at > now + timedelta(days=horizon):
            raise PolicyViolationException(f"Appointments can be booked at most {horizon} days ahead.")
        return slot

    # ---------- UC-11 my appointments ----------
    def my_appointments(self, actor, now=None):
        patient = self.patient_for(actor)
        now = now or utcnow()
        views = [self.appointment_view(item, now) for item in self._appointments.find_by_patient(patient.patient_id)]
        upcoming = [view for view in views if view["upcoming"]]
        past = [view for view in views if not view["upcoming"]]
        past.reverse()  # newest first
        return {"upcoming": upcoming, "past": past}

    def get_appointment(self, actor, appointment_id, now=None):
        return self.appointment_view(self._own_appointment(self.patient_for(actor), appointment_id), now or utcnow())

    # ---------- UC-12 cancel ----------
    def cancel(self, actor, appointment_id, reason=None, now=None):
        patient = self.patient_for(actor)
        now = now or utcnow()
        reason = (reason or "").strip()[:MAX_REASON_LENGTH] or None
        with self._database.transaction():
            appointment = self._own_appointment(patient, appointment_id, for_update=True)
            self._check_change_allowed(appointment, now, "cancelled")
            self._slots.lock_for_update([appointment.slot_id])
            appointment.cancel("PATIENT", reason, now)
            appointment.slot.release()
            if self._conflicts.on_released(appointment, "PATIENT_CANCELLED", actor.user_id, now):
                appointment.slot.block()  # the doctor is not available then: never reopen it for booking
            self._notifications.queue(appointment.appointment_id, actor.user_id, NotificationType.CANCELLED)
            self._audit.record(actor.user_id, "APPOINTMENT_CANCELLED", "appointment", appointment.appointment_id)
        return self.appointment_view(appointment, now)

    def _check_change_allowed(self, appointment, now, verb):
        if appointment.status != AppointmentStatus.BOOKED:
            raise ConflictException(f"Only a booked appointment can be {verb}.")
        if appointment.slot.starts_at <= now:
            raise ConflictException(f"A past appointment cannot be {verb}.")
        policy = self._policies.get_or_default(appointment.slot.doctor.clinic_id)
        if self._conflicts.has_open_conflict(appointment.appointment_id):
            return policy  # the clinic changed the schedule: the patient may always move or cancel
        if not policy.is_cancellation_allowed(appointment.slot.starts_at, now):
            raise PolicyViolationException(
                f"Appointments can be {verb} online up to {policy.cancel_window_hours} hours before the start. "
                "Please call the clinic.")
        return policy

    # ---------- UC-13 reschedule ----------
    def reschedule(self, actor, appointment_id, new_slot_id, now=None):
        patient = self.patient_for(actor)
        now = now or utcnow()
        try:
            new_slot_id = int(new_slot_id)
        except (TypeError, ValueError):
            raise ValidationException("Choose the new time.")
        with self._database.transaction():
            self._patients.find_by_id_for_update(patient.patient_id)  # lock order: patient, appointment, slots
            old = self._own_appointment(patient, appointment_id, for_update=True)
            policy = self._check_change_allowed(old, now, "rescheduled")
            clinic_changed = self._conflicts.has_open_conflict(old.appointment_id)
            if not clinic_changed and not policy.can_reschedule(old.reschedule_count):
                raise PolicyViolationException(
                    f"This appointment was already rescheduled {old.reschedule_count} times "
                    f"(limit {policy.max_reschedules}).")
            locked = self._slots.lock_for_update([old.slot_id, new_slot_id])
            new_slot = self._check_bookable(locked.get(new_slot_id), now)
            if new_slot.doctor_id != old.slot.doctor_id:
                raise ValidationException("A reschedule must keep the same doctor. Book a new appointment instead.")
            others = self._appointments.find_all_by(patient_id=patient.patient_id, status=AppointmentStatus.BOOKED)
            if any(item is not old and item.slot.starts_at > now and _overlaps(item.slot, new_slot) for item in others):
                raise ConflictException("You already have another appointment at this time.")
            # one transaction: the old time is freed and the new one taken together, or nothing changes
            old.cancel("PATIENT", "RESCHEDULED", now)
            old.slot.release()
            if self._conflicts.on_released(old, "PATIENT_RESCHEDULED", actor.user_id, now):
                old.slot.block()
            new_slot.reserve()
            new = self._appointments.save(Appointment(
                patient_id=patient.patient_id, slot_id=new_slot.slot_id, status=AppointmentStatus.BOOKED,
                rescheduled_from_id=old.appointment_id,
                # a move forced by the clinic does not use up one of the patient's reschedules
                reschedule_count=old.reschedule_count + (0 if clinic_changed else 1), created_at=now))
            self._notifications.queue(new.appointment_id, actor.user_id, NotificationType.RESCHEDULED)
            self._audit.record(actor.user_id, "APPOINTMENT_RESCHEDULED", "appointment", new.appointment_id)
        return self.appointment_view(new, now)
