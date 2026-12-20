"""Phase 5 use cases through the real HTTP routes (Flask test client) on in-memory SQLite.

UC-02 verify e-mail, UC-06/07 password reset, UC-10 doctor profile, UC-16 notifications, UC-17/24 profiles,
UC-17/23 record references, UC-22 time off, UC-28 users, UC-29 policy, UC-30 schedule exceptions, UC-33 reports,
UC-37..41 jobs.
"""
from datetime import time, timedelta

import pytest

from backend.adapters.messaging import DeliveryError, MessageSender, dev_outbox
from backend.daos.base_dao import BaseDAO
from backend.models import (AccountStatus, Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot, BookingPolicy,
                            ChatSession, ChatStatus, DeliveryStatus, KnowledgeDocument, Notification, NotificationType,
                            Patient, PublicationStatus, RecordReference, SlotStatus, TimeOff, User, WorkingHours,
                            utcnow)
from backend.models.base import to_local
from backend.services.jobs import run_jobs
from conftest import API_HEADERS, CSRF_TOKEN


def _save(database, entity):
    return BaseDAO(database, type(entity)).save(entity)


def _get(database, model, entity_id):
    database.session.expire_all()
    return BaseDAO(database, model).find_by_id(entity_id)


@pytest.fixture(autouse=True)
def _empty_outbox():
    dev_outbox().clear()
    yield
    dev_outbox().clear()


def _register(client, email="new.patient@test.local", password="Secret123"):
    return client.post("/api/v1/auth/register", headers=API_HEADERS, json={
        "full_name": "New Patient", "email": email, "password": password, "confirm_password": password})


def _token_from_outbox(email, marker):
    body = next(m["body"] for m in reversed(dev_outbox().messages(email)) if marker in m["body"])
    return body.split(marker, 1)[1].split()[0]


# ---------- UC-02 verify e-mail ----------
def test_registration_sends_verification_and_link_confirms_email(app, database):
    client = app.test_client()
    assert _register(client).status_code == 201
    token = _token_from_outbox("new.patient@test.local", "/verify-email/")
    response = client.post("/api/v1/auth/verify-email", headers=API_HEADERS, json={"token": token})
    assert response.status_code == 200 and response.get_json()["data"]["email"] == "new.patient@test.local"
    again = client.post("/api/v1/auth/verify-email", headers=API_HEADERS, json={"token": token})
    assert again.status_code == 422  # one-time link
    with app.app_context():
        profile = client.get("/api/v1/account/profile").get_json()["data"]
    assert profile["email_verified"] is True


def test_verify_email_page_with_bad_token_shows_error(app):
    response = app.test_client().get("/verify-email/not-a-token", follow_redirects=True)
    assert "invalid or has expired" in response.get_data(as_text=True)


# ---------- UC-06 / UC-07 password reset ----------
def test_forgot_password_reply_is_the_same_for_unknown_email(app, data):
    client = app.test_client()
    known = client.post("/api/v1/auth/forgot-password", headers=API_HEADERS, json={"email": "patient@test.local"})
    unknown = client.post("/api/v1/auth/forgot-password", headers=API_HEADERS, json={"email": "nobody@test.local"})
    assert known.status_code == unknown.status_code == 202
    assert known.get_json()["data"]["message"] == unknown.get_json()["data"]["message"]
    assert "dev_link" not in unknown.get_json()["data"]
    assert dev_outbox().messages("nobody@test.local") == []


def test_reset_password_changes_password_unlocks_and_is_single_use(app, database, data):
    with app.app_context(), database.transaction():
        user = _get(database, User, data["patient_user"][0])
        user.locked_until = utcnow() + timedelta(minutes=10)
    client = app.test_client()
    client.post("/api/v1/auth/forgot-password", headers=API_HEADERS, json={"email": "patient@test.local"})
    token = _token_from_outbox("patient@test.local", "/reset-password/")
    assert client.get(f"/reset-password/{token}").status_code == 200
    weak = client.post("/api/v1/auth/reset-password", headers=API_HEADERS, json={"token": token, "password": "short"})
    assert weak.status_code == 422
    ok = client.post("/api/v1/auth/reset-password", headers=API_HEADERS,
                     json={"token": token, "password": "BrandNew123", "confirm_password": "BrandNew123"})
    assert ok.status_code == 200
    reused = client.post("/api/v1/auth/reset-password", headers=API_HEADERS,
                         json={"token": token, "password": "Another123"})
    assert reused.status_code == 422
    login = client.post("/api/v1/auth/login", headers=API_HEADERS,
                        json={"email": "patient@test.local", "password": "BrandNew123"})
    assert login.status_code == 200  # the lockout was cleared too


