"""A schedule change never cancels a booked appointment silently (time off, closed slot, new working hours);
DST-safe slot generation; overlap checks across doctors; idempotent PostgreSQL migrations."""
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

import pg_support
from backend.models import (Actor, Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot, ConflictCause,
                            ConflictStatus, Notification, NotificationType, Role, ScheduleConflict, SlotStatus,
                            WorkingHours, utcnow)
from backend.models.base import to_local
from backend.services.booking_service import BookingService
from backend.services.schedule_conflict_service import ScheduleConflictService
from backend.services.schedule_service import compute_slot_times
from conftest import API_HEADERS, CSRF_TOKEN


def _token(body):
    return re.search(r'name="confirm_token" value="([^"]+)"', body).group(1)


def _confirm(client, url, fields=None):
    preview = client.post(url, data={"csrf_token": CSRF_TOKEN, **(fields or {})})
    assert preview.status_code == 200, preview.get_data(as_text=True)[:400]
    return client.post(url, data={"csrf_token": CSRF_TOKEN, "confirm_token": _token(preview.get_data(as_text=True))})


def _local_date(dt):
    return to_local(dt, "Africa/Cairo").date().isoformat()


def _future_slot(app, database, data):
    with app.app_context():
        appointment = database.session.get(Appointment, data["future_appt"])
        return appointment.slot.starts_at, appointment.slot_id


def _open_slot(app, database, doctor_id, start, status=SlotStatus.OPEN):
    with app.app_context(), database.transaction():
        slot = AvailabilitySlot(doctor_id=doctor_id, starts_at=start, ends_at=start + timedelta(minutes=30),
                                status=status, version=0)
        database.session.add(slot)
        database.session.flush()
        return slot.slot_id


def _conflicts(app, database):
    with app.app_context():
        return database.session.execute(select(ScheduleConflict)).scalars().all()


def test_time_off_keeps_booked_patients_opens_conflicts_and_blocks_open_slots(app, database, data, login):
    starts_at, slot_id = _future_slot(app, database, data)
    later = starts_at + timedelta(hours=1)
    # same local (Cairo) day as the booked visit, whatever the time of day the suite runs
    same_day = later if _local_date(later) == _local_date(starts_at) else starts_at - timedelta(hours=1)
    open_id = _open_slot(app, database, data["doctor"], same_day)
    day = _local_date(starts_at)
    done = _confirm(login(data["doctor_user"]), "/doctor/time-off", {"start_date": day, "end_date": day,
                                                                     "reason": "conference"})
    assert done.status_code == 302
    with app.app_context():
        appointment = database.session.get(Appointment, data["future_appt"])
        assert appointment.status == AppointmentStatus.BOOKED  # never cancelled silently
        assert database.session.get(AvailabilitySlot, open_id).status == SlotStatus.BLOCKED
        notes = database.session.execute(select(Notification).where(
            Notification.type == NotificationType.SCHEDULE_CHANGED)).scalars().all()
        actions = {event.action for event in database.session.execute(select(AuditEvent)).scalars()}
    assert [c.cause for c in _conflicts(app, database)] == [ConflictCause.TIME_OFF]
    assert [n.appointment_id for n in notes] == [data["future_appt"]]
    assert {"TIME_OFF_ADDED", "SCHEDULE_CONFLICT_OPENED"} <= actions
    queue = login(data["admin"]).get("/admin/ops").get_data(as_text=True)
    assert "Schedule conflicts" in queue and "Pat Ient" in queue and "Under 24 h" in queue


def test_time_off_preview_warns_and_writes_nothing(app, database, data, login):
    starts_at, _ = _future_slot(app, database, data)
    day = _local_date(starts_at)
    preview = login(data["doctor_user"]).post("/doctor/time-off", data={"csrf_token": CSRF_TOKEN, "start_date": day,
                                                                        "end_date": day})
    body = preview.get_data(as_text=True)
    assert "NOT cancelled" in body and "1 booked appointment" in body
    assert _conflicts(app, database) == []


