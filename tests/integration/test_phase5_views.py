"""Phase 5 views: RBAC and scoping, confirmation gates, admin pre-checks, audit logging, templates."""
import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from backend.daos.base_dao import BaseDAO
from backend.models import (AccountStatus, Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot, ChatMessage, Doctor,
                            HandoffRequest, HandoffStatus, Notification, NotificationType, Role, Sender, SlotStatus,
                            User, utcnow)
from backend.models.base import to_local
from backend.services.confirmation import ConfirmationGate
from conftest import API_HEADERS, CSRF_TOKEN

POLICY = {"title": "Cancellation policy",
          "content": "You can cancel an appointment free of charge until 24 hours before its start time.\n\n"
                     "The clinic accepts AXA and Allianz insurance cards."}
NEW_PAGES = ("/doctor/copilot", "/admin/ops", "/admin/copilot", "/ops/audit-log", "/ops/notifications")


# ---------- helpers ----------
def _save(database, entity):
    return BaseDAO(database, type(entity)).save(entity)


def _get(database, model, entity_id):
    database.session.expire_all()
    return database.session.get(model, entity_id)


def _audit_actions(database):
    database.session.expire_all()
    return [event.action for event in database.session.execute(select(AuditEvent)).scalars()]


def _open_slot(app, database, doctor_id, hours_ahead=26):
    with app.app_context(), database.transaction():
        start = utcnow().replace(microsecond=0) + timedelta(hours=hours_ahead)
        slot = _save(database, AvailabilitySlot(doctor_id=doctor_id, starts_at=start, ends_at=start + timedelta(minutes=30),
                                                status=SlotStatus.OPEN, version=0))
        return slot.slot_id


def _other_doctor(app, database, data):
    with app.app_context():
        doctor = database.session.execute(select(Doctor).where(Doctor.full_name == "Doctor Two")).scalar_one()
        return doctor.doctor_id, (doctor.user_id, Role.DOCTOR, data["clinic_a"])


def _post(client, url, **form):
    return client.post(url, data={"csrf_token": CSRF_TOKEN, **form})


def _token(body):
    match = re.search(r'name="confirm_token" value="([^"]+)"', body)
    assert match, "the review page must carry a confirmation token"
    return match.group(1)


def _publish(admin_client):
    created = admin_client.post("/api/v1/knowledge/documents", json=POLICY, headers=API_HEADERS).get_json()["data"]
    admin_client.post(f"/api/v1/knowledge/documents/{created['document_id']}/publish", headers=API_HEADERS)


# ---------- RBAC ----------
@pytest.mark.parametrize("path", NEW_PAGES)
def test_anonymous_users_are_sent_to_login(app, data, path):
    response = app.test_client().get(path)
    assert response.status_code == 302 and "/login" in response.headers["Location"]


@pytest.mark.parametrize("path", NEW_PAGES)
def test_patients_get_403_on_every_phase5_page(data, login, path):
    assert login(data["patient_user"]).get(path).status_code == 403


@pytest.mark.parametrize("path", ("/admin/ops", "/admin/copilot"))
def test_doctors_get_403_on_admin_pages(data, login, path):
    assert login(data["doctor_user"]).get(path).status_code == 403


def test_admin_gets_403_on_doctor_copilot(data, login):
    assert login(data["admin"]).get("/doctor/copilot").status_code == 403


@pytest.mark.parametrize("role,paths", [("doctor_user", ("/doctor/copilot", "/ops/audit-log", "/ops/notifications")),
                                        ("admin", ("/admin/ops", "/admin/copilot", "/ops/audit-log", "/ops/notifications"))])
def test_allowed_roles_see_their_pages(data, login, role, paths):
    client = login(data[role])
    for path in paths:
        assert client.get(path).status_code == 200, path


# ---------- doctor scoping ----------
def test_doctor_cannot_open_another_doctors_brief(data, login):
    assert login(data["doctor_user"]).get(f"/doctor/copilot?brief={data['other_appt']}").status_code == 403


def test_doctor_cannot_close_another_doctors_slot(app, database, data, login):
    other_id, _ = _other_doctor(app, database, data)
    slot_id = _open_slot(app, database, other_id)
    response = _post(login(data["doctor_user"]), f"/doctor/copilot/slots/{slot_id}/close")
    assert response.status_code == 403
    assert _get(database, AvailabilitySlot, slot_id).status == SlotStatus.OPEN


