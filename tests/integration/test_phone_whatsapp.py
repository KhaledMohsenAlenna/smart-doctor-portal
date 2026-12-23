"""Phase B: phone-first sign-in (OTP, claiming desk records) and two-way WhatsApp / SMS replies.

The sandbox number comes from TEST_WHATSAPP_TO (default +201025687330, see .env.example); nothing is sent to it:
every sender here is the in-memory console outbox.
"""
import hashlib
import hmac
import json
import multiprocessing
import os
import re
from datetime import timedelta

import pytest
from sqlalchemy import func, select

import pg_race
import pg_support
from backend.adapters.notify import ConsoleSender, senders_for
from backend.controllers.webhook_controller import twilio_signature
from backend.models import (Actor, Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot, BookingChannel,
                            Channel, DeliveryStatus, InboundMessage, MessagePrompt, Notification, NotificationType,
                            OtpCode, OtpPurpose, OutboundMessage, Patient, PromptKind, Role, SlotStatus, SupportStaff, User,
                            WaitlistEntry, WaitlistStatus, utcnow)
from backend.models.exceptions import ValidationException
from backend.services.booking_service import BookingService
from backend.services.messaging import (ReplyService, build_phone_message, no_show_metrics, reply_intent,
                                        window_open)
from backend.services.notification_service import NotificationService
from backend.services.otp_service import OtpService
from backend.services.phone import looks_like_phone, mask_phone, normalize_phone
from backend.services.waitlist_service import WaitlistService
from conftest import API_HEADERS, CSRF_TOKEN, _save, _user

SANDBOX_PHONE = normalize_phone(os.environ.get("TEST_WHATSAPP_TO", "+201025687330"))
SANDBOX_LOCAL = "0" + SANDBOX_PHONE[3:]  # 01025687330
APP_SECRET = "test-app-secret"


# ---------- helpers ----------
@pytest.fixture
def reception(app, database, data):
    with app.app_context(), database.transaction():
        user = _user(database, "front@test.local", Role.SUPPORT)
        _save(database, SupportStaff(user_id=user.user_id, clinic_id=data["clinic_a"], full_name="Front Desk"))
        return (user.user_id, Role.SUPPORT, data["clinic_a"])


@pytest.fixture
def whatsapp(app):
    """A console WhatsApp sender (testing config has none) plus webhook secrets."""
    sender = ConsoleSender(Channel.WHATSAPP)
    senders_for(app)[Channel.WHATSAPP] = sender
    app.config.update(WHATSAPP_APP_SECRET=APP_SECRET, WHATSAPP_VERIFY_TOKEN="verify-me",
                      PUBLIC_BASE_URL="https://clinic.example")
    return sender


def _csrf(client):
    """Signing in rotates the session (and its CSRF token): tests put the known token back."""
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return client


def _sms(app):
    return senders_for(app)[Channel.SMS].outbox


def _code(outbox):
    return re.search(r"\b(\d{6})\b", outbox[-1].body).group(1)


def _desk_patient(app, login, reception, phone=SANDBOX_LOCAL, name="Desk Patient"):
    client = login(reception)
    response = client.post("/reception/patients", data={"csrf_token": CSRF_TOKEN, "full_name": name, "phone": phone,
                                                        "language": "ar", "consent_verbal": "yes"})
    assert response.status_code == 302


def _give_phone(app, database, user_id, phone=SANDBOX_PHONE, verified=True):
    with app.app_context(), database.transaction():
        user = database.session.get(User, user_id)
        user.phone_e164 = phone
        user.phone_verified_at = utcnow() if verified else None


def _appointment(app, database, data, hours):
    with app.app_context(), database.transaction():
        patient = database.session.execute(select(Patient).where(
            Patient.user_id == data["patient_user"][0])).scalar_one()
        start = utcnow().replace(microsecond=0) + timedelta(hours=hours)
        slot = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=start,
                                                ends_at=start + timedelta(minutes=30), status=SlotStatus.BOOKED,
                                                version=1))
        appointment = _save(database, Appointment(patient_id=patient.patient_id, slot_id=slot.slot_id,
                                                  status=AppointmentStatus.BOOKED, reschedule_count=0,
                                                  created_at=utcnow()))
        return appointment.appointment_id


def _send_reminder(app, database, appointment_id, user_id, template=True):
    """Queues and dispatches a WhatsApp REMINDER; returns the prompt (or None when it was skipped)."""
    app.config.update(NOTIFY_DEFAULT_CHANNELS="WHATSAPP",
                      WHATSAPP_TEMPLATE_REMINDER="appointment_reminder" if template else "")
    with app.app_context():
        service = NotificationService(database, app.config, senders_for(app))
        with database.transaction():
            service.queue(appointment_id, user_id, NotificationType.REMINDER)
        result = service.dispatch_due()
        prompt = database.session.execute(select(MessagePrompt).where(
            MessagePrompt.appointment_id == appointment_id)).scalars().first()
        return result, prompt


