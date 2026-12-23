"""Notification fan-out, delivery with retry/backoff, reminders, retention purge and the sender adapters."""
import io
import json
import urllib.request
from datetime import timedelta

import pytest
from sqlalchemy import select

from backend.adapters import notify
from backend.adapters.notify import (ConsoleSender, DeliveryError, OutgoingMessage, TwilioSender, WhatsAppCloudSender,
                                     build_senders, mask, sms_cap)
from backend.models import (Appointment, AppointmentStatus, AvailabilitySlot, Channel, ChatMessage, ChatSession,
                            ChatStatus, ConfirmationNonce, DeliveryStatus, HandoffRequest, HandoffStatus, Notification,
                            NotificationType, Patient, Sender, SlotStatus, utcnow)
from backend.services.notification_service import NotificationService
from backend.worker import run_once


def _service(app, database, senders=None):
    return NotificationService(database, app.config, senders if senders is not None else
                               notify.senders_for(app))


def _book(app, database, data, hours_ahead):
    with app.app_context(), database.transaction():
        start = utcnow().replace(microsecond=0) + timedelta(hours=hours_ahead)
        slot = AvailabilitySlot(doctor_id=data["doctor"], starts_at=start, ends_at=start + timedelta(minutes=30),
                                status=SlotStatus.BOOKED, version=1)
        database.session.add(slot)
        database.session.flush()
        patient = database.session.execute(select(Patient)).scalars().first()
        appointment = Appointment(patient_id=patient.patient_id, slot_id=slot.slot_id, status=AppointmentStatus.BOOKED,
                                  reschedule_count=0, created_at=utcnow())
        database.session.add(appointment)
        database.session.flush()
        return appointment.appointment_id


def _notifications(app, database):
    with app.app_context():
        return database.session.execute(select(Notification).order_by(Notification.notification_id)).scalars().all()


def test_queue_fans_out_to_configured_channels_the_patient_can_receive(app, database, data):
    app.config["NOTIFY_DEFAULT_CHANNELS"] = "EMAIL,SMS,WHATSAPP"
    appointment_id = _book(app, database, data, 48)
    with app.app_context(), database.transaction():
        queued = _service(app, database).queue(appointment_id, data["patient_user"][0], NotificationType.BOOKED)
    assert [row.channel for row in queued] == [Channel.EMAIL]  # no phone on the profile: e-mail only
    with app.app_context(), database.transaction():
        database.session.execute(select(Patient)).scalars().first().phone = "+201001234567"
    with app.app_context(), database.transaction():
        queued = _service(app, database).queue(appointment_id, data["patient_user"][0], NotificationType.BOOKED)
    assert {row.channel for row in queued} == {Channel.EMAIL, Channel.SMS, Channel.WHATSAPP}


def test_dispatch_sends_with_the_console_sender_in_the_patients_language(app, database, data):
    appointment_id = _book(app, database, data, 48)
    with app.app_context(), database.transaction():
        _service(app, database).queue(appointment_id, data["patient_user"][0], NotificationType.BOOKED)
    with app.app_context():
        result = _service(app, database).dispatch_due()
    assert result == {"sent": 1, "retry": 0, "failed": 0}
    row = _notifications(app, database)[0]
    assert row.status == DeliveryStatus.SENT and row.sent_at is not None
    message = notify.senders_for(app)[Channel.EMAIL].outbox[-1]
    assert message.subject.startswith("Appointment confirmed") and "Doctor One" in message.body


class _FailingSender:
    def send(self, message):
        raise DeliveryError("http_503")


def test_failures_retry_with_backoff_then_fail(app, database, data):
    appointment_id = _book(app, database, data, 48)
    with app.app_context(), database.transaction():
        _service(app, database).queue(appointment_id, data["patient_user"][0], NotificationType.BOOKED)
    senders = {Channel.EMAIL: _FailingSender()}
    now = utcnow()
    with app.app_context():
        assert _service(app, database, senders).dispatch_due(now) == {"sent": 0, "retry": 1, "failed": 0}
        assert _service(app, database, senders).dispatch_due(now) == {"sent": 0, "retry": 0, "failed": 0}  # not due
    row = _notifications(app, database)[0]
    assert row.last_error == "http_503" and row.next_attempt_at - now == timedelta(minutes=1)
    with app.app_context():
        for minutes in (2, 10, 60, 300):
            _service(app, database, senders).dispatch_due(now + timedelta(minutes=minutes * 10))
    row = _notifications(app, database)[0]
    assert row.status == DeliveryStatus.FAILED and row.attempts == Notification.MAX_ATTEMPTS


def test_an_unconfigured_channel_fails_visibly(app, database, data):
    appointment_id = _book(app, database, data, 48)
    with app.app_context(), database.transaction():
        _service(app, database).queue(appointment_id, data["patient_user"][0], NotificationType.BOOKED)
    with app.app_context():
        _service(app, database, {}).dispatch_due()
    row = _notifications(app, database)[0]
    assert row.status == DeliveryStatus.FAILED and row.last_error == "channel_not_configured"


