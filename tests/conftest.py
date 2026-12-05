from datetime import datetime, timedelta

import pytest

from src.backend.dev_app import create_dev_app
from src.backend.extensions import db
from src.backend.middleware import login_required, roles_required
from src.backend.models import (AvailabilitySlot, Clinic, Doctor, Specialty, User)
from src.backend.services import crypto

PASSWORD = "Secret123"


@pytest.fixture()
def app():
    app = create_dev_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite://",
                          "BCRYPT_ROUNDS": 4, "SECRET_KEY": "test-secret"})

    @app.get("/api/v1/_test/doctor-only")
    @roles_required("DOCTOR")
    def _doctor_only():
        return {"ok": True}

    @app.get("/api/v1/_test/any-user")
    @login_required
    def _any_user():
        return {"ok": True}

    @app.post("/api/v1/_test/change")
    @login_required
    def _change():
        return {"ok": True}

    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(app):
    return app.test_client()


def make_user(email, role="PATIENT", status="ACTIVE"):
    u = User(email=email, password_hash=crypto.hash_password(PASSWORD, 4),
             role=role, status=status)
    db.session.add(u)
    db.session.flush()
    return u


@pytest.fixture()
def directory(app):
    """2 clinics (one inactive), 2 specialties, 4 doctors (one inactive)."""
    with app.app_context():
        cardio = Specialty(name="Cardiology")
        derma = Specialty(name="Dermatology")
        c1 = Clinic(name="Nile Clinic", timezone="Africa/Cairo", is_active=True)
        c2 = Clinic(name="Closed Clinic", timezone="Africa/Cairo", is_active=False)
        db.session.add_all([cardio, derma, c1, c2])
        db.session.flush()

        def doc(n, spec, clinic, active=True):
            u = make_user(f"doc{n}@x.com", role="DOCTOR")
            d = Doctor(user_id=u.user_id, specialty_id=spec.specialty_id,
                       clinic_id=clinic.clinic_id, full_name=n, is_active=active)
            db.session.add(d)
            db.session.flush()
            return d

        d1 = doc("Ahmed Cardio", cardio, c1)
        d2 = doc("Sara Derma", derma, c1)
        d3 = doc("Inactive Doc", cardio, c1, active=False)
        d4 = doc("Hidden Clinic Doc", cardio, c2)

        tomorrow = datetime.utcnow().replace(hour=9, minute=0, second=0,
                                             microsecond=0) + timedelta(days=1)
        later = tomorrow + timedelta(days=3)

        def slot(d, start, status="OPEN"):
            db.session.add(AvailabilitySlot(doctor_id=d.doctor_id, starts_at=start,
                                            ends_at=start + timedelta(minutes=30),
                                            status=status))
        slot(d1, later)
        slot(d1, tomorrow)                       # nearest OPEN slot of d1
        slot(d1, tomorrow - timedelta(hours=5), "BOOKED")   # must be ignored
        slot(d3, tomorrow)
        db.session.commit()
        return {"d1": d1.doctor_id, "d2": d2.doctor_id, "d3": d3.doctor_id,
                "d4": d4.doctor_id, "cardio": cardio.specialty_id,
                "derma": derma.specialty_id, "tomorrow": tomorrow}