def _meta_body(message_id, text=None, payload=None, sender=SANDBOX_PHONE):
    message = {"id": message_id, "from": sender.lstrip("+"), "timestamp": "1"}
    if payload:
        message.update(type="button", button={"payload": payload, "text": text or ""})
    else:
        message.update(type="text", text={"body": text})
    return json.dumps({"object": "whatsapp_business_account",
                       "entry": [{"changes": [{"field": "messages", "value": {"messages": [message]}}]}]}).encode()


def _post_meta(client, body, secret=APP_SECRET):
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhooks/whatsapp", data=body, content_type="application/json",
                       headers={"X-Hub-Signature-256": signature})


# ---------- phone numbers ----------
@pytest.mark.parametrize("raw, expected", [
    ("01025687330", "+201025687330"), ("0102 568 7330", "+201025687330"), ("+20 102 568 7330", "+201025687330"),
    ("00201025687330", "+201025687330"), ("whatsapp:+201025687330", "+201025687330"),
    ("٠١٠٢٥٦٨٧٣٣٠", "+201025687330"), ("+447700900123", "+447700900123"),
    ("0225551234", None), ("12345", None), ("", None), (None, None), ("abc", None),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


def test_phone_helpers_mask_and_detect():
    assert looks_like_phone("0102 568 7330") and not looks_like_phone("me@test.local")
    masked = mask_phone("+201025687330")
    assert masked.endswith("30") and "5687" not in masked


def test_sandbox_number_comes_from_the_environment():
    assert SANDBOX_PHONE == normalize_phone(os.environ.get("TEST_WHATSAPP_TO", "+201025687330"))


# ---------- one-time codes ----------
def test_otp_is_hashed_single_use_and_replaced_by_a_newer_code(app, database):
    with app.app_context():
        service = OtpService(database, app.config, senders_for(app))
        service.issue(SANDBOX_LOCAL, OtpPurpose.LOGIN)
        first = _code(_sms(app))
        record = database.session.execute(select(OtpCode)).scalar_one()
        assert first not in record.code_hash and len(record.code_hash) == 64 and record.channel == Channel.SMS
        service.issue(SANDBOX_LOCAL, OtpPurpose.LOGIN)
        second = _code(_sms(app))
        if first != second:
            with pytest.raises(ValidationException):
                service.verify(SANDBOX_LOCAL, OtpPurpose.LOGIN, first)  # only the newest code works
        assert service.verify(SANDBOX_LOCAL, OtpPurpose.LOGIN, second).phone_e164 == SANDBOX_PHONE
        with pytest.raises(ValidationException):
            service.verify(SANDBOX_LOCAL, OtpPurpose.LOGIN, second)  # single use


def test_otp_expires_and_is_bound_to_its_purpose(app, database):
    with app.app_context():
        service = OtpService(database, app.config, senders_for(app))
        now = utcnow()
        service.issue(SANDBOX_PHONE, OtpPurpose.LOGIN, now=now)
        code = _code(_sms(app))
        with pytest.raises(ValidationException):
            service.verify(SANDBOX_PHONE, OtpPurpose.VERIFY_PHONE, code)
        with pytest.raises(ValidationException):
            service.verify(SANDBOX_PHONE, OtpPurpose.LOGIN, code, now=now + timedelta(seconds=301))


def test_otp_is_burnt_after_too_many_wrong_attempts(app, database):
    with app.app_context():
        service = OtpService(database, app.config, senders_for(app))
        service.issue(SANDBOX_PHONE, OtpPurpose.LOGIN)
        code = _code(_sms(app))
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            with pytest.raises(ValidationException):
                service.verify(SANDBOX_PHONE, OtpPurpose.LOGIN, wrong)
        with pytest.raises(ValidationException):
            service.verify(SANDBOX_PHONE, OtpPurpose.LOGIN, code)  # right code, but burnt
        record = database.session.execute(select(OtpCode)).scalar_one()
        assert record.attempts == 5 and record.used_at is not None


def test_otp_needs_an_approved_template_on_whatsapp_and_is_burnt_when_undeliverable(app, database, whatsapp):
    app.config.update(OTP_CHANNELS="WHATSAPP")
    with app.app_context():
        service = OtpService(database, app.config, senders_for(app))
        from backend.services.otp_service import OtpDeliveryException
        with pytest.raises(OtpDeliveryException):
            service.issue(SANDBOX_PHONE, OtpPurpose.LOGIN)
        assert database.session.execute(select(OtpCode)).scalar_one().used_at is not None
        app.config["WHATSAPP_TEMPLATE_OTP"] = "login_code"
        service.issue(SANDBOX_PHONE, OtpPurpose.LOGIN)
        message = whatsapp.outbox[-1]
        assert message.template.name == "login_code" and message.template.params == [_code(whatsapp.outbox)]
        assert message.template.url_button == message.template.params[0]


def test_code_requests_are_throttled_per_number_and_per_ip(app, database, data):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    for _ in range(3):
        assert client.post("/login/code", data={"csrf_token": CSRF_TOKEN, "phone": SANDBOX_LOCAL}).status_code == 302
    assert client.post("/login/code", data={"csrf_token": CSRF_TOKEN, "phone": SANDBOX_LOCAL}).status_code == 429
    for index in range(6):  # other numbers: 10 sends per IP per hour in total (the refused one counted too)
        number = f"010000000{index:02d}"
        assert client.post("/login/code", data={"csrf_token": CSRF_TOKEN, "phone": number}).status_code == 302
    assert client.post("/login/code", data={"csrf_token": CSRF_TOKEN, "phone": "01111111111"}).status_code == 429


def test_code_request_answers_the_same_for_unknown_numbers_and_sends_nothing(app, database, data):
    before = len(_sms(app))
    response = app.test_client().post("/api/v1/auth/otp/request", json={"phone": "01222222222"},
                                      headers=API_HEADERS)
    assert response.status_code == 202 and len(_sms(app)) == before
    with app.app_context():
        assert database.session.execute(select(func.count(OtpCode.otp_id))).scalar() == 0


# ---------- claiming a desk-registered record ----------
def test_desk_patient_claims_the_record_with_a_code_and_passes_the_consent_gate(app, database, data, login,
                                                                              reception):
    _desk_patient(app, login, reception)
    with app.app_context():
        user = database.session.execute(select(User).where(User.phone_e164 == SANDBOX_PHONE)).scalar_one()
        assert user.email is None and not user.has_usable_password and user.phone_verified_at is None
        user_id = user.user_id
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    # a password sign-in is impossible: there is none
    failed = client.post("/login", data={"csrf_token": CSRF_TOKEN, "identifier": SANDBOX_LOCAL, "password": "x"})
    assert failed.status_code == 401
    assert client.post("/login/code", data={"csrf_token": CSRF_TOKEN, "phone": SANDBOX_LOCAL}).status_code == 302
    sms = _sms(app)[-1]
    assert sms.to == SANDBOX_PHONE and sms.channel == Channel.SMS
    page = client.get("/login/code/verify").get_data(as_text=True)
    assert SANDBOX_LOCAL not in page and SANDBOX_PHONE not in page  # masked on screen
    wrong = client.post("/login/code/verify", data={"csrf_token": CSRF_TOKEN, "code": "999999"
                                                    if _code(_sms(app)) != "999999" else "888888"})
    assert wrong.status_code == 422
    response = client.post("/login/code/verify", data={"csrf_token": CSRF_TOKEN, "code": _code(_sms(app))})
    assert response.status_code == 302
    _csrf(client)
    home = client.get("/", follow_redirects=False)
    assert "/privacy/consent" not in home.headers.get("Location", "")  # verbal consent at the desk counts
    with app.app_context():
        user = database.session.get(User, user_id)
        assert user.phone_verified_at is not None and user.contact_verified
        actions = database.session.execute(select(AuditEvent.action).where(AuditEvent.actor_user_id == user_id)
                                           ).scalars().all()
        assert "ACCOUNT_CLAIMED" in actions
    # the claimed account chooses a password without a current one, then signs in with mobile + password
    assert "current_password" not in client.get("/account/password").get_data(as_text=True)
    saved = client.post("/account/password", data={"csrf_token": CSRF_TOKEN, "password": "Phone-pass-2026",
                                                   "confirm_password": "Phone-pass-2026"})
    assert saved.status_code == 302
    fresh = app.test_client()
    with fresh.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    signed_in = fresh.post("/login", data={"csrf_token": CSRF_TOKEN, "identifier": "0102 568 7330",
                                           "password": "Phone-pass-2026"})
    assert signed_in.status_code == 302


def test_second_code_sign_in_is_not_a_claim(app, database, data, login, reception):
    _desk_patient(app, login, reception)
    for expected in ("ACCOUNT_CLAIMED", "LOGIN_CODE_SUCCEEDED"):
        response = app.test_client().post("/api/v1/auth/otp/request", json={"phone": SANDBOX_LOCAL},
                                          headers=API_HEADERS)
        assert response.status_code == 202
        client = app.test_client()
        verified = client.post("/api/v1/auth/otp/verify", json={"phone": SANDBOX_LOCAL, "code": _code(_sms(app))},
                               headers=API_HEADERS)
        assert verified.status_code == 200 and verified.get_json()["data"]["claimed"] is (
            expected == "ACCOUNT_CLAIMED")
        with app.app_context():
            last = database.session.execute(select(AuditEvent).order_by(AuditEvent.event_id.desc())).scalars().first()
            assert last.action == expected


# ---------- phone-first registration ----------
def _register(client, **fields):
    form = {"csrf_token": CSRF_TOKEN, "full_name": "Mona Mobile", "password": "Mona-pass-2026",
            "confirm_password": "Mona-pass-2026", "accept_privacy": "yes", "accept_health_data": "yes", **fields}
    return client.post("/register", data=form)


def test_register_with_a_mobile_only_then_verify_it_before_booking(app, database, data):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    response = _register(client, phone=SANDBOX_LOCAL)
    assert response.status_code == 302 and response.headers["Location"].endswith("/verify-phone")
    _csrf(client)
    with app.app_context():
        user = database.session.execute(select(User).where(User.phone_e164 == SANDBOX_PHONE)).scalar_one()
        assert user.email is None and user.phone_verified_at is None and not user.contact_verified
        user_id = user.user_id
    assert "Confirm your mobile number" in client.get("/doctors").get_data(as_text=True)
    with app.app_context(), database.transaction():
        slot = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=utcnow() + timedelta(days=2),
                                                ends_at=utcnow() + timedelta(days=2, minutes=30),
                                                status=SlotStatus.OPEN, version=0))
        slot_id = slot.slot_id
    blocked = client.post("/api/v1/appointments", json={"slot_id": slot_id}, headers=API_HEADERS)
    assert blocked.status_code in (403, 409) and "mobile" in blocked.get_json()["error"]["message"]
    assert client.post("/verify-phone", data={"csrf_token": CSRF_TOKEN, "code": _code(_sms(app))}).status_code == 302
    with app.app_context():
        assert database.session.get(User, user_id).phone_verified_at is not None
    booked = client.post("/api/v1/appointments", json={"slot_id": slot_id}, headers=API_HEADERS)
    assert booked.status_code == 201


