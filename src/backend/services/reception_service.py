"""ReceptionService: the receptionist console (role SUPPORT, scoped to the receptionist's clinic).

- today's queue: every appointment of the clinic on a local day, with check-in, no-show risk and conflicts
- patient lookup: patients the clinic already saw (by name, phone or e-mail), or an exact phone / e-mail match
- phone / walk-in registration: creates the patient's account without a usable password; with a real e-mail the
  patient gets a link to set their password, so the account becomes theirs
- booking on behalf of a patient (or their family member) through the confirmation gate
- check-in on arrival
Every write is audited with the receptionist as the actor.
"""
import re
import secrets
from datetime import datetime, time, timedelta

from sqlalchemy import or_, select

from ..daos.appointment_dao import AppointmentDAO
from ..daos.base_dao import BaseDAO
from ..daos.slot_dao import SlotDAO
from ..models import (AccountStatus, Appointment, AppointmentStatus, BookingChannel, ConsentMethod, Doctor, Patient,
                      Role, SupportStaff, User, utcnow)
from ..models.base import local_to_utc, to_local
from ..models.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .booking_service import BookingService
from .family_service import FamilyService
from .no_show import risk_for
from .phone import normalize_phone as to_e164
from .privacy_service import PrivacyService
from .validation import parse_iso_date, required_text

NO_EMAIL_DOMAIN = "patients.invalid"  # RFC 2606: never deliverable; notification_service skips it
PHONE = re.compile(r"^\+?[0-9]{8,15}$")
MAX_RESULTS = 20


def normalize_phone(value):
    """E.164 when the input is a valid mobile (services/phone.py), else the cleaned digits (searches still work)."""
    e164 = to_e164(value)
    if e164:
        return e164
    digits = re.sub(r"[\s\-()]", "", value or "")
    return digits.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))


def has_real_email(email):
    return bool(email) and not email.endswith("@" + NO_EMAIL_DOMAIN)


