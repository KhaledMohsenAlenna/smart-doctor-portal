"""Shared fixtures: the real app on an in-memory SQLite database with a small data set."""
from datetime import timedelta

import pytest

import pg_support
from backend.adapters import provider_health
from backend.app import create_app
from backend.daos.base_dao import BaseDAO
from backend.models import (AccountStatus, Appointment, AppointmentStatus, AvailabilitySlot, Clinic, ClinicAdmin, Consent,
                            ConsentMethod, ConsentPurpose, Doctor, Patient, Role, SlotStatus, Specialty, User, utcnow)
from backend.services.privacy_service import PRIVACY_NOTICE_VERSION

API_HEADERS = {"X-Requested-With": "fetch"}  # anti-CSRF header required on /api/ writes


@pytest.fixture(autouse=True)
def _fresh_provider_health():
    """A provider suspended after a 401 in one test must not be skipped in the next one."""
    provider_health.reset()
    yield
    provider_health.reset()


@pytest.fixture(scope="session", autouse=True)
def _fast_password_hashing():
    """scrypt costs ~0.3 s per hash; fixtures hash the same few passwords hundreds of times. Tests only: the same
    plaintext reuses one real hash (verification still runs the real check_password_hash)."""
    import functools

    from backend.models import account

    original = account.generate_password_hash
    account.generate_password_hash = functools.lru_cache(maxsize=None)(original)
    yield
    account.generate_password_hash = original


@pytest.fixture(scope="session", autouse=True)
def _postgres_schema():
    """With TEST_POSTGRES_URL the suite runs on PostgreSQL + pgvector; the schema comes from the migrations."""
    if pg_support.PG_URL:
        pg_support.rebuild_schema()
    yield


def database_url():
    if pg_support.PG_URL:
        pg_support.truncate_all()
        return pg_support.PG_URL
    return "sqlite:///:memory:"


@pytest.fixture
def app():
    app = create_app("testing", {"DATABASE_URL": database_url(), "GEMINI_API_KEY": None})
    yield app
    app.extensions["database"].dispose()


@pytest.fixture
def database(app):
    return app.extensions["database"]


def _save(database, entity):
    return BaseDAO(database, type(entity)).save(entity)


def _user(database, email, role):
    user = _save(database, User(email=email, password_hash=User.hash_password("test-password-1"), role=role,
                                status=AccountStatus.ACTIVE, failed_logins=0,
                                email_verified_at=utcnow()))
    if role == Role.PATIENT:  # PDPL: patients in the fixtures accepted the current notice (and outside AI)
        for purpose in ConsentPurpose:
            _save(database, Consent(user_id=user.user_id, purpose=purpose, version=PRIVACY_NOTICE_VERSION,
                                    granted=True, method=ConsentMethod.WEB))
    return user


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
    from backend.services.account_service import SessionService

    def _login(identity):
        user_id, role, clinic_id = identity
        with app.app_context():
            session_id = SessionService(app.extensions["database"], app.config).start(user_id)
        client = app.test_client()
        with client.session_transaction() as session:
            session["actor_id"] = user_id
            session["role"] = role.value
            session["clinic_id"] = clinic_id
            session["sid"] = session_id
            session["csrf_token"] = CSRF_TOKEN
        return client
    return _login


CSRF_TOKEN = "test-csrf-token"