def test_registering_a_number_the_desk_already_has_points_to_code_sign_in(app, database, data, login, reception):
    _desk_patient(app, login, reception)
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    response = _register(client, phone="+20 102 568 7330", email="mona@test.local")
    page = response.get_data(as_text=True)
    assert response.status_code == 409 and "/login/code" in page
    with app.app_context():
        assert database.session.execute(select(func.count(User.user_id)).where(
            User.phone_e164 == SANDBOX_PHONE)).scalar() == 1


def test_register_needs_an_email_or_a_mobile(app, database, data):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    assert _register(client).status_code == 422


def test_password_change_needs_the_current_password_for_accounts_that_have_one(app, database, data, login):
    client = login(data["patient_user"])
    assert "current_password" in client.get("/account/password").get_data(as_text=True)
    refused = client.post("/account/password", data={"csrf_token": CSRF_TOKEN, "current_password": "nope",
                                                     "password": "New-pass-2026", "confirm_password": "New-pass-2026"})
    assert refused.status_code == 422


def test_password_less_account_exports_its_data_with_a_reauth_code(app, database, data, login, reception):
    _desk_patient(app, login, reception)
    with app.app_context():
        user = database.session.execute(select(User).where(User.phone_e164 == SANDBOX_PHONE)).scalar_one()
        identity = (user.user_id, Role.PATIENT, None)
    client = login(identity)
    assert "Send me a code" in client.get("/account/privacy").get_data(as_text=True)
    assert client.post("/account/privacy/code", data={"csrf_token": CSRF_TOKEN}).status_code == 302
    code = _code(_sms(app))
    response = client.post("/account/privacy/export", data={"csrf_token": CSRF_TOKEN, "password": code})
    assert response.status_code == 200
    exported = json.loads(response.get_data(as_text=True))
    assert exported["account"]["mobile"] == SANDBOX_PHONE
    again = client.post("/account/privacy/export", data={"csrf_token": CSRF_TOKEN, "password": code})
    assert again.status_code != 200  # the code was used