def test_forgot_and_reset_pages(app, data):
    client = app.test_client()
    page = client.post("/forgot-password", data={"csrf_token": _csrf(client), "email": "patient@test.local"})
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and "If an account exists" in html and "/reset-password/" in html
    token = _token_from_outbox("patient@test.local", "/reset-password/")
    bad = client.post(f"/reset-password/{token}", data={"csrf_token": _csrf(client), "password": "BrandNew123",
                                                         "confirm_password": "Different123"})
    assert bad.status_code == 422
    good = client.post(f"/reset-password/{token}", data={"csrf_token": _csrf(client), "password": "BrandNew123",
                                                          "confirm_password": "BrandNew123"})
    assert good.status_code == 302
    assert client.get("/reset-password/used-or-wrong").status_code == 302


def _csrf(client):
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return CSRF_TOKEN


# ---------- UC-17 / UC-24 profile ----------
def test_patient_updates_profile_and_rejects_bad_values(app, data, login):
    client = login(data["patient_user"])
    ok = client.put("/api/v1/account/profile", headers=API_HEADERS,
                    json={"full_name": "Mona H.", "phone": "+201001234567", "date_of_birth": "1995-04-02"})
    assert ok.status_code == 200 and ok.get_json()["data"]["full_name"] == "Mona H."
    future = client.put("/api/v1/account/profile", headers=API_HEADERS,
                        json={"full_name": "Mona", "date_of_birth": "2999-01-01"})
    assert future.status_code == 422
    phone = client.put("/api/v1/account/profile", headers=API_HEADERS, json={"full_name": "Mona", "phone": "abc"})
    assert phone.status_code == 422


def test_doctor_edits_bio_shown_on_public_profile(app, data, login):
    client = login(data["doctor_user"])
    page = client.post("/profile", data={"csrf_token": CSRF_TOKEN, "bio": "Heart rhythm specialist."})
    assert page.status_code == 302
    profile = app.test_client().get(f"/api/v1/doctors/{data['doctor']}/profile").get_json()["data"]
    assert profile["bio"] == "Heart rhythm specialist." and profile["full_name"] == "Doctor One"
    assert app.test_client().get("/api/v1/doctors/9999/profile").status_code == 404


def test_change_password_needs_the_current_one(app, data, login):
    client = login(data["patient_user"])
    wrong = client.post("/api/v1/account/password", headers=API_HEADERS,
                        json={"current_password": "nope", "new_password": "Fresh1234"})
    assert wrong.status_code == 422
    ok = client.post("/api/v1/account/password", headers=API_HEADERS,
                     json={"current_password": "test-password-1", "new_password": "Fresh1234",
                           "confirm_password": "Fresh1234"})
    assert ok.status_code == 200
    page = client.post("/profile/password", data={"csrf_token": CSRF_TOKEN, "current_password": "Fresh1234",
                                                   "new_password": "Fresh1234"}, follow_redirects=True)
    assert "different from the current one" in page.get_data(as_text=True)


# ---------- UC-16 notifications ----------
def test_notification_inbox_shows_only_own_notifications(app, database, data, login):
    with app.app_context(), database.transaction():
        _save(database, Notification(appointment_id=data["future_appt"], recipient_user_id=data["patient_user"][0],
                                     type=NotificationType.BOOKED, channel="EMAIL", status="PENDING", attempts=0))
        _save(database, Notification(appointment_id=data["future_appt"], recipient_user_id=data["admin"][0],
                                     type=NotificationType.SCHEDULE_CHANGED, channel="EMAIL", status="PENDING",
                                     attempts=0))
    rows = login(data["patient_user"]).get("/api/v1/account/notifications").get_json()["data"]
    assert [row["type"] for row in rows] == ["BOOKED"] and rows[0]["doctor"] == "Doctor One"
    page = login(data["patient_user"]).get("/my/notifications").get_data(as_text=True)
    assert "Your appointment is booked." in page