def test_doctor_cannot_request_reschedule_for_another_doctors_patient(app, database, data, login):
    other_id, _ = _other_doctor(app, database, data)
    response = _post(login(data["doctor_user"]), f"/doctor/copilot/appointments/{data['other_appt']}/reschedule-request")
    assert response.status_code == 403


def test_copilot_schedule_shows_only_own_appointments(data, login):
    body = login(data["doctor_user"]).get("/doctor/copilot").get_data(as_text=True)
    assert "Pat Ient" in body
    assert f"brief={data['other_appt']}" not in body


# ---------- confirmation gate ----------
def test_closing_a_slot_needs_confirmation_and_is_audited(app, database, data, login):
    client = login(data["doctor_user"])
    slot_id = _open_slot(app, database, data["doctor"])
    review = _post(client, f"/doctor/copilot/slots/{slot_id}/close")
    assert review.status_code == 200 and "Nothing has been changed yet" in review.get_data(as_text=True)
    assert _get(database, AvailabilitySlot, slot_id).status == SlotStatus.OPEN  # step 1 writes nothing
    assert "SLOT_CLOSED" not in _audit_actions(database)

    done = _post(client, f"/doctor/copilot/slots/{slot_id}/close", confirm_token=_token(review.get_data(as_text=True)))
    assert done.status_code == 302
    assert _get(database, AvailabilitySlot, slot_id).status == SlotStatus.BLOCKED
    assert "SLOT_CLOSED" in _audit_actions(database)


def test_forged_or_reused_tokens_are_rejected(app, database, data, login):
    client = login(data["doctor_user"])
    first, second = _open_slot(app, database, data["doctor"], 26), _open_slot(app, database, data["doctor"], 27)
    token = _token(_post(client, f"/doctor/copilot/slots/{first}/close").get_data(as_text=True))
    assert _post(client, f"/doctor/copilot/slots/{first}/close", confirm_token="forged").status_code == 403
    assert _post(client, f"/doctor/copilot/slots/{second}/close", confirm_token=token).status_code == 403  # other target
    assert _post(client, f"/doctor/copilot/slots/{first}/reopen", confirm_token=token).status_code == 403  # other action
    assert _get(database, AvailabilitySlot, second).status == SlotStatus.OPEN


def test_token_of_one_user_does_not_work_for_another(app, database, data, login):
    other_id, other_identity = _other_doctor(app, database, data)
    slot_id = _open_slot(app, database, other_id)
    token = _token(_post(login(other_identity), f"/doctor/copilot/slots/{slot_id}/close").get_data(as_text=True))
    assert _post(login(data["doctor_user"]), f"/doctor/copilot/slots/{slot_id}/close",
                 confirm_token=token).status_code == 403
    assert _get(database, AvailabilitySlot, slot_id).status == SlotStatus.OPEN


def test_reschedule_request_queues_notice_without_moving_the_appointment(database, data, login):
    client = login(data["doctor_user"])
    url = f"/doctor/copilot/appointments/{data['future_appt']}/reschedule-request"
    token = _token(_post(client, url).get_data(as_text=True))
    assert _post(client, url, confirm_token=token).status_code == 302
    database.session.expire_all()
    notices = database.session.execute(select(Notification).where(
        Notification.appointment_id == data["future_appt"])).scalars().all()
    assert [n.type for n in notices] == [NotificationType.SCHEDULE_CHANGED]
    assert _get(database, Appointment, data["future_appt"]).status == AppointmentStatus.BOOKED
    assert "RESCHEDULE_REQUESTED" in _audit_actions(database)


def test_confirmation_tokens_expire():
    from backend.models import Actor
    from backend.models.exceptions import ConflictException
    actor = Actor.of(1, Role.DOCTOR)
    gate = ConfirmationGate("secret", max_age=-1)
    with pytest.raises(ConflictException):
        gate.verify(gate.issue(actor, "slot.close", 5), actor, "slot.close", 5)


# ---------- pre-visit brief and protocol lookup ----------
def test_brief_flags_no_shows_and_never_shows_a_diagnosis(app, database, data, login):
    with app.app_context(), database.transaction():
        _get(database, Appointment, data["past_appt"]).status = AppointmentStatus.NO_SHOW
    body = login(data["doctor_user"]).get(f"/doctor/copilot?brief={data['future_appt']}").get_data(as_text=True)
    assert "1 previous no-show(s) with you" in body
    assert "stores no diagnoses or clinical notes" in body