# ---------- outbound: templates and the 24-hour window ----------
def test_whatsapp_outside_the_window_needs_a_template_and_inside_may_be_free_text(app, database, whatsapp):
    now = utcnow()
    with app.app_context():
        session = database.session
        message, reason = build_phone_message(app.config, session, Channel.WHATSAPP, SANDBOX_PHONE, "Hi", "REMINDER",
                                              "en", now=now)
        assert message is None and reason == "template_not_configured"
        app.config["WHATSAPP_TEMPLATE_REMINDER"] = "appointment_reminder"
        app.config["WHATSAPP_TEMPLATE_LANG_AR"] = "ar_EG"
        message, _ = build_phone_message(app.config, session, Channel.WHATSAPP, SANDBOX_PHONE, "Hi", "REMINDER", "ar",
                                         params=("a", "b"), buttons=("P1:1", "P1:2"), now=now)
        assert message.template.name == "appointment_reminder" and message.template.language == "ar_EG"
        assert message.template.buttons == ["P1:1", "P1:2"]
        with database.transaction():
            session.add(InboundMessage(provider="META", provider_message_id="wamid.window", channel=Channel.WHATSAPP,
                                       from_phone=SANDBOX_PHONE, reply="OTHER", outcome="help",
                                       received_at=now - timedelta(hours=2)))
        assert window_open(session, SANDBOX_PHONE, now) and not window_open(session, SANDBOX_PHONE,
                                                                             now + timedelta(hours=23))
        message, _ = build_phone_message(app.config, session, Channel.WHATSAPP, SANDBOX_PHONE, "Hi", "REMINDER",
                                         "en", now=now)
        assert message.template is None and message.body == "Hi"
        sms, _ = build_phone_message(app.config, session, Channel.SMS, SANDBOX_PHONE, "Hi", "REMINDER", "en", now=now)
        assert sms.template is None