# ---------- UC-17 / UC-23 record references ----------
def test_records_are_scoped_to_patient_and_treating_doctor(app, database, data, login):
    with app.app_context(), database.transaction():
        patient = BaseDAO(database, Patient).find_one_by(user_id=data["patient_user"][0])
        for policy, ref in (("PATIENT_AND_TREATING_DOCTOR", "LAB-1"), ("TREATING_DOCTOR_ONLY", "RAD-2"),
                            ("PATIENT_ONLY", "NOTE-3")):
            _save(database, RecordReference(patient_id=patient.patient_id, source_system="Lab", external_ref=ref,
                                            access_policy=policy))
    mine = {row["external_ref"] for row in login(data["patient_user"]).get("/api/v1/account/records")
            .get_json()["data"]}
    assert mine == {"LAB-1", "NOTE-3"}
    doctor = {row["external_ref"] for row in login(data["doctor_user"]).get("/api/v1/account/records")
              .get_json()["data"]}
    assert doctor == {"LAB-1", "RAD-2"}
    assert login(data["admin"]).get("/api/v1/account/records").status_code == 403
    assert "LAB-1" in login(data["doctor_user"]).get("/records").get_data(as_text=True)
    with app.app_context():
        assert BaseDAO(database, AuditEvent).find_all_by(action="RECORDS_VIEWED")


# ---------- UC-22 time off + UC-30 exceptions ----------
def _local_day(app, offset_days=0):
    return (to_local(utcnow(), "Africa/Cairo") + timedelta(days=offset_days)).date().isoformat()


def test_time_off_blocks_open_slots_and_flags_booked_ones(app, database, data, login):
    now = utcnow()
    with app.app_context(), database.transaction():
        open_slot = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=now + timedelta(hours=4),
                                                     ends_at=now + timedelta(hours=4, minutes=30),
                                                     status=SlotStatus.OPEN, version=0))
        open_id = open_slot.slot_id
    body = {"start_date": _local_day(app), "end_date": _local_day(app, 1), "reason": "Conference"}
    response = login(data["doctor_user"]).post("/api/v1/schedule/time-off", headers=API_HEADERS, json=body)
    assert response.status_code == 201, response.get_json()
    result = response.get_json()["data"]
    assert result["blocked_slots"] >= 1 and result["affected_appointments"] == 1
    with app.app_context():
        assert _get(database, AvailabilitySlot, open_id).status == SlotStatus.BLOCKED
        flagged = BaseDAO(database, Notification).find_all_by(type=NotificationType.SCHEDULE_CHANGED)
        assert [n.recipient_user_id for n in flagged] == [data["admin"][0]]
    overlap = login(data["doctor_user"]).post("/api/v1/schedule/time-off", headers=API_HEADERS, json=body)
    assert overlap.status_code == 409
    listed = login(data["doctor_user"]).get("/api/v1/schedule/time-off").get_json()["data"]
    assert len(listed) == 1 and listed[0]["reason"] == "Conference"

    # UC-30: the admin sees the booked appointment and cancels it; the patient is told
    admin = login(data["admin"])
    rows = admin.get("/api/v1/admin/exceptions").get_json()["data"]
    assert [row["appointment_id"] for row in rows] == [data["future_appt"]]
    resolved = admin.post(f"/api/v1/admin/exceptions/{data['future_appt']}", headers=API_HEADERS,
                          json={"resolution": "cancel"})
    assert resolved.status_code == 200 and resolved.get_json()["data"]["status"] == "CANCELLED"
    with app.app_context():
        appointment = _get(database, Appointment, data["future_appt"])
        assert appointment.status == AppointmentStatus.CANCELLED and appointment.slot.status == SlotStatus.BLOCKED
        assert BaseDAO(database, Notification).find_all_by(type=NotificationType.CANCELLED,
                                                           recipient_user_id=data["patient_user"][0])
    assert admin.get("/api/v1/admin/exceptions").get_json()["data"] == []