class ReceptionService:
    def __init__(self, database, config=None):
        self._database = database
        self._config = config or {}
        self._appointments = AppointmentDAO(database)
        self._slots = SlotDAO(database)
        self._staff = BaseDAO(database, SupportStaff)
        self._audit = AuditService(database)
        self._booking = BookingService(database, self._config)

    @property
    def _session(self):
        return self._database.session

    # ---------- scope ----------
    def clinic_id(self, actor):
        if actor is None or actor.role != Role.SUPPORT:
            raise ForbiddenException("The reception console is for reception staff.")
        staff = self._staff.find_one_by(user_id=actor.user_id)
        if staff is None:
            raise ForbiddenException("This account is not linked to a clinic. Ask the clinic admin.")
        return staff.clinic_id

    def doctors(self, actor):
        clinic_id = self.clinic_id(actor)
        return self._session.execute(select(Doctor).where(Doctor.clinic_id == clinic_id, Doctor.is_active.is_(True))
                                     .order_by(Doctor.full_name)).unique().scalars().all()

    def _clinic_doctor(self, actor, doctor_id):
        clinic_id = self.clinic_id(actor)
        doctor = self._session.get(Doctor, doctor_id) if doctor_id else None
        if doctor is None or doctor.clinic_id != clinic_id:
            raise NotFoundException("Doctor not found.")
        return doctor

    def _clinic_appointment(self, actor, appointment_id, for_update=False):
        clinic_id = self.clinic_id(actor)
        finder = self._appointments.find_by_id_for_update if for_update else self._appointments.find_by_id
        appointment = finder(appointment_id)
        if appointment is None or appointment.slot.doctor.clinic_id != clinic_id:
            raise NotFoundException("Appointment not found.")
        return appointment

    # ---------- today's queue ----------
    def day_queue(self, actor, day_text=None, now=None):
        from .schedule_conflict_service import ScheduleConflictService

        clinic_id = self.clinic_id(actor)
        now = now or utcnow()
        doctors = self.doctors(actor)
        zone = doctors[0].clinic.timezone if doctors else "UTC"
        day = parse_iso_date(day_text) if day_text else to_local(now, zone).date()
        start = local_to_utc(datetime.combine(day, time(0)), zone)
        end = local_to_utc(datetime.combine(day + timedelta(days=1), time(0)), zone)
        rows = [row for row in self._appointments.find_for_clinic_between(clinic_id, start, end)
                if row.status != AppointmentStatus.CANCELLED]
        risks = risk_for(self._database, [row.patient_id for row in rows], now)
        conflicts = ScheduleConflictService(self._database, self._config)
        items = []
        for row in rows:
            booked = row.status == AppointmentStatus.BOOKED
            items.append({
                "appointment_id": row.appointment_id,
                "time": to_local(row.slot.starts_at, zone).strftime("%H:%M"),
                "doctor": row.slot.doctor.full_name,
                "visitor": row.visitor_name,
                "guardian": row.patient.full_name if row.dependent_id else None,
                "phone": row.patient.phone,
                "status": row.status.value,
                "channel": row.booking_channel.value if row.booking_channel else "ONLINE",
                "checked_in": row.checked_in_at is not None,
                "checked_in_at": to_local(row.checked_in_at, zone).strftime("%H:%M") if row.checked_in_at else None,
                "can_check_in": booked and row.checked_in_at is None and day == to_local(now, zone).date(),
                "risk": risks.get(row.patient_id, {}),
                "conflict": booked and conflicts.has_open_conflict(row.appointment_id),
            })
        waiting = sum(1 for item in items if item["checked_in"] and item["status"] == "BOOKED")
        return {"date": day.isoformat(), "previous_date": (day - timedelta(days=1)).isoformat(),
                "next_date": (day + timedelta(days=1)).isoformat(), "timezone": zone, "items": items,
                "counts": {"total": len(items), "checked_in": waiting,
                           "expected": sum(1 for item in items if item["can_check_in"])}}

    def check_in(self, actor, appointment_id, now=None):
        now = now or utcnow()
        with self._database.transaction():
            appointment = self._clinic_appointment(actor, appointment_id, for_update=True)
            zone = appointment.slot.doctor.clinic.timezone
            if to_local(appointment.slot.starts_at, zone).date() != to_local(now, zone).date():
                raise ConflictException("Patients can be checked in on the day of their appointment only.")
            appointment.check_in(now)
            self._audit.record(actor.user_id, "PATIENT_CHECKED_IN", "appointment", appointment.appointment_id)
        return appointment

    # ---------- patients ----------
    @staticmethod
    def patient_view(patient, user=None):
        email = user.email if user is not None else None
        return {"patient_id": patient.patient_id, "full_name": patient.full_name, "phone": patient.phone,
                "email": email if has_real_email(email) else None}

    def find_patients(self, actor, query):
        clinic_id = self.clinic_id(actor)
        query = (query or "").strip()[:80]
        if len(query) < 3:
            return []
        phone = normalize_phone(query)
        exact = []
        if PHONE.match(phone):
            exact = self._session.execute(select(Patient, User).join(User, Patient.user_id == User.user_id)
                                          .where(or_(Patient.phone == phone, User.phone_e164 == phone))).all()
        elif "@" in query:
            exact = self._session.execute(select(Patient, User).join(User, Patient.user_id == User.user_id)
                                          .where(User.email == User.normalize_email(query))).all()
        # name / partial matches only among the clinic's own patients: no browsing other clinics' patients
        known = self._appointments.patient_ids_for_clinic(clinic_id)
        partial = []
        if known:
            like = f"%{query.lower()}%"
            partial = self._session.execute(
                select(Patient, User).join(User, Patient.user_id == User.user_id)
                .where(Patient.patient_id.in_(known),
                       or_(Patient.full_name.ilike(like), Patient.phone.like(f"%{phone}%") if phone else False))
                .order_by(Patient.full_name).limit(MAX_RESULTS)).all()
        seen, result = set(), []
        for patient, user in list(exact) + list(partial):
            if patient.patient_id not in seen and user.status == AccountStatus.ACTIVE:
                seen.add(patient.patient_id)
                result.append(self.patient_view(patient, user))
        return result[:MAX_RESULTS]

    def register_patient(self, actor, data, now=None):
        """Phone / walk-in patient. Returns (patient view, real e-mail or None)."""
        self.clinic_id(actor)
        now = now or utcnow()
        name = required_text(data, "full_name", 120)
        phone = to_e164(data.get("phone"))
        if not phone:
            raise ValidationException("Enter the patient's mobile number, e.g. 01001234567 or +201001234567.")
        email = User.normalize_email(data.get("email") or "")[:255]
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise ValidationException("Enter a valid e-mail address, or leave it empty.")
        if str(data.get("consent_verbal") or "").strip().lower() not in ("yes", "on", "true", "1"):
            raise ValidationException("Tell the patient how the clinic uses their data and tick the consent box "
                                      "once they agree.")
        with self._database.transaction():
            if self._session.execute(select(Patient).where(Patient.phone == phone)).first() or \
                    self._session.execute(select(User).where(User.phone_e164 == phone)).first():
                raise ConflictException("A patient with this mobile number already exists: search for them instead.")
            if email and self._session.execute(select(User).where(User.email == email)).first():
                raise ConflictException("This e-mail already has an account: search for the patient instead.")
            # no placeholder e-mail: the mobile is the identifier; the patient claims the record by signing in
            # with a code sent to it (or with the set-password link when an e-mail was given)
            user = User(email=email or None, phone_e164=phone,
                        password_hash="!" + secrets.token_hex(16),  # unusable until the patient sets a password
                        role=Role.PATIENT, status=AccountStatus.ACTIVE, failed_logins=0,
                        preferred_language="ar" if data.get("language") == "ar" else "en")
            self._session.add(user)
            self._session.flush()
            patient = Patient(user_id=user.user_id, full_name=name, phone=phone)
            self._session.add(patient)
            self._session.flush()
            PrivacyService(self._database, self._config).record_registration(
                user.user_id, {}, ConsentMethod.VERBAL_STAFF, recorded_by=actor.user_id)
            self._audit.record(actor.user_id, "PATIENT_REGISTERED_BY_STAFF", "patient", patient.patient_id)
        return self.patient_view(patient, user), (email or None)

    def _patient(self, patient_id):
        try:
            patient = self._session.get(Patient, int(patient_id))
        except (TypeError, ValueError):
            patient = None
        if patient is None:
            raise NotFoundException("Patient not found.")
        user = self._session.get(User, patient.user_id)
        if user is None or user.status != AccountStatus.ACTIVE:
            raise NotFoundException("Patient not found.")
        return patient, user

    def patient_card(self, actor, patient_id, now=None):
        clinic_id = self.clinic_id(actor)
        now = now or utcnow()
        patient, user = self._patient(patient_id)
        upcoming = [self._booking.appointment_view(item, now)
                    for item in self._appointments.find_by_patient(patient.patient_id)
                    if item.status == AppointmentStatus.BOOKED and item.slot.starts_at > now
                    and item.slot.doctor.clinic_id == clinic_id]
        return {"patient": self.patient_view(patient, user), "dependents": FamilyService(self._database).dependents(patient),
                "upcoming": upcoming, "risk": risk_for(self._database, [patient.patient_id], now)[patient.patient_id]}

    # ---------- booking on behalf ----------
    def open_slots(self, actor, doctor_id, day_text=None, now=None):
        doctor = self._clinic_doctor(actor, doctor_id)
        now = now or utcnow()
        zone = doctor.clinic.timezone
        day = parse_iso_date(day_text) if day_text else to_local(now, zone).date()
        start = max(now, local_to_utc(datetime.combine(day, time(0)), zone))
        end = local_to_utc(datetime.combine(day + timedelta(days=1), time(0)), zone)
        slots = [slot for slot in self._slots.find_for_doctor_between(doctor.doctor_id, start, end)
                 if slot.is_open() and slot.starts_at > now]
        held = self._booking._waitlist.held_slot_ids([slot.slot_id for slot in slots], now)
        return {"doctor": doctor, "date": day.isoformat(),
                "slots": [{"slot_id": slot.slot_id, "time": to_local(slot.starts_at, zone).strftime("%H:%M")}
                          for slot in slots if slot.slot_id not in held]}

    @staticmethod
    def parse_channel(value):
        try:
            channel = BookingChannel((value or "PHONE").upper())
        except ValueError:
            raise ValidationException("Choose phone or walk-in.")
        if channel == BookingChannel.ONLINE:
            raise ValidationException("Choose phone or walk-in.")
        return channel

    def preview_booking(self, actor, data, now=None):
        now = now or utcnow()
        patient, _ = self._patient(data.get("patient_id"))
        dependent = self._booking.dependent_of(patient, data.get("dependent_id"))
        try:
            slot_id = int(data.get("slot_id"))
        except (TypeError, ValueError):
            raise NotFoundException("Slot not found.")
        details = self._booking.slot_details(slot_id, now, patient_id=patient.patient_id)
        if details["doctor"]["clinic_id"] != self.clinic_id(actor):
            raise NotFoundException("Slot not found.")
        channel = self.parse_channel(data.get("channel"))
        return {"title": "Book an appointment for a patient",
                "summary": [f"Patient: {patient.full_name}" + (f" (for {dependent.full_name})" if dependent else ""),
                            f"Doctor: {details['doctor']['full_name']}",
                            f"Time: {details['slot']['label']} ({details['doctor']['timezone']})",
                            f"Booked by: {'phone' if channel == BookingChannel.PHONE else 'walk-in'}"],
                "warnings": ["Read the time back to the patient before you confirm. They get the confirmation "
                             "by e-mail / SMS when the clinic has their address."]}

    def book(self, actor, data, now=None):
        clinic_id = self.clinic_id(actor)
        patient, _ = self._patient(data.get("patient_id"))
        try:
            slot = self._slots.find_by_id(int(data.get("slot_id")))
        except (TypeError, ValueError):
            slot = None
        if slot is None or slot.doctor.clinic_id != clinic_id:
            raise NotFoundException("Slot not found.")
        return self._booking.book_as(patient, actor.user_id, slot.slot_id, now=now,
                                     dependent_id=data.get("dependent_id"),
                                     channel=self.parse_channel(data.get("channel")), staff=True)