def test_reminders_are_queued_once_for_appointments_in_the_next_day(app, database, data):
    soon = _book(app, database, data, 20)
    later = _book(app, database, data, 40)
    with app.app_context():
        assert _service(app, database).schedule_reminders() >= 1
        assert _service(app, database).schedule_reminders() == 0  # idempotent
    reminders = [row for row in _notifications(app, database) if row.type == NotificationType.REMINDER]
    assert soon in {row.appointment_id for row in reminders} and later not in {row.appointment_id for row in reminders}


def test_purge_deletes_expired_chats_but_keeps_open_tickets_and_recent_rows(app, database, data):
    now = utcnow()
    user_id = data["patient_user"][0]
    with app.app_context(), database.transaction():
        session = database.session
        old = ChatSession(user_id=user_id, status=ChatStatus.CLOSED, expires_at=now - timedelta(days=1))
        ticket = ChatSession(user_id=user_id, status=ChatStatus.CLOSED, expires_at=now - timedelta(days=1))
        fresh = ChatSession(user_id=user_id, status=ChatStatus.ACTIVE, expires_at=now + timedelta(days=1))
        session.add_all([old, ticket, fresh])
        session.flush()
        for chat in (old, ticket, fresh):
            session.add(ChatMessage(session_id=chat.session_id, sender=Sender.PATIENT, content="hi", created_at=now))
        session.add(HandoffRequest(session_id=ticket.session_id, status=HandoffStatus.OPEN))
        session.add(ConfirmationNonce(nonce="old", user_id=user_id, used_at=now - timedelta(days=2)))
        session.add(ConfirmationNonce(nonce="new", user_id=user_id, used_at=now))
        ids = (old.session_id, ticket.session_id, fresh.session_id)
    with app.app_context():
        result = _service(app, database).purge_expired(now)
        remaining = set(database.session.execute(select(ChatSession.session_id)).scalars())
        nonces = set(database.session.execute(select(ConfirmationNonce.nonce)).scalars())
    assert result["chats"] == 1 and remaining == {ids[1], ids[2]} and nonces == {"new"}


def test_worker_pass_runs_every_job(app, database, data):
    _book(app, database, data, 10)
    summary = run_once(app)
    assert summary["reminders"] >= 1 and summary["sent"] >= 1 and "purged" in summary


# ---------- senders ----------
def test_sms_is_capped_to_one_segment():
    assert len(sms_cap("x" * 400)) == 160 and sms_cap("x" * 400).endswith("…")
    arabic = sms_cap("ميعادك " * 40)
    assert len(arabic) == 70
    assert sms_cap("short text") == "short text"


def test_mask_never_shows_the_full_address():
    assert mask("mona.hassan@example.test") == "mo***@example.test"
    assert "1234" not in mask("+201001234567")


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_twilio_whatsapp_and_sms_payloads(monkeypatch):
    captured = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: captured.append(request) or _Response(b"{}"))
    TwilioSender("AC123", "secret", "+15550001111").send(OutgoingMessage(Channel.SMS, "+201001234567", "y" * 300))
    TwilioSender("AC123", "secret", "+15550002222", whatsapp=True).send(
        OutgoingMessage(Channel.WHATSAPP, "+201001234567", "Hello"))
    sms = urllib.parse.parse_qs(captured[0].data.decode())
    wa = urllib.parse.parse_qs(captured[1].data.decode())
    assert len(sms["Body"][0]) == 160 and sms["To"] == ["+201001234567"]
    assert wa["To"] == ["whatsapp:+201001234567"] and wa["From"] == ["whatsapp:+15550002222"]
    assert captured[0].headers["Authorization"].startswith("Basic ")


def test_meta_whatsapp_payload_and_error_reason(monkeypatch):
    captured = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: captured.append(request) or _Response(b"{}"))
    WhatsAppCloudSender("token", "12345").send(OutgoingMessage(Channel.WHATSAPP, "+201001234567", "Hi"))
    body = json.loads(captured[0].data)
    assert body["to"] == "201001234567" and body["text"]["body"] == "Hi"

    def fail(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "no", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(DeliveryError) as error:
        WhatsAppCloudSender("token", "12345").send(OutgoingMessage(Channel.WHATSAPP, "+20100", "Hi"))
    assert error.value.reason == "http_401"


def test_build_senders_skips_backends_without_settings():
    senders = build_senders({"NOTIFY_EMAIL_BACKEND": "smtp", "NOTIFY_SMS_BACKEND": "twilio",
                             "NOTIFY_WHATSAPP_BACKEND": "meta"})
    assert senders == {Channel.EMAIL: None, Channel.SMS: None, Channel.WHATSAPP: None}
    console = build_senders({"NOTIFY_EMAIL_BACKEND": "console", "NOTIFY_SMS_BACKEND": "none"})
    assert isinstance(console[Channel.EMAIL], ConsoleSender) and console[Channel.SMS] is None