def test_reminder_without_an_approved_template_is_skipped_not_sent(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0])
    result, prompt = _send_reminder(app, database, data["future_appt"], data["patient_user"][0], template=False)
    assert result["failed"] == 1 and prompt is None and not whatsapp.outbox
    with app.app_context():
        notification = database.session.execute(select(Notification)).scalars().first()
        assert notification.last_error == "template_not_configured"


def test_reminder_uses_the_template_with_quick_reply_buttons(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0])
    result, prompt = _send_reminder(app, database, data["future_appt"], data["patient_user"][0])
    assert result["sent"] == 1 and prompt is not None
    message = whatsapp.outbox[-1]
    assert message.to == SANDBOX_PHONE and message.template.name == "appointment_reminder"
    assert message.template.buttons == [f"P{prompt.prompt_id}:1", f"P{prompt.prompt_id}:2"]
    assert message.template.params[1] == "Doctor One"
    with app.app_context():
        notification = database.session.execute(select(Notification)).scalars().first()
        assert notification.provider_message_id.startswith("console-whatsapp-")
        assert database.session.get(MessagePrompt, prompt.prompt_id).provider_message_id == \
            notification.provider_message_id


# ---------- inbound webhooks ----------
def test_meta_handshake_needs_the_verify_token(app, whatsapp):
    client = app.test_client()
    ok = client.get("/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=verify-me&hub.challenge=42")
    assert ok.status_code == 200 and ok.get_data(as_text=True) == "42"
    assert client.get("/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=bad&hub.challenge=1").status_code == 403


def test_webhooks_refuse_unsigned_requests_and_answer_503_when_unconfigured(app, database, data):
    client = app.test_client()
    body = _meta_body("wamid.1", "1")
    app.config["WHATSAPP_APP_SECRET"] = None
    assert _post_meta(client, body).status_code == 503
    app.config["WHATSAPP_APP_SECRET"] = APP_SECRET
    assert client.post("/webhooks/whatsapp", data=body, content_type="application/json").status_code == 403
    assert _post_meta(client, body, secret="wrong").status_code == 403
    tampered = body.replace(b'"1"', b'"2"')
    signature = "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert client.post("/webhooks/whatsapp", data=tampered, content_type="application/json",
                       headers={"X-Hub-Signature-256": signature}).status_code == 403
    with app.app_context():
        assert database.session.execute(select(func.count(InboundMessage.inbound_id))).scalar() == 0


def test_reply_1_confirms_the_visit_once_even_when_the_provider_retries(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0], verified=False)
    _, prompt = _send_reminder(app, database, data["future_appt"], data["patient_user"][0])
    client = app.test_client()
    body = _meta_body("wamid.confirm", text="Confirm", payload=f"P{prompt.prompt_id}:1")
    assert _post_meta(client, body).status_code == 200
    assert _post_meta(client, body).status_code == 200  # Meta retries: applied once
    with app.app_context():
        appointment = database.session.get(Appointment, data["future_appt"])
        assert appointment.status == AppointmentStatus.BOOKED and appointment.confirmed_at is not None
        assert appointment.confirmation_channel == "WHATSAPP"
        assert database.session.execute(select(func.count(InboundMessage.inbound_id))).scalar() == 1
        assert database.session.execute(select(func.count(AuditEvent.event_id)).where(
            AuditEvent.action == "APPOINTMENT_CONFIRMED")).scalar() == 1
        assert database.session.get(User, data["patient_user"][0]).phone_verified_at is not None
        answer = database.session.execute(select(OutboundMessage)).scalar_one()
        assert answer.kind == "REPLY_CONFIRMED" and "confirmed" in answer.body and answer.to_phone == SANDBOX_PHONE
        assert ReplyService(database, app.config, senders_for(app)).dispatch_outbound()["sent"] == 1
    assert whatsapp.outbox[-1].template is None and "confirmed" in whatsapp.outbox[-1].body  # inside the window


def test_typed_2_cancels_and_the_freed_time_goes_to_the_waitlist(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0])
    appointment_id = _appointment(app, database, data, 48)
    _send_reminder(app, database, appointment_id, data["patient_user"][0])
    with app.app_context(), database.transaction():
        waiter = _user(database, "waiter@test.local", Role.PATIENT)
        _save(database, Patient(user_id=waiter.user_id, full_name="Wait Er"))
    with app.app_context():
        actor = Actor.of(waiter.user_id, Role.PATIENT, None)
        WaitlistService(database, app.config).join(actor, BookingService(database, app.config).patient_for(actor),
                                                   data["doctor"])
    assert _post_meta(app.test_client(), _meta_body("wamid.cancel", text="٢")).status_code == 200
    with app.app_context():
        appointment = database.session.get(Appointment, appointment_id)
        assert appointment.status == AppointmentStatus.CANCELLED
        offer = database.session.execute(select(WaitlistEntry)).scalar_one()
        assert offer.status == WaitlistStatus.OFFERED and offer.offered_slot_id == appointment.slot_id
        assert database.session.execute(select(InboundMessage.outcome)).scalar_one() == "cancelled"