def test_patient_may_cancel_inside_the_window_after_a_clinic_change_and_slot_stays_closed(app, database, data, login):
    starts_at, slot_id = _future_slot(app, database, data)  # 3 hours ahead: inside the 24 h window
    day = _local_date(starts_at)
    _confirm(login(data["doctor_user"]), "/doctor/time-off", {"start_date": day, "end_date": day})
    patient = login(data["patient_user"])
    view = patient.get(f"/api/v1/appointments/{data['future_appt']}", headers=API_HEADERS).get_json()["data"]
    assert view["action_needed"] and view["can_cancel"] and view["can_reschedule"]
    assert "no longer available" in patient.get("/appointments").get_data(as_text=True)
    assert patient.post(f"/api/v1/appointments/{data['future_appt']}/cancel", json={},
                        headers=API_HEADERS).status_code == 200
    with app.app_context():
        assert database.session.get(AvailabilitySlot, slot_id).status == SlotStatus.BLOCKED  # not offered again
    conflict = _conflicts(app, database)[0]
    assert conflict.status == ConflictStatus.RESOLVED and conflict.resolution == "PATIENT_CANCELLED"


def test_clinic_forced_reschedule_does_not_use_up_a_reschedule(app, database, data, login):
    starts_at, old_slot = _future_slot(app, database, data)
    new_slot = _open_slot(app, database, data["doctor"], starts_at + timedelta(days=2))
    with app.app_context():
        actor = Actor.of(data["doctor_user"][0], Role.DOCTOR, data["clinic_a"])
        ScheduleConflictService(database, app.config).apply_time_off(
            actor, {"start_date": _local_date(starts_at), "end_date": _local_date(starts_at)})
        patient = Actor.of(*data["patient_user"])
        moved = BookingService(database, app.config).reschedule(patient, data["future_appt"], new_slot)
    assert moved["reschedule_count"] == 0
    with app.app_context():
        assert database.session.get(AvailabilitySlot, old_slot).status == SlotStatus.BLOCKED
    assert _conflicts(app, database)[0].resolution == "PATIENT_RESCHEDULED"


def test_staff_keep_or_cancel_through_the_gate_and_other_clinics_see_nothing(app, database, data, login):
    starts_at, _ = _future_slot(app, database, data)
    day = _local_date(starts_at)
    _confirm(login(data["doctor_user"]), "/doctor/time-off", {"start_date": day, "end_date": day})
    conflict_id = _conflicts(app, database)[0].conflict_id

    with app.app_context(), database.transaction():  # an admin of clinic B
        from backend.models import AccountStatus, ClinicAdmin, User

        other = User(email="adminb@test.local", password_hash="x", role=Role.CLINIC_ADMIN,
                     status=AccountStatus.ACTIVE, failed_logins=0, email_verified_at=utcnow())
        database.session.add(other)
        database.session.flush()
        database.session.add(ClinicAdmin(user_id=other.user_id, clinic_id=data["clinic_b"]))
        other_identity = (other.user_id, Role.CLINIC_ADMIN, data["clinic_b"])
    stranger = login(other_identity)
    assert stranger.post(f"/staff/conflicts/{conflict_id}/cancel", data={"csrf_token": CSRF_TOKEN}).status_code == 404
    assert "Pat Ient" not in stranger.get("/admin/ops").get_data(as_text=True)
    assert login(data["patient_user"]).post(f"/staff/conflicts/{conflict_id}/cancel",
                                            data={"csrf_token": CSRF_TOKEN}).status_code == 403

    assert _confirm(login(data["admin"]), f"/staff/conflicts/{conflict_id}/cancel").status_code == 302
    with app.app_context():
        appointment = database.session.get(Appointment, data["future_appt"])
        assert appointment.status == AppointmentStatus.CANCELLED and appointment.slot.status == SlotStatus.BLOCKED
        cancelled = database.session.execute(select(Notification).where(
            Notification.type == NotificationType.CANCELLED)).scalars().all()
    assert len(cancelled) == 1 and _conflicts(app, database)[0].resolution == "STAFF_CANCELLED"


def test_doctor_closing_a_booked_slot_opens_a_conflict_instead_of_failing(app, database, data, login):
    _, slot_id = _future_slot(app, database, data)
    response = _confirm(login(data["doctor_user"]), f"/doctor/copilot/slots/{slot_id}/close")
    assert response.status_code == 302
    with app.app_context():
        assert database.session.get(Appointment, data["future_appt"]).status == AppointmentStatus.BOOKED
    assert [c.cause for c in _conflicts(app, database)] == [ConflictCause.SLOT_CLOSED]


def test_new_working_hours_flag_booked_appointments_outside_them(app, database, data, login):
    starts_at, _ = _future_slot(app, database, data)
    local = to_local(starts_at, "Africa/Cairo")
    other_day = (local.weekday() + 1) % 7
    response = login(data["doctor_user"]).put("/api/v1/schedule/working-hours", json={
        "hours": [{"weekday": other_day, "start": "09:00", "end": "12:00"}]}, headers=API_HEADERS)
    assert response.status_code == 200, response.get_data(as_text=True)
    assert [c.cause for c in _conflicts(app, database)] == [ConflictCause.HOURS_CHANGED]