def test_protocol_lookup_marks_unverified_and_cites_sources(data, login):
    doctor = login(data["doctor_user"])
    empty = doctor.get("/doctor/copilot?q=insurance+cards").get_data(as_text=True)
    assert "Not verified in documents" in empty  # nothing published yet
    _publish(login(data["admin"]))
    found = doctor.get("/doctor/copilot?q=insurance+cards").get_data(as_text=True)
    assert "Cancellation policy v1" in found and "Cited source" in found


# ---------- admin pre-checks and actions ----------
def test_specialty_precheck_warns_about_future_appointments(data, login):
    body = login(data["admin"]).get(f"/admin/ops?specialty_id={data['specialty']}").get_data(as_text=True)
    assert "1 upcoming booked appointment(s) depend on this specialty" in body
    assert "cannot be deactivated here" in body


def test_doctor_deactivation_shows_precheck_then_needs_confirmation(database, data, login):
    client = login(data["admin"])
    url = f"/admin/ops/doctors/{data['doctor']}/deactivate"
    review = _post(client, url).get_data(as_text=True)
    assert "1 upcoming booked appointment(s) stay booked" in review
    assert _get(database, Doctor, data["doctor"]).is_active is True
    assert _post(client, url, confirm_token=_token(review)).status_code == 302
    assert _get(database, Doctor, data["doctor"]).is_active is False
    assert "DOCTOR_DEACTIVATED" in _audit_actions(database)


def test_admin_cannot_touch_doctors_of_another_clinic(app, database, data, login):
    with app.app_context(), database.transaction():
        user = _save(database, User(email="doc-b@test.local", password_hash=User.hash_password("test-password-1"),
                                    role=Role.DOCTOR, status=AccountStatus.ACTIVE, failed_logins=0))
        doctor = _save(database, Doctor(user_id=user.user_id, clinic_id=data["clinic_b"], specialty_id=data["specialty"],
                                        full_name="Doctor B", is_active=True))
        doctor_id = doctor.doctor_id
    client = login(data["admin"])
    assert _post(client, f"/admin/ops/doctors/{doctor_id}/deactivate").status_code == 404
    assert client.get(f"/admin/ops?absence_doctor={doctor_id}").status_code == 404
    assert _get(database, Doctor, doctor_id).is_active is True


def test_absence_notice_previews_then_notifies_patients(database, data, login):
    client = login(data["admin"])
    appointment = _get(database, Appointment, data["future_appt"])
    future_day = to_local(appointment.slot.starts_at, "Africa/Cairo").strftime("%Y-%m-%d")  # clinic A's local day
    page = client.get(f"/admin/ops?absence_doctor={data['doctor']}&absence_date={future_day}").get_data(as_text=True)
    assert "Waitlist" in page and "Not configured" in page
    url = f"/admin/ops/absence/{data['doctor']}"
    review = _post(client, url, date=future_day)
    assert review.status_code == 200 and "Patients to notify: 1" in review.get_data(as_text=True)
    assert _post(client, url, confirm_token=_token(review.get_data(as_text=True))).status_code == 302
    database.session.expire_all()
    assert database.session.execute(select(Notification).where(
        Notification.type == NotificationType.SCHEDULE_CHANGED)).scalars().first() is not None
    assert "ABSENCE_NOTICE_QUEUED" in _audit_actions(database)


# ---------- support queue (approval gate) and RAG governance ----------
def test_support_reply_needs_approval_and_resolves_the_request(app, database, data, login):
    app.config["DEFAULT_CLINIC_ID"] = data["clinic_a"]
    admin, patient = login(data["admin"]), login(data["patient_user"])
    _publish(admin)
    patient.post("/api/v1/chat/messages", json={"question": "Which insurance do you accept?"}, headers=API_HEADERS)
    assert patient.post("/api/v1/chat/handoff", headers=API_HEADERS).status_code == 201
    queue = admin.get("/admin/copilot").get_data(as_text=True)
    assert "Which insurance do you accept?" in queue and "AXA and Allianz" in queue  # extractive draft, no API key

    handoff_id = database.session.execute(select(HandoffRequest.handoff_id)).scalar_one()
    url = f"/admin/copilot/handoffs/{handoff_id}/reply"
    review = _post(admin, url).get_data(as_text=True)
    assert "Reply to send" in review
    assert _get(database, HandoffRequest, handoff_id).status == HandoffStatus.OPEN  # nothing sent yet
    assert _post(admin, url, confirm_token=_token(review), reply="We accept AXA and Allianz.").status_code == 302
    assert _get(database, HandoffRequest, handoff_id).status == HandoffStatus.RESOLVED
    staff = database.session.execute(select(ChatMessage).where(ChatMessage.sender == Sender.STAFF)).scalars().all()
    assert [m.content for m in staff] == ["We accept AXA and Allianz."]
    assert "SUPPORT_REPLY_SENT" in _audit_actions(database)