def test_time_off_validation_and_keep_resolution(app, database, data, login):
    doctor = login(data["doctor_user"])
    past = doctor.post("/api/v1/schedule/time-off", headers=API_HEADERS,
                       json={"start_date": "2020-01-01", "end_date": "2020-01-02"})
    assert past.status_code == 422
    reversed_range = doctor.post("/api/v1/schedule/time-off", headers=API_HEADERS,
                                 json={"start_date": _local_day(app, 3), "end_date": _local_day(app, 2)})
    assert reversed_range.status_code == 422
    page = doctor.post("/doctor/time-off", data={"csrf_token": CSRF_TOKEN, "start_date": _local_day(app),
                                                 "end_date": _local_day(app, 1)})
    assert page.status_code == 302
    admin = login(data["admin"])
    assert admin.post(f"/api/v1/admin/exceptions/{data['future_appt']}", headers=API_HEADERS,
                      json={"resolution": "maybe"}).status_code == 422
    kept = admin.post(f"/admin/exceptions/{data['future_appt']}", data={"csrf_token": CSRF_TOKEN,
                                                                        "resolution": "keep"})
    assert kept.status_code == 302
    assert admin.get("/api/v1/admin/exceptions").get_json()["data"] == []
    with app.app_context():
        assert _get(database, Appointment, data["future_appt"]).status == AppointmentStatus.BOOKED
    assert "No open schedule exceptions" in admin.get("/admin/exceptions").get_data(as_text=True)


def test_slot_generation_skips_time_off(app, database, data, login):
    with app.app_context(), database.transaction():
        for weekday in range(7):
            _save(database, WorkingHours(doctor_id=data["doctor"], weekday=weekday, start_time=time(9),
                                         end_time=time(12)))
    doctor = login(data["doctor_user"])
    doctor.post("/api/v1/schedule/time-off", headers=API_HEADERS,
                json={"start_date": _local_day(app, 1), "end_date": _local_day(app, 2)})
    doctor.post("/api/v1/schedule/slots/generate", headers=API_HEADERS, json={"days": 4})
    with app.app_context():
        entry = BaseDAO(database, TimeOff).find_one_by(doctor_id=data["doctor"])
        slots = BaseDAO(database, AvailabilitySlot).find_all_by(doctor_id=data["doctor"], status=SlotStatus.OPEN)
        assert slots and not [slot for slot in slots if entry.starts_at <= slot.starts_at < entry.ends_at]


# ---------- UC-28 users ----------
def test_admin_manages_clinic_users(app, database, data, login):
    admin = login(data["admin"])
    users = admin.get("/api/v1/admin/users").get_json()["data"]
    emails = {row["email"] for row in users}
    assert {"admin@test.local", "doc1@test.local", "patient@test.local"} <= emails
    patient_id = data["patient_user"][0]
    suspended = admin.patch(f"/api/v1/admin/users/{patient_id}/status", headers=API_HEADERS,
                            json={"status": "SUSPENDED"})
    assert suspended.status_code == 200
    blocked = app.test_client().post("/api/v1/auth/login", headers=API_HEADERS,
                                     json={"email": "patient@test.local", "password": "test-password-1"})
    assert blocked.status_code == 403
    assert admin.patch(f"/api/v1/admin/users/{data['admin'][0]}/status", headers=API_HEADERS,
                       json={"status": "DISABLED"}).status_code == 409  # not yourself
    assert admin.patch(f"/api/v1/admin/users/{patient_id}/status", headers=API_HEADERS,
                       json={"status": "BANNED"}).status_code == 422
    with app.app_context(), database.transaction():
        _get(database, User, patient_id).locked_until = utcnow() + timedelta(minutes=5)
    assert admin.post(f"/api/v1/admin/users/{patient_id}/unlock", headers=API_HEADERS).status_code == 200
    page = admin.post(f"/admin/users/{patient_id}/status", data={"csrf_token": CSRF_TOKEN, "status": "ACTIVE"})
    assert page.status_code == 302
    with app.app_context():
        user = _get(database, User, patient_id)
        assert user.status == AccountStatus.ACTIVE and user.locked_until is None
    assert admin.get("/admin/users").status_code == 200
    assert login(data["doctor_user"]).get("/api/v1/admin/users").status_code == 403
    assert admin.post("/api/v1/admin/users/99999/unlock", headers=API_HEADERS).status_code == 404