def test_slot_generation_skips_time_off(app, database, data, login):
    doctor = login(data["doctor_user"])
    today = to_local(utcnow(), "Africa/Cairo").date()
    hours = [{"weekday": (today + timedelta(days=offset)).weekday(), "start": "09:00", "end": "11:00"}
             for offset in range(7)]
    doctor.put("/api/v1/schedule/working-hours", json={"hours": hours[:7]}, headers=API_HEADERS)
    blocked_day = (today + timedelta(days=2)).isoformat()
    with app.app_context():
        ScheduleConflictService(database, app.config).apply_time_off(
            Actor.of(data["doctor_user"][0], Role.DOCTOR, data["clinic_a"]),
            {"start_date": blocked_day, "end_date": blocked_day})
    doctor.post("/api/v1/schedule/slots/generate", json={"days": 5}, headers=API_HEADERS)
    with app.app_context():
        days = {_local_date(slot.starts_at) for slot in database.session.execute(
            select(AvailabilitySlot).where(AvailabilitySlot.doctor_id == data["doctor"],
                                           AvailabilitySlot.status == SlotStatus.OPEN)).scalars()}
    assert blocked_day not in days and len(days) >= 3


def test_time_off_validation(app, database, data):
    with app.app_context():
        service = ScheduleConflictService(database, app.config)
        actor = Actor.of(data["doctor_user"][0], Role.DOCTOR, data["clinic_a"])
        from backend.models.exceptions import ValidationException

        with pytest.raises(ValidationException):
            service.preview_time_off(actor, {"start_date": "2020-01-01", "end_date": "2020-01-02"})
        with pytest.raises(ValidationException):
            service.preview_time_off(actor, {"start_date": "2099-01-05", "end_date": "2099-01-01"})
        with pytest.raises(ValidationException):
            service.preview_time_off(actor, {"start_date": "2099-01-01", "end_date": "2099-06-01"})


# ---------- booking overlap ----------
def test_a_patient_cannot_hold_overlapping_appointments_with_two_doctors(app, database, data):
    with app.app_context():
        from backend.models import Doctor

        other = database.session.execute(select(Doctor).where(Doctor.doctor_id != data["doctor"])).scalars().first()
    start = utcnow().replace(microsecond=0) + timedelta(days=3)
    first = _open_slot(app, database, data["doctor"], start)
    overlapping = _open_slot(app, database, other.doctor_id, start + timedelta(minutes=15))
    with app.app_context():
        from backend.models.exceptions import ConflictException

        booking = BookingService(database, app.config)
        patient = Actor.of(*data["patient_user"])
        booking.book(patient, first)
        with pytest.raises(ConflictException):
            booking.book(patient, overlapping)


# ---------- DST (Africa/Cairo) ----------
def test_slots_are_valid_across_both_cairo_dst_changes_of_2026():
    zone = ZoneInfo("Africa/Cairo")
    hours = [WorkingHours(doctor_id=1, weekday=weekday, start_time=time(0, 0), end_time=time(2, 0))
             for weekday in range(7)]
    slots = compute_slot_times(hours, date(2026, 1, 1), 365, "Africa/Cairo", 30)
    starts = [start for start, _ in slots]
    assert len(starts) == len(set(starts))  # no duplicate when the clocks go back
    assert all(end - start == timedelta(minutes=30) for start, end in slots)
    for start, _ in slots:  # every slot is a real local time (none inside the skipped spring-forward hour)
        local = to_local(start, "Africa/Cairo").replace(tzinfo=None)
        assert local.replace(tzinfo=zone).astimezone(ZoneInfo("UTC")).replace(tzinfo=None) == start
    per_day = {}
    for start in starts:
        per_day.setdefault(to_local(start, "Africa/Cairo").date(), 0)
        per_day[to_local(start, "Africa/Cairo").date()] += 1
    assert min(per_day.values()) < 4 <= max(per_day.values())  # the spring-forward night has fewer slots


# ---------- migrations ----------
@pytest.mark.skipif(not pg_support.PG_URL, reason="needs TEST_POSTGRES_URL (PostgreSQL)")
def test_migrations_are_recorded_and_idempotent(app, database):
    from backend.migrations import migrate, migration_files

    assert migrate(database) == []  # already applied by the session fixture
    with pg_support.engine().connect() as connection:
        from sqlalchemy import text

        versions = set(connection.execute(text("SELECT version FROM schema_migrations")).scalars())
    assert versions == {version for version, _ in migration_files()}