def test_medical_requests_are_escalated_without_ai_draft(app, data, login):
    app.config["DEFAULT_CLINIC_ID"] = data["clinic_a"]
    admin, patient = login(data["admin"]), login(data["patient_user"])
    _publish(admin)
    patient.post("/api/v1/chat/messages", json={"question": "What dose of antibiotics should I take?"}, headers=API_HEADERS)
    patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    body = admin.get("/admin/copilot").get_data(as_text=True)
    assert "Escalate · medical" in body and "No AI draft" in body


def test_unanswered_questions_are_logged_for_governance(app, data, login):
    app.config["DEFAULT_CLINIC_ID"] = data["clinic_a"]
    admin, patient = login(data["admin"]), login(data["patient_user"])
    _publish(admin)
    patient.post("/api/v1/chat/messages", json={"question": "Do you have wheelchair access?"}, headers=API_HEADERS)
    assert "Do you have wheelchair access?" in admin.get("/admin/copilot").get_data(as_text=True)


def test_admin_of_another_clinic_sees_no_patient_chats(app, data, login):
    app.config["DEFAULT_CLINIC_ID"] = data["clinic_b"]
    body = login(data["admin"]).get("/admin/copilot").get_data(as_text=True)
    assert "support queue and query log are empty" in body


# ---------- audit log and notifications ----------
def test_audit_log_is_scoped(app, database, data, login):
    other_id, other_identity = _other_doctor(app, database, data)
    with app.app_context(), database.transaction():
        for user_id, action in ((data["doctor_user"][0], "MY_ACTION"), (other_identity[0], "COLLEAGUE_ACTION")):
            _save(database, AuditEvent(actor_user_id=user_id, action=action, resource_type="doctor", resource_id=1,
                                       request_id="test-request-1", created_at=utcnow()))
    doctor_view = login(data["doctor_user"]).get("/ops/audit-log").get_data(as_text=True)
    assert "MY_ACTION" in doctor_view and "COLLEAGUE_ACTION" not in doctor_view
    admin_view = login(data["admin"]).get("/ops/audit-log").get_data(as_text=True)
    assert "MY_ACTION" in admin_view and "COLLEAGUE_ACTION" in admin_view
    assert "web request" in admin_view


def test_notifications_show_dispatcher_status_and_scope(app, database, data, login):
    with app.app_context(), database.transaction():
        _save(database, Notification(appointment_id=data["other_appt"], recipient_user_id=data["patient_user"][0],
                                     type=NotificationType.REMINDER, channel="EMAIL", status="PENDING", attempts=0))
    doctor_view = login(data["doctor_user"]).get("/ops/notifications").get_data(as_text=True)
    assert "Dispatcher Not configured" not in doctor_view  # Phase 5: NotificationDispatchJob is installed
    assert f"#{data['other_appt']} " not in doctor_view  # another doctor's appointment
    assert f"#{data['other_appt']} " in login(data["admin"]).get("/ops/notifications").get_data(as_text=True)


# ---------- layout ----------
def test_language_toggle_switches_to_rtl(data, login):
    client = login(data["admin"])
    client.get("/lang/ar")
    body = client.get("/admin/ops").get_data(as_text=True)
    assert 'dir="rtl"' in body and 'lang="ar"' in body
    client.get("/lang/xx")  # unknown codes are ignored
    assert 'dir="rtl"' in client.get("/admin/ops").get_data(as_text=True)
    client.get("/lang/en")
    assert 'dir="ltr"' in client.get("/admin/ops").get_data(as_text=True)


def test_phase5_pages_never_contain_credentials(app, data, login):
    password = app.config["SEED_DEFAULT_PASSWORD"]
    for identity, paths in ((data["doctor_user"], ("/doctor/copilot", "/ops/audit-log", "/ops/notifications")),
                            (data["admin"], ("/admin/ops", "/admin/copilot"))):
        client = login(identity)
        for path in paths:
            body = client.get(path).get_data(as_text=True)
            assert password not in body and "test-password-1" not in body and 'type="password"' not in body