def test_cancel_reply_inside_the_cancellation_window_is_refused_politely(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0])
    _send_reminder(app, database, data["future_appt"], data["patient_user"][0])  # starts in 3 hours
    assert _post_meta(app.test_client(), _meta_body("wamid.late", text="2")).status_code == 200
    with app.app_context():
        assert database.session.get(Appointment, data["future_appt"]).status == AppointmentStatus.BOOKED
        inbound = database.session.execute(select(InboundMessage)).scalar_one()
        assert inbound.outcome == "too_late"
        assert database.session.execute(select(OutboundMessage.kind)).scalar_one() == "REPLY_TOO_LATE"


def test_other_text_and_strangers_get_no_action(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0])
    _send_reminder(app, database, data["future_appt"], data["patient_user"][0])
    client = app.test_client()
    assert _post_meta(client, _meta_body("wamid.hello", text="what time is it?")).status_code == 200
    assert _post_meta(client, _meta_body("wamid.stranger", text="1", sender="+201099999999")).status_code == 200
    with app.app_context():
        outcomes = dict(database.session.execute(select(InboundMessage.provider_message_id, InboundMessage.outcome)
                                                 ).all())
        assert outcomes == {"wamid.hello": "help", "wamid.stranger": "no_prompt"}
        assert database.session.get(Appointment, data["future_appt"]).confirmed_at is None
        assert database.session.execute(select(OutboundMessage.to_phone)).scalars().all() == [SANDBOX_PHONE]


def test_reply_intent_understands_arabic_and_english():
    from backend.models import ReplyIntent

    assert reply_intent("١") == reply_intent("Yes") == reply_intent("تأكيد") == ReplyIntent.CONFIRM
    assert reply_intent("2") == reply_intent("الغاء") == reply_intent("cancel!") == ReplyIntent.CANCEL
    assert reply_intent("12") == reply_intent("") == ReplyIntent.OTHER


def _offer(app, database, data, waiters=2):
    """Waiters join; a blocked slot reopens and is offered to the first one. Returns (slot_id, [(user, entry)])."""
    users = []
    with app.app_context(), database.transaction():
        for index in range(waiters):
            user = _user(database, f"waiter{index}@test.local", Role.PATIENT)
            user.phone_e164 = SANDBOX_PHONE if index == 0 else f"+20100000000{index}"
            _save(database, Patient(user_id=user.user_id, full_name=f"Waiter {index}"))
            users.append(user.user_id)
        start = utcnow().replace(microsecond=0) + timedelta(hours=30)
        slot = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=start,
                                                ends_at=start + timedelta(minutes=30), status=SlotStatus.BLOCKED,
                                                version=0))
        slot_id = slot.slot_id
    with app.app_context():
        booking = BookingService(database, app.config)
        waitlist = WaitlistService(database, app.config, senders_for(app))
        entries = []
        for user_id in users:
            actor = Actor.of(user_id, Role.PATIENT, None)
            entries.append(waitlist.join(actor, booking.patient_for(actor), data["doctor"]).entry_id)
        with database.transaction():
            slot = database.session.get(AvailabilitySlot, slot_id)
            slot.reopen()
            database.session.flush()
            waitlist.offer_slot(slot, utcnow())
        waitlist.dispatch_offers()
    return slot_id, list(zip(users, entries))


def test_waitlist_offer_uses_its_template_and_reply_1_books_by_whatsapp(app, database, data, whatsapp):
    app.config.update(NOTIFY_DEFAULT_CHANNELS="WHATSAPP", WHATSAPP_TEMPLATE_WAITLIST_OFFER="waitlist_offer")
    slot_id, waiters = _offer(app, database, data)
    message = whatsapp.outbox[-1]
    assert message.to == SANDBOX_PHONE and message.template.name == "waitlist_offer"
    payload = message.template.buttons[0]
    assert _post_meta(app.test_client(), _meta_body("wamid.take", text="Book", payload=payload)).status_code == 200
    with app.app_context():
        appointment = database.session.execute(select(Appointment).where(Appointment.slot_id == slot_id)).scalar_one()
        assert appointment.status == AppointmentStatus.BOOKED and appointment.booking_channel == BookingChannel.WHATSAPP
        entry = database.session.get(WaitlistEntry, waiters[0][1])
        assert entry.status == WaitlistStatus.BOOKED
        assert database.session.execute(select(InboundMessage.outcome)).scalar_one() == "offer_booked"


def test_waitlist_offer_reply_2_passes_the_time_to_the_next_patient(app, database, data, whatsapp):
    app.config.update(NOTIFY_DEFAULT_CHANNELS="WHATSAPP", WHATSAPP_TEMPLATE_WAITLIST_OFFER="waitlist_offer")
    slot_id, waiters = _offer(app, database, data)
    assert _post_meta(app.test_client(), _meta_body("wamid.pass", text="2")).status_code == 200
    with app.app_context():
        first = database.session.get(WaitlistEntry, waiters[0][1])
        second = database.session.get(WaitlistEntry, waiters[1][1])
        assert first.status == WaitlistStatus.CANCELLED
        assert second.status == WaitlistStatus.OFFERED and second.offered_slot_id == slot_id


