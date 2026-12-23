"""True multi-process booking races on PostgreSQL (skipped on SQLite, which has no row locks).

1. Many patients race for ONE slot: exactly one booking, every loser gets a clean domain error, slot is BOOKED once.
2. One patient races for MANY slots: the max-active-per-patient limit holds under concurrency.
"""
import multiprocessing
from datetime import timedelta

import pytest
from sqlalchemy import text

import pg_race
import pg_support
from backend.daos.base_dao import BaseDAO
from backend.models import (AccountStatus, AvailabilitySlot, BookingPolicy, Clinic, Doctor, Patient, Role, SlotStatus,
                            Specialty, User, utcnow)

pytestmark = pytest.mark.skipif(not pg_support.PG_URL, reason="needs TEST_POSTGRES_URL (PostgreSQL)")

DOMAIN_LOSSES = {"SlotUnavailableException", "ConflictException", "PolicyViolationException"}


def _save(database, entity):
    return BaseDAO(database, type(entity)).save(entity)


def _setup(app, database, patients, slots, max_active=3):
    with app.app_context(), database.transaction():
        clinic = _save(database, Clinic(name="Race Clinic", timezone="Africa/Cairo", is_active=True))
        _save(database, BookingPolicy(clinic_id=clinic.clinic_id, cancel_window_hours=24, max_reschedules=2,
                                      max_active_per_patient=max_active, booking_horizon_days=30))
        specialty = _save(database, Specialty(name="Race Specialty"))
        doc_user = _save(database, User(email="race.doc@test.local", password_hash="x", role=Role.DOCTOR,
                                        status=AccountStatus.ACTIVE, failed_logins=0, email_verified_at=utcnow()))
        doctor = _save(database, Doctor(user_id=doc_user.user_id, clinic_id=clinic.clinic_id,
                                        specialty_id=specialty.specialty_id, full_name="Race Doctor", is_active=True))
        user_ids = []
        for index in range(patients):
            user = _save(database, User(email=f"race{index}@test.local", password_hash="x", role=Role.PATIENT,
                                        status=AccountStatus.ACTIVE, failed_logins=0, email_verified_at=utcnow()))
            _save(database, Patient(user_id=user.user_id, full_name=f"Racer {index}"))
            user_ids.append(user.user_id)
        start = utcnow().replace(microsecond=0) + timedelta(days=2)
        slot_ids = [_save(database, AvailabilitySlot(doctor_id=doctor.doctor_id,
                                                     starts_at=start + timedelta(minutes=30 * index),
                                                     ends_at=start + timedelta(minutes=30 * (index + 1)),
                                                     status=SlotStatus.OPEN, version=0)).slot_id
                    for index in range(slots)]
    return clinic.clinic_id, user_ids, slot_ids


def _race(jobs):
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(len(jobs)), context.Queue()
    processes = [context.Process(target=pg_race.book_worker, args=(pg_support.PG_URL, *job, barrier, results))
                 for job in jobs]
    for process in processes:
        process.start()
    outcomes = [results.get(timeout=120) for _ in processes]
    for process in processes:
        process.join(timeout=60)
        assert process.exitcode == 0
    return outcomes


def test_many_patients_one_slot_exactly_one_booking(app, database):
    clinic_id, users, (slot_id,) = _setup(app, database, patients=8, slots=1)
    outcomes = _race([(user_id, clinic_id, slot_id) for user_id in users])

    winners = [item for item in outcomes if item[0] == "ok"]
    assert len(winners) == 1
    assert {item[0] for item in outcomes if item[0] != "ok"} <= DOMAIN_LOSSES
    with pg_support.engine().connect() as connection:
        booked = connection.execute(text("SELECT count(*) FROM appointments WHERE slot_id = :s AND status = 'BOOKED'"),
                                    {"s": slot_id}).scalar()
        status = connection.execute(text("SELECT status FROM availability_slots WHERE slot_id = :s"),
                                    {"s": slot_id}).scalar()
    assert booked == 1 and status == "BOOKED"


def test_one_patient_many_slots_respects_active_limit(app, database):
    clinic_id, (user_id,), slot_ids = _setup(app, database, patients=1, slots=6, max_active=2)
    outcomes = _race([(user_id, clinic_id, slot_id) for slot_id in slot_ids])

    assert sum(1 for item in outcomes if item[0] == "ok") == 2
    assert {item[0] for item in outcomes if item[0] != "ok"} <= DOMAIN_LOSSES
    with pg_support.engine().connect() as connection:
        open_booked_slots = connection.execute(text(
            "SELECT count(*) FROM availability_slots WHERE status = 'BOOKED'")).scalar()
    assert open_booked_slots == 2  # no slot left BOOKED without an appointment
