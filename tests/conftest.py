"""Shared fixtures: the real app on an in-memory SQLite database with a small data set."""
from datetime import timedelta

import pytest

from backend.adapters import provider_health
from backend.app import create_app
from backend.daos.base_dao import BaseDAO
from backend.models import (AccountStatus, Appointment, AppointmentStatus, AvailabilitySlot, Clinic, ClinicAdmin, Doctor, Patient,
                            Role, SlotStatus, Specialty, User, utcnow)

API_HEADERS = {"X-Requested-With": "fetch"}  # anti-CSRF header required on /api/ writes


@pytest.fixture(autouse=True)
def _fresh_provider_health():
    """A provider suspended after a 401 in one test must not be skipped in the next one."""
    provider_health.reset()
    yield
    provider_health.reset()


@pytest.fixture
def app():
    app = create_app("testing", {"DATABASE_URL": "sqlite:///:memory:", "GEMINI_API_KEY": None})
    yield app
    app.extensions["database"].dispose()


@pytest.fixture
def database(app):
    return app.extensions["database"]


def _save(database, entity):
    return BaseDAO(database, type(entity)).save(entity)


def _user(database, email, role):
    return _save(database, User(email=email, password_hash=User.hash_password("test-password-1"), role=role,
                                status=AccountStatus.ACTIVE, failed_logins=0,
                                email_verified_at=utcnow()))


@pytest.fixture
def data(app, database):
    """Two clinics, an admin of clinic A, two doctors in clinic A, a patient and three appointments."""
    with app.app_context(), database.transaction():
        clinic_a = _save(database, Clinic(name="Clinic A", timezone="Africa/Cairo", is_active=True))
        clinic_b = _save(database, Clinic(name="Clinic B", timezone="Europe/London", is_active=True))
        cardio = _save(database, Specialty(name="Cardiology"))
        admin = _user(database, "admin@test.local", Role.CLINIC_ADMIN)
        _save(database, ClinicAdmin(user_id=admin.user_id, clinic_id=clinic_a.clinic_id))
        doc_user = _user(database, "doc1@test.local", Role.DOCTOR)
        doctor = _save(database, Doctor(user_id=doc_user.user_id, clinic_id=clinic_a.clinic_id,
                                        specialty_id=cardio.specialty_id, full_name="Doctor One", is_active=True))
        other_user = _user(database, "doc2@test.local", Role.DOCTOR)
        other = _save(database, Doctor(user_id=other_user.user_id, clinic_id=clinic_a.clinic_id,
                                       specialty_id=cardio.specialty_id, full_name="Doctor Two", is_active=True))
        pat_user = _user(database, "patient@test.local", Role.PATIENT)
        patient = _save(database, Patient(user_id=pat_user.user_id, full_name="Pat Ient"))

        now = utcnow()

        def booked(doc, start):
            slot = _save(database, AvailabilitySlot(doctor_id=doc.doctor_id, starts_at=start,
                                                    ends_at=start + timedelta(minutes=30),
                                                    status=SlotStatus.BOOKED, version=1))
            return _save(database, Appointment(patient_id=patient.patient_id, slot_id=slot.slot_id,
                                               status=AppointmentStatus.BOOKED, reschedule_count=0,
                                               created_at=now))

        result = {
            "clinic_a": clinic_a.clinic_id, "clinic_b": clinic_b.clinic_id, "specialty": cardio.specialty_id,
            "admin": (admin.user_id, Role.CLINIC_ADMIN, clinic_a.clinic_id),
            "doctor_user": (doc_user.user_id, Role.DOCTOR, clinic_a.clinic_id),
            "patient_user": (pat_user.user_id, Role.PATIENT, clinic_a.clinic_id),
            "doctor": doctor.doctor_id,
            "past_appt": booked(doctor, now - timedelta(hours=1)).appointment_id,
            "future_appt": booked(doctor, now + timedelta(hours=3)).appointment_id,
            "other_appt": booked(other, now - timedelta(hours=1)).appointment_id,
        }
    return result


@pytest.fixture
def login(app):
    """login((user_id, role, clinic_id)) -> test client with that user in the session."""
    def _login(identity):
        user_id, role, clinic_id = identity
        client = app.test_client()
        with client.session_transaction() as session:
            session["actor_id"] = user_id
            session["role"] = role.value
            session["clinic_id"] = clinic_id
            session["csrf_token"] = CSRF_TOKEN
        return client
    return _login


CSRF_TOKEN = "test-csrf-token"