def test_expired_offer_reply_changes_nothing(app, database, data, whatsapp):
    app.config.update(NOTIFY_DEFAULT_CHANNELS="WHATSAPP", WHATSAPP_TEMPLATE_WAITLIST_OFFER="waitlist_offer")
    slot_id, waiters = _offer(app, database, data, waiters=1)
    with app.app_context():
        outcome = ReplyService(database, app.config).handle("META", "wamid.late-offer", Channel.WHATSAPP,
                                                            SANDBOX_PHONE, text="1",
                                                            now=utcnow() + timedelta(hours=2))
        assert outcome == "offer_expired"
        assert database.session.execute(select(Appointment).where(Appointment.slot_id == slot_id)).first() is None


def test_twilio_webhook_checks_the_signature_and_handles_sms(app, database, data):
    app.config.update(TWILIO_AUTH_TOKEN="twilio-token", TWILIO_WEBHOOK_URL="https://clinic.example/webhooks/twilio")
    _give_phone(app, database, data["patient_user"][0])
    with app.app_context(), database.transaction():
        database.session.add(MessagePrompt(phone_e164=SANDBOX_PHONE, channel=Channel.SMS, kind=PromptKind.REMINDER,
                                           appointment_id=data["future_appt"], sent_at=utcnow()))
    params = {"MessageSid": "SM123", "From": SANDBOX_PHONE, "Body": "1"}
    client = app.test_client()
    assert client.post("/webhooks/twilio", data=params, headers={"X-Twilio-Signature": "bad"}).status_code == 403
    good = twilio_signature("twilio-token", "https://clinic.example/webhooks/twilio", params)
    response = client.post("/webhooks/twilio", data=params, headers={"X-Twilio-Signature": good})
    assert response.status_code == 200 and response.mimetype == "text/xml"
    with app.app_context():
        appointment = database.session.get(Appointment, data["future_appt"])
        assert appointment.confirmed_at is not None and appointment.confirmation_channel == "SMS"


def test_outbound_answers_retry_then_fail(app, database, data):
    from backend.adapters.notify import DeliveryError

    class Broken:
        def send(self, message):
            raise DeliveryError("provider_down")

    with app.app_context(), database.transaction():
        database.session.add(OutboundMessage(channel=Channel.SMS, to_phone=SANDBOX_PHONE, kind="REPLY_HELP",
                                             body="Hi", status=DeliveryStatus.PENDING, attempts=0))
    with app.app_context():
        service = ReplyService(database, app.config, {Channel.SMS: Broken()})
        now = utcnow()
        for step in range(OutboundMessage.MAX_ATTEMPTS):
            service.dispatch_outbound(now=now + timedelta(days=step))
        message = database.session.execute(select(OutboundMessage)).scalar_one()
        assert message.status == DeliveryStatus.FAILED and message.last_error == "provider_down"


# ---------- metrics, admin view, erasure ----------
def test_no_show_metrics_compare_confirmed_and_unconfirmed_visits(app, database, data, whatsapp, login):
    _give_phone(app, database, data["patient_user"][0])
    _, prompt = _send_reminder(app, database, data["future_appt"], data["patient_user"][0])
    _post_meta(app.test_client(), _meta_body("wamid.m1", text="1"))
    with app.app_context(), database.transaction():
        past = database.session.get(Appointment, data["past_appt"])
        past.status = AppointmentStatus.NO_SHOW
    with app.app_context():
        metrics = no_show_metrics(database, data["clinic_a"])
    assert metrics["reminders_sent"] == 1 and metrics["confirmed"] == 1 and metrics["confirm_rate"] == 100.0
    assert metrics["visits_unconfirmed"] >= 1 and metrics["no_show_rate_unconfirmed"] > 0
    page = login(data["admin"]).get("/admin/ops").get_data(as_text=True)
    assert 'id="no-show-metrics"' in page and "Confirmed by reply" in page


def test_erasure_removes_messaging_traces_and_the_mobile(app, database, data, whatsapp, login):
    _give_phone(app, database, data["patient_user"][0])
    _send_reminder(app, database, data["future_appt"], data["patient_user"][0])
    _post_meta(app.test_client(), _meta_body("wamid.e1", text="hello"))
    with app.app_context():
        OtpService(database, app.config, senders_for(app)).issue(SANDBOX_PHONE, OtpPurpose.REAUTH)
    client = login(data["patient_user"])
    review = client.post("/account/privacy/delete", data={"csrf_token": CSRF_TOKEN})
    token = re.search(r'name="confirm_token" value="([^"]+)"', review.get_data(as_text=True)).group(1)
    done = client.post("/account/privacy/delete", data={"csrf_token": CSRF_TOKEN, "confirm_token": token,
                                                        "password": "test-password-1"})
    assert done.status_code == 302
    with app.app_context():
        user = database.session.get(User, data["patient_user"][0])
        assert user.phone_e164 is None and user.phone_verified_at is None and user.erased_at is not None
        for model in (InboundMessage, MessagePrompt, OutboundMessage, OtpCode):
            assert database.session.execute(select(func.count()).select_from(model)).scalar() == 0, model


