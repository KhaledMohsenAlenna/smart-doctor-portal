"""Contact-admin page: every role can send a ticket into the admin support queue; RBAC, audit, confirmation gate."""
import re

import pytest
from sqlalchemy import select

from backend.models import AuditEvent, ChatStatus, HandoffRequest, HandoffStatus
from conftest import API_HEADERS, CSRF_TOKEN

ROLES = ("patient_user", "doctor_user", "admin")
TICKET = {"category": "appointment", "subject": "Wrong time on my booking", "message": "It shows 10:00 but I booked 11:00."}


def _send(client, **overrides):
    return client.post("/support/contact", data={"csrf_token": CSRF_TOKEN, **TICKET, **overrides})


def _audit_actions(app, database):
    with app.app_context():
        return [event.action for event in database.session.execute(select(AuditEvent)).scalars()]


def _token(body):
    return re.search(r'name="confirm_token" value="([^"]+)"', body).group(1)


@pytest.mark.parametrize("who", ROLES)
def test_every_role_has_the_page_and_nav_link(data, login, who):
    client = login(data[who])
    page = client.get("/support/contact")
    assert page.status_code == 200
    assert 'href="/support/contact"' in client.get("/support/contact").get_data(as_text=True)


def test_anonymous_users_are_sent_to_sign_in_and_api_says_401(app):
    client = app.test_client()
    assert client.get("/support/contact").status_code in (302, 401)
    assert client.get("/api/v1/support/tickets", headers=API_HEADERS).status_code == 401


@pytest.mark.parametrize("who,label", [("patient_user", "Patient"), ("doctor_user", "Doctor"), ("admin", "Clinic Admin")])
def test_ticket_lands_in_the_admin_support_queue_and_is_audited(app, database, data, login, who, label):
    response = _send(login(data[who]))
    assert response.status_code == 302
    queue = login(data["admin"]).get("/admin/copilot").get_data(as_text=True)
    assert "Wrong time on my booking" in queue and "Contact-admin form" in queue and f">{label}<" in queue
    assert "SUPPORT_TICKET_CREATED" in _audit_actions(app, database)


def test_ticket_does_not_take_over_the_patients_assistant_chat(app, database, data, login):
    patient = login(data["patient_user"])
    _send(patient)
    with app.app_context():
        handoff = database.session.execute(select(HandoffRequest)).scalar_one()
        assert handoff.status == HandoffStatus.OPEN
    reply = patient.post("/api/v1/chat/messages", json={"question": "What are the opening hours?"},
                         headers=API_HEADERS)
    assert reply.status_code in (200, 201)  # the assistant still answers: the ticket is not a live chat
    chat = patient.get("/api/v1/chat/messages", headers=API_HEADERS).get_json()["data"]
    assert chat["status"] == ChatStatus.ACTIVE.value
    assert all("Wrong time on my booking" not in message["text"] for message in chat["messages"])


def test_validation_errors_keep_the_typed_text_and_write_nothing(app, database, data, login):
    response = _send(login(data["doctor_user"]), category="", subject="")
    body = response.get_data(as_text=True)
    assert response.status_code == 422 and "Choose a topic." in body and "Write a short subject." in body
    assert "It shows 10:00 but I booked 11:00." in body
    assert "SUPPORT_TICKET_CREATED" not in _audit_actions(app, database)


def test_form_post_needs_the_csrf_token(data, login):
    client = login(data["patient_user"])
    assert client.post("/support/contact", data=TICKET).status_code in (400, 403)


def test_api_creates_and_lists_only_my_tickets(data, login):
    doctor, patient = login(data["doctor_user"]), login(data["patient_user"])
    created = doctor.post("/api/v1/support/tickets", json=TICKET, headers=API_HEADERS)
    assert created.status_code == 201 and created.get_json()["data"]["status"] == "OPEN"
    assert len(doctor.get("/api/v1/support/tickets", headers=API_HEADERS).get_json()["data"]) == 1
    assert patient.get("/api/v1/support/tickets", headers=API_HEADERS).get_json()["data"] == []
    bad = doctor.post("/api/v1/support/tickets", json={**TICKET, "category": "nope"}, headers=API_HEADERS)
    assert bad.status_code == 422


def test_open_ticket_limit(data, login):
    client = login(data["patient_user"])
    for _ in range(5):
        assert client.post("/api/v1/support/tickets", json=TICKET, headers=API_HEADERS).status_code == 201
    assert client.post("/api/v1/support/tickets", json=TICKET, headers=API_HEADERS).status_code == 409


def test_admin_reply_goes_through_the_confirmation_gate_and_shows_on_the_requesters_page(app, database, data, login):
    doctor, admin = login(data["doctor_user"]), login(data["admin"])
    _send(doctor)
    with app.app_context():
        handoff_id = database.session.execute(select(HandoffRequest)).scalar_one().handoff_id
    url = f"/admin/copilot/handoffs/{handoff_id}/reply"
    review = admin.post(url, data={"csrf_token": CSRF_TOKEN})
    body = review.get_data(as_text=True)
    assert review.status_code == 200 and "Contact-admin form" in body and "From: Doctor" in body
    assert "SUPPORT_REPLY_SENT" not in _audit_actions(app, database)  # step 1 writes nothing
    done = admin.post(url, data={"csrf_token": CSRF_TOKEN, "confirm_token": _token(body),
                                 "reply": "Fixed: your booking is at 11:00."})
    assert done.status_code == 302 and "SUPPORT_REPLY_SENT" in _audit_actions(app, database)
    page = doctor.get("/support/contact").get_data(as_text=True)
    assert "Fixed: your booking is at 11:00." in page and "Resolved" in page


def test_non_admins_still_cannot_open_the_queue_or_reply(data, login):
    for who in ("patient_user", "doctor_user"):
        client = login(data[who])
        assert client.get("/admin/copilot").status_code == 403
        assert client.post("/admin/copilot/handoffs/1/reply", data={"csrf_token": CSRF_TOKEN}).status_code == 403


def test_contact_page_in_arabic_is_rtl_with_translated_labels(data, login):
    client = login(data["patient_user"])
    client.get("/lang/ar")
    page = client.get("/support/contact").get_data(as_text=True)
    assert 'dir="rtl"' in page and "تواصل مع الإدارة" in page and "طلباتي" in page
