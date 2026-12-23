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
from ..models import Appointment, AppointmentStatus, BookingChannel, Dependent, NotificationType, Role, utcnow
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
        from .waitlist_service import WaitlistService

        self._waitlist = WaitlistService(database, self._config)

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
            "for": appointment.dependent.full_name if appointment.dependent else None,
            "visitor": appointment.visitor_name,
            "booking_channel": appointment.booking_channel.value if appointment.booking_channel else "ONLINE",
            "checked_in": appointment.checked_in_at is not None,
        }
        view.update({key: value for key, value in self.slot_view(slot, zone).items() if key != "slot_id"})
        return view

    # ---------- UC-07 search ----------
    def search_filters(self):
        return {"clinics": [c for c in self._clinics.find_all() if c.is_active],
                "specialties": self._specialties.find_all()}

    def search_doctors(self, clinic_id=None, specialty_id=None, name=None, now=None, insurer_id=None):
        from .insurance_service import InsuranceService

        now = now or utcnow()
        name = (name or "").strip()[:80] or None
        insurance = InsuranceService(self._database)
        results = []
        for doctor in self._doctors.search_discoverable(clinic_id or None, specialty_id or None, name):
            if insurer_id and not insurance.accepts(doctor, insurer_id):
                continue
            view = self.doctor_view(doctor)
            next_slot = self._slots.find_open_by_doctor(doctor.doctor_id, now, limit=1)
            view["next_slot"] = self.slot_view(next_slot[0], view["timezone"]) if next_slot else None
            results.append(view)
        return results

    # ---------- UC-09 free slots ----------
    def available_slots(self, doctor_id, now=None, exclude_slot_id=None, held_for=None):
        """held_for: slot ids offered to this patient from the waitlist (shown although held)."""
        now = now or utcnow()
        doctor = self._discoverable_doctor(doctor_id)
        horizon = self._policies.get_or_default(doctor.clinic_id).booking_horizon_days
        slots = self._slots.find_open_by_doctor(doctor.doctor_id, now, limit=MAX_SLOTS_SHOWN,
                                                to_utc=now + timedelta(days=horizon))
        held = self._waitlist.held_slot_ids([slot.slot_id for slot in slots], now) - set(held_for or ())
        days = {}
        for slot in slots:
            if slot.slot_id == exclude_slot_id or slot.slot_id in held:
                continue
            view = self.slot_view(slot, doctor.clinic.timezone)
            day = days.setdefault(view["date"], {"date": view["date"], "label": view["label"].rsplit(",", 1)[0],
                                                 "slots": []})
            day["slots"].append(view)
        return {"doctor": self.doctor_view(doctor), "horizon_days": horizon, "days": list(days.values())}

    def slot_details(self, slot_id, now=None, patient_id=None):
        now = now or utcnow()
        slot = self._slots.find_by_id(slot_id)
        if slot is None or not slot.is_open() or slot.starts_at <= now or not slot.doctor.is_discoverable():
            raise SlotUnavailableException()
        self._waitlist.check_slot_free_for(slot.slot_id, patient_id, now)
        return {"doctor": self.doctor_view(slot.doctor), "slot": self.slot_view(slot, slot.doctor.clinic.timezone)}

    # ---------- UC-10 book ----------
    def dependent_of(self, patient, dependent_id):
        """The patient's family member the visit is for, or None for the patient themself."""
        if dependent_id in (None, "", 0, "0"):
            return None
        try:
            dependent = self._database.session.get(Dependent, int(dependent_id))
        except (TypeError, ValueError):
            dependent = None
        if dependent is None or not dependent.is_active or dependent.guardian_patient_id != patient.patient_id:
            raise NotFoundException("Family member not found.")
        return dependent

    def book(self, actor, slot_id, now=None, dependent_id=None):
        patient = self.patient_for(actor)
        return self.book_as(patient, actor.user_id, slot_id, now=now, dependent_id=dependent_id)

    def book_as(self, patient, booker_user_id, slot_id, now=None, dependent_id=None, channel=BookingChannel.ONLINE,
                staff=False):
        """Books slot_id for the patient (or their family member). staff=True: a receptionist books by phone or for
        a walk-in, so the patient's e-mail does not need to be verified first."""
        now = now or utcnow()
        with self._database.transaction():
            if not staff:
                user = self._users.find_by_id(booker_user_id)
                if user is None or (self._require_verified_email and not user.contact_verified):
                    raise ForbiddenException("Confirm your e-mail or mobile number before booking: open the link we "
                                             "sent you, or enter the code sent to your mobile.")
            # one booking at a time per patient, otherwise parallel requests all pass the limit below
            self._patients.find_by_id_for_update(patient.patient_id)
            dependent = self.dependent_of(patient, dependent_id)
            person = dependent.dependent_id if dependent else None
            slot = self._lock_bookable_slot(slot_id, now)
            self._waitlist.check_slot_free_for(slot.slot_id, patient.patient_id, now)
            policy = self._policies.get_or_default(slot.doctor.clinic_id)
            active = self._appointments.find_all_by(patient_id=patient.patient_id, status=AppointmentStatus.BOOKED)
            # limits and overlaps count per person: a parent may hold their own and their child's appointments
            upcoming = [item for item in active if item.slot.starts_at > now and item.dependent_id == person]
            who = f"{dependent.full_name} already has" if dependent else "You already have"
            if len(upcoming) >= policy.max_active_per_patient:
                raise PolicyViolationException(
                    f"{who} {len(upcoming)} upcoming appointments; the clinic allows "
                    f"{policy.max_active_per_patient}. Cancel one first.")
            if any(_overlaps(item.slot, slot) for item in upcoming):
                raise ConflictException(f"{who} another appointment at this time.")
            slot.reserve()
            appointment = self._appointments.save(Appointment(
                patient_id=patient.patient_id, slot_id=slot.slot_id, status=AppointmentStatus.BOOKED,
                reschedule_count=0, created_at=now, dependent_id=person, booking_channel=channel,
                booked_by_user_id=booker_user_id if staff else None))
            self._waitlist.on_booked(patient.patient_id, person, slot, now, booker_user_id)
            self._notifications.queue(appointment.appointment_id, patient.user_id, NotificationType.BOOKED)
            self._audit.record(booker_user_id, "APPOINTMENT_BOOKED_BY_STAFF" if staff else "APPOINTMENT_BOOKED",
                               "appointment", appointment.appointment_id)
        return self.appointment_view(appointment, now)

    def _session_flush(self):
        self._database.session.flush()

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
            else:
                self._waitlist.offer_slot(appointment.slot, now, actor.user_id)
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
            if any(item is not old and item.dependent_id == old.dependent_id and item.slot.starts_at > now
                   and _overlaps(item.slot, new_slot) for item in others):
                raise ConflictException("You already have another appointment at this time.")
            # one transaction: the old time is freed and the new one taken together, or nothing changes
            old.cancel("PATIENT", "RESCHEDULED", now)
            old.slot.release()
            if self._conflicts.on_released(old, "PATIENT_RESCHEDULED", actor.user_id, now):
                old.slot.block()
            self._waitlist.check_slot_free_for(new_slot.slot_id, patient.patient_id, now)
            new_slot.reserve()
            new = self._appointments.save(Appointment(
                patient_id=patient.patient_id, slot_id=new_slot.slot_id, status=AppointmentStatus.BOOKED,
                rescheduled_from_id=old.appointment_id, dependent_id=old.dependent_id,
                booking_channel=old.booking_channel,
                # a move forced by the clinic does not use up one of the patient's reschedules
                reschedule_count=old.reschedule_count + (0 if clinic_changed else 1), created_at=now))
            self._waitlist.on_booked(patient.patient_id, old.dependent_id, new_slot, now, actor.user_id)
            if old.slot.status.value == "OPEN":
                self._session_flush()
                self._waitlist.offer_slot(old.slot, now, actor.user_id)
            self._notifications.queue(new.appointment_id, actor.user_id, NotificationType.RESCHEDULED)
            self._audit.record(actor.user_id, "APPOINTMENT_RESCHEDULED", "appointment", new.appointment_id)
        return self.appointment_view(new, now)