def test_webhooks_need_no_csrf_but_other_posts_still_do(app, database, data, whatsapp):
    response = _post_meta(app.test_client(), _meta_body("wamid.csrf", text="hi"))
    assert response.status_code == 200
    before = len(_sms(app))
    refused = app.test_client().post("/login/code", data={"phone": SANDBOX_LOCAL})
    assert "/login/code/verify" not in refused.headers.get("Location", "") and len(_sms(app)) == before


# ---------- schema (both databases) ----------
def test_a_user_needs_an_email_or_a_mobile_and_a_mobile_belongs_to_one_user(app, database, data):
    from backend.models import AccountStatus
    from backend.models.exceptions import ConflictException

    def user(**fields):
        return User(password_hash="!x", role=Role.PATIENT, status=AccountStatus.ACTIVE, failed_logins=0, **fields)

    with app.app_context():
        with pytest.raises(ConflictException):
            with database.transaction():
                _save(database, user())  # ck_users_identifier
        with database.transaction():
            _save(database, user(phone_e164=SANDBOX_PHONE))
        with pytest.raises(ConflictException):
            with database.transaction():
                _save(database, user(phone_e164=SANDBOX_PHONE))  # uq_users_phone
        with database.transaction():
            database.session.add(InboundMessage(provider="META", provider_message_id="wamid.u", channel=Channel.WHATSAPP,
                                                from_phone=SANDBOX_PHONE, reply="OTHER", outcome="help",
                                                received_at=utcnow()))
        with pytest.raises(ConflictException):
            with database.transaction():
                database.session.add(InboundMessage(provider="META", provider_message_id="wamid.u",
                                                    channel=Channel.WHATSAPP, from_phone=SANDBOX_PHONE, reply="OTHER",
                                                    outcome="help", received_at=utcnow()))


# ---------- PostgreSQL: migration 0006 and real concurrency ----------
needs_pg = pytest.mark.skipif(not pg_support.PG_URL, reason="needs TEST_POSTGRES_URL (PostgreSQL)")


def _race(target, jobs):
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(len(jobs)), context.Queue()
    processes = [context.Process(target=target, args=(pg_support.PG_URL, *job, barrier, results)) for job in jobs]
    for process in processes:
        process.start()
    outcomes = [results.get(timeout=120) for _ in processes]
    for process in processes:
        process.join(timeout=60)
        assert process.exitcode == 0
    return outcomes


@needs_pg
def test_migration_0006_constraints_exist_on_postgresql(app, database):
    from sqlalchemy import text

    with pg_support.engine().connect() as connection:
        assert connection.execute(text("SELECT 1 FROM schema_migrations WHERE version = '0006_phone_whatsapp'")
                                  ).scalar() == 1
        names = set(connection.execute(text("SELECT conname FROM pg_constraint")).scalars()) | \
            set(connection.execute(text("SELECT indexname FROM pg_indexes")).scalars())
        assert {"ck_users_identifier", "uq_users_phone", "uq_inbound_provider_message",
                "ck_appointments_channel"} <= names
        channel_check = connection.execute(text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_appointments_channel'")).scalar()
        assert "WHATSAPP" in channel_check
        nullable = connection.execute(text("SELECT is_nullable FROM information_schema.columns "
                                           "WHERE table_name = 'users' AND column_name = 'email'")).scalar()
        assert nullable == "YES"


@needs_pg
def test_concurrent_duplicate_webhook_deliveries_apply_once(app, database, data, whatsapp):
    _give_phone(app, database, data["patient_user"][0])
    _send_reminder(app, database, data["future_appt"], data["patient_user"][0])
    outcomes = _race(pg_race.reply_worker, [("wamid.race", SANDBOX_PHONE)] * 4)
    assert sorted(outcome for _, outcome in outcomes) == ["confirmed", "duplicate", "duplicate", "duplicate"]
    with app.app_context():
        assert database.session.execute(select(func.count(InboundMessage.inbound_id))).scalar() == 1
        assert database.session.execute(select(func.count(AuditEvent.event_id)).where(
            AuditEvent.action == "APPOINTMENT_CONFIRMED")).scalar() == 1
        assert database.session.execute(select(func.count(OutboundMessage.outbound_id))).scalar() == 1


@needs_pg
def test_a_one_time_code_used_concurrently_works_once(app, database, data):
    with app.app_context():
        OtpService(database, app.config, senders_for(app)).issue(SANDBOX_PHONE, OtpPurpose.LOGIN)
    code = _code(_sms(app))
    outcomes = _race(pg_race.otp_worker, [(app.config["SECRET_KEY"], SANDBOX_PHONE, code)] * 4)
    assert sorted(kind for kind, _ in outcomes) == ["ValidationException"] * 3 + ["ok"]