# ---------- UC-29 policy ----------
def test_admin_sets_booking_policy_with_range_checks(app, database, data, login):
    admin = login(data["admin"])
    assert admin.get("/api/v1/admin/policy").get_json()["data"]["cancel_window_hours"] == 24
    bad = admin.put("/api/v1/admin/policy", headers=API_HEADERS,
                    json={"cancel_window_hours": 500, "max_reschedules": 1, "max_active_per_patient": 2,
                          "booking_horizon_days": "x"})
    assert bad.status_code == 422
    assert set(bad.get_json()["error"]["details"]) == {"cancel_window_hours", "booking_horizon_days"}
    ok = admin.put("/api/v1/admin/policy", headers=API_HEADERS,
                   json={"cancel_window_hours": 12, "max_reschedules": 1, "max_active_per_patient": 2,
                         "booking_horizon_days": 14})
    assert ok.status_code == 200
    page = admin.post("/admin/policy", data={"csrf_token": CSRF_TOKEN, "cancel_window_hours": "6",
                                             "max_reschedules": "1", "max_active_per_patient": "2",
                                             "booking_horizon_days": "14"})
    assert page.status_code == 302
    with app.app_context():
        assert BaseDAO(database, BookingPolicy).find_one_by(clinic_id=data["clinic_a"]).cancel_window_hours == 6
    invalid_page = admin.post("/admin/policy", data={"csrf_token": CSRF_TOKEN, "cancel_window_hours": "-1",
                                                     "max_reschedules": "1", "max_active_per_patient": "2",
                                                     "booking_horizon_days": "14"})
    assert invalid_page.status_code == 422


# ---------- UC-33 reports ----------
def test_reports_count_statuses_and_export_csv(app, database, data, login):
    with app.app_context(), database.transaction():
        appointments = BaseDAO(database, Appointment)
        appointments.find_by_id(data["past_appt"]).status = AppointmentStatus.NO_SHOW
        appointments.find_by_id(data["other_appt"]).status = AppointmentStatus.COMPLETED
    admin = login(data["admin"])
    report = admin.get("/api/v1/admin/reports").get_json()["data"]
    assert report["total_appointments"] == 3
    assert report["by_status"]["NO_SHOW"] == 1 and report["by_status"]["COMPLETED"] == 1
    assert report["no_show_rate"] == 50.0
    assert {row["doctor"] for row in report["per_doctor"]} == {"Doctor One", "Doctor Two"}
    csv_response = admin.get("/admin/reports?format=csv")
    assert csv_response.mimetype == "text/csv" and "Doctor One" in csv_response.get_data(as_text=True)
    assert admin.get("/api/v1/admin/reports?from=2026-05-02&to=2026-05-01").status_code == 422
    assert "Per doctor" in admin.get("/admin/reports?from=bad").get_data(as_text=True)


# ---------- UC-37 .. UC-41 jobs ----------
class FlakySender(MessageSender):
    def __init__(self):
        self.sent = []

    def send(self, channel, to, subject, body):
        if "patient" in (to or ""):
            raise DeliveryError("smtp down")
        self.sent.append(to)


def test_reminder_and_dispatch_jobs_with_retry(app, database, data):
    with app.app_context():
        results = run_jobs(database, app.config, ["reminders", "dispatch"])
        assert results["reminders"] == {"queued": 1}  # only the appointment in the next 24 h
        assert results["dispatch"]["sent"] == 1
        assert run_jobs(database, app.config, ["reminders"])["reminders"] == {"queued": 0}  # idempotent
        assert any("Reminder" in m["subject"] for m in dev_outbox().messages("patient@test.local"))

        with database.transaction():
            notification = _save(database, Notification(appointment_id=data["future_appt"],
                                                        recipient_user_id=data["patient_user"][0],
                                                        type=NotificationType.BOOKED, channel="EMAIL",
                                                        status="PENDING", attempts=0))
            notification_id = notification.notification_id
        flaky = FlakySender()
        assert run_jobs(database, app.config, ["dispatch"], sender=flaky)["dispatch"] == {"sent": 0, "retry": 1,
                                                                                         "failed": 0}
        retried = _get(database, Notification, notification_id)
        assert retried.status == DeliveryStatus.PENDING and retried.attempts == 1 and retried.next_attempt_at
        later = utcnow() + timedelta(days=1)
        for _ in range(Notification.MAX_ATTEMPTS):
            run_jobs(database, app.config, ["dispatch"], now=later, sender=flaky)
            later += timedelta(days=1)
        assert _get(database, Notification, notification_id).status == DeliveryStatus.FAILED


def test_expiry_retention_and_slot_jobs(app, database, data):
    now = utcnow()
    with app.app_context():
        with database.transaction():
            document = _save(database, KnowledgeDocument(clinic_id=data["clinic_a"], title="Old hours", version=1,
                                                         status=PublicationStatus.PUBLISHED, published_at=now,
                                                         expires_at=now - timedelta(days=1)))
            _save(database, ChatSession(user_id=data["patient_user"][0], status=ChatStatus.ACTIVE,
                                        expires_at=now - timedelta(hours=1)))
            _save(database, WorkingHours(doctor_id=data["doctor"], weekday=(now.weekday() + 1) % 7,
                                         start_time=time(9), end_time=time(11)))
        results = run_jobs(database, app.config)
        assert results["expiry"] == {"expired": 1}
        assert results["retention"] == {"deleted_sessions": 1}
        assert results["slots"]["doctors"] == 1 and results["slots"]["created"] > 0
        assert run_jobs(database, app.config, ["expiry"])["expiry"] == {"expired": 0}
        assert BaseDAO(database, AuditEvent).find_all_by(action="KNOWLEDGE_EXPIRED", resource_id=document.document_id)
        with pytest.raises(ValueError):
            run_jobs(database, app.config, ["unknown"])


def test_jobs_from_admin_page_api_and_cli(app, data, login):
    admin = login(data["admin"])
    page = admin.post("/admin/jobs/run", data={"csrf_token": CSRF_TOKEN, "job": "reminders"},
                      follow_redirects=True)
    assert "Jobs finished" in page.get_data(as_text=True)
    api = admin.post("/api/v1/admin/jobs/run", headers=API_HEADERS, json={"jobs": ["dispatch"]})
    assert api.status_code == 200 and "dispatch" in api.get_json()["data"]
    assert admin.post("/api/v1/admin/jobs/run", headers=API_HEADERS, json={"jobs": ["nope"]}).status_code == 422
    assert login(data["patient_user"]).post("/api/v1/admin/jobs/run", headers=API_HEADERS).status_code == 403
    result = app.test_cli_runner().invoke(args=["jobs", "run", "reminders"])
    assert result.exit_code == 0 and "reminders:" in result.output


# ---------- every new page renders for its role, and only for its role ----------
@pytest.mark.parametrize("role, path", [
    ("patient_user", "/profile"), ("patient_user", "/my/notifications"), ("patient_user", "/records"),
    ("doctor_user", "/profile"), ("doctor_user", "/doctor/time-off"), ("doctor_user", "/records"),
    ("admin", "/profile"), ("admin", "/admin/users"), ("admin", "/admin/policy"), ("admin", "/admin/exceptions"),
    ("admin", "/admin/reports"), ("admin", "/my/notifications"),
])
def test_new_pages_render(data, login, role, path):
    response = login(data[role]).get(path)
    assert response.status_code == 200, path


@pytest.mark.parametrize("role, path", [
    ("patient_user", "/admin/users"), ("patient_user", "/doctor/time-off"), ("doctor_user", "/admin/reports"),
    ("admin", "/records"), ("admin", "/doctor/time-off"),
])
def test_new_pages_refuse_other_roles(data, login, role, path):
    response = login(data[role]).get(path)
    assert response.status_code in (302, 403)


def test_anonymous_user_is_sent_to_login(app):
    assert app.test_client().get("/profile").status_code == 302
    assert app.test_client().get("/api/v1/account/profile").status_code == 401
    assert "Forgot your password?" in app.test_client().get("/login").get_data(as_text=True)


def test_sms_notifications_go_to_the_patients_phone(app, database, data):
    with app.app_context():
        with database.transaction():
            patient = database.session.query(Patient).filter_by(user_id=data["patient_user"][0]).one()
            patient.phone = "+201001112223"
            _save(database, Notification(appointment_id=data["future_appt"], recipient_user_id=data["patient_user"][0],
                                         type=NotificationType.BOOKED, channel="SMS", status="PENDING", attempts=0))
        recorder = RecordingSender()
        assert run_jobs(database, app.config, ["dispatch"], sender=recorder)["dispatch"]["sent"] == 1
        assert recorder.sent == [("SMS", "+201001112223")]


class RecordingSender(MessageSender):
    def __init__(self):
        self.sent = []

    def send(self, channel, to, subject, body):
        self.sent.append((getattr(channel, "value", channel), to))
