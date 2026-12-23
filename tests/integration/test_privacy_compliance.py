"""Phase A (Fix #4): PDPL consent and rights, external-AI kill switch, worker liveness, production guards, log hygiene."""
import json
import logging
from datetime import timedelta

import pytest
from sqlalchemy import select

from conftest import API_HEADERS, CSRF_TOKEN, _save, _user
from backend.adapters.notify import ConsoleSender, OutgoingMessage, build_senders
from backend.middleware import rate_limit
from backend.models import (AccountStatus, Actor, Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot,
                            ChatMessage, ChatSession, ChatStatus, Channel, Clinic, Consent, ConsentMethod,
                            ConsentPurpose, Patient, Role, Sender, Session, SlotStatus, SupportStaff, User,
                            WorkerHeartbeat, utcnow)
from backend.services.assistant_service import AssistantService
from backend.services.knowledge_governance_service import KnowledgeGovernanceService
from backend.services.privacy_service import PRIVACY_NOTICE_VERSION, PrivacyService
from backend.services.worker_health import WorkerHealth
from backend import worker

REGISTRATION = {"csrf_token": CSRF_TOKEN, "full_name": "Laila Hassan", "email": "laila@test.local",
                "phone": "+201001234567", "password": "goodpass123", "confirm_password": "goodpass123"}


def _client(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return client


def _actions(app, database, action):
    with app.app_context():
        return database.session.execute(select(AuditEvent).where(AuditEvent.action == action)).scalars().all()


def _bare_patient(app, database, email="bare@test.local", name="Bare Patient"):
    """A patient without any consent row (e.g. registered before the notice existed)."""
    with app.app_context(), database.transaction():
        user = _save(database, User(email=email, password_hash=User.hash_password("test-password-1"),
                                    role=Role.PATIENT, status=AccountStatus.ACTIVE, failed_logins=0,
                                    email_verified_at=utcnow()))
        _save(database, Patient(user_id=user.user_id, full_name=name))
        return user.user_id, Role.PATIENT, None


# ---------- consent at registration ----------
def test_registration_requires_both_consents_and_writes_nothing_without_them(app, database, data):
    client = _client(app)
    response = client.post("/register", data={**REGISTRATION, "accept_privacy": "yes"})
    assert response.status_code == 422
    assert "health information" in response.get_data(as_text=True)
    with app.app_context():
        assert database.session.execute(select(User).where(User.email == "laila@test.local")).first() is None


def test_registration_stores_consents_with_version_ip_and_browser(app, database, data):
    client = _client(app)
    response = client.post("/register", data={**REGISTRATION, "accept_privacy": "yes", "accept_health_data": "on"},
                           headers={"User-Agent": "TestBrowser/1.0"}, environ_base={"REMOTE_ADDR": "10.9.8.7"})
    assert response.status_code == 302
    with app.app_context():
        user = database.session.execute(select(User).where(User.email == "laila@test.local")).scalar_one()
        rows = database.session.execute(select(Consent).where(Consent.user_id == user.user_id)).scalars().all()
        decisions = {row.purpose: row.granted for row in rows}
        assert decisions == {ConsentPurpose.PRIVACY_NOTICE: True, ConsentPurpose.HEALTH_DATA: True,
                             ConsentPurpose.EXTERNAL_AI: False}  # optional box left empty = not agreed
        assert {row.version for row in rows} == {PRIVACY_NOTICE_VERSION}
        assert {row.method for row in rows} == {ConsentMethod.WEB}
        assert rows[0].ip_address == "10.9.8.7" and rows[0].user_agent == "TestBrowser/1.0"


def test_api_registration_needs_consent_flags(app, data):
    client = app.test_client()
    body = {"full_name": "Api User", "email": "api-user@test.local", "password": "secret-pass1"}
    refused = client.post("/api/v1/auth/register", json=body, headers=API_HEADERS)
    assert refused.status_code == 422
    accepted = client.post("/api/v1/auth/register", json={**body, "accept_privacy": True, "accept_health_data": True,
                                                         "accept_external_ai": True}, headers=API_HEADERS)
    assert accepted.status_code == 201
    consents = client.get("/api/v1/privacy/consents").get_json()["data"]
    assert consents["accepted"] is True and consents["external_ai"] is True


def test_register_page_shows_unticked_required_boxes_and_the_notice_link(app, data):
    page = app.test_client().get("/register").get_data(as_text=True)
    assert 'name="accept_privacy"' in page and 'name="accept_health_data"' in page
    assert 'name="accept_privacy" value="yes" required>' in page  # never pre-ticked
    assert 'href="/privacy"' in page


# ---------- consent gate ----------
def test_patient_without_consent_is_sent_to_the_consent_page_until_accepting(app, database, data, login):
    identity = _bare_patient(app, database)
    client = login(identity)
    page = client.get("/appointments")
    assert page.status_code == 302 and "/privacy/consent" in page.headers["Location"]
    api = client.get("/api/v1/appointments")
    assert api.status_code == 403 and api.get_json()["error"]["code"] == "CONSENT_REQUIRED"
    # the notice, the privacy page and logging out stay reachable
    assert client.get("/privacy").status_code == 200
    assert client.get("/account/privacy").status_code == 200
    refused = client.post("/privacy/consent", data={"csrf_token": CSRF_TOKEN, "accept_privacy": "yes"})
    assert refused.status_code == 400
    done = client.post("/privacy/consent", data={"csrf_token": CSRF_TOKEN, "accept_privacy": "yes",
                                                 "accept_health_data": "yes", "next": "/appointments"})
    assert done.status_code == 302 and done.headers["Location"].endswith("/appointments")
    assert client.get("/appointments").status_code == 200
    assert _actions(app, database, "CONSENT_RECORDED")


def test_a_new_notice_version_asks_again(app, data, login):
    client = login(data["patient_user"])
    assert client.get("/appointments").status_code == 200
    app.config["PRIVACY_NOTICE_VERSION"] = "2099-01"
    try:
        assert "/privacy/consent" in client.get("/appointments").headers["Location"]
    finally:
        app.config["PRIVACY_NOTICE_VERSION"] = None


def test_staff_are_not_gated(data, login):
    assert login(data["doctor_user"]).get("/api/v1/auth/me").status_code == 200
    assert login(data["admin"]).get("/admin/privacy").status_code == 200


# ---------- the notice ----------
def test_privacy_notice_in_arabic_is_rtl_and_names_the_authority(app):
    client = app.test_client()
    arabic = client.get("/privacy?lang=ar").get_data(as_text=True)
    assert 'lang="ar" dir="rtl"' in arabic
    assert "مركز حماية البيانات الشخصية" in arabic and "151 لسنة 2020" in arabic
    assert "خارج مصر" in arabic  # cross-border AI processing is disclosed
    english = client.get("/privacy").get_data(as_text=True)
    assert "Personal Data Protection Center" in english and 'dir="ltr"' in english
    assert PRIVACY_NOTICE_VERSION in english


# ---------- export ----------
def test_export_needs_the_password_and_returns_a_private_json_download(app, database, data, login):
    client = login(data["patient_user"])
    wrong = client.post("/account/privacy/export", data={"csrf_token": CSRF_TOKEN, "password": "nope"})
    assert wrong.status_code == 302  # flashed, nothing downloaded
    assert not _actions(app, database, "DATA_EXPORTED")
    response = client.post("/account/privacy/export", data={"csrf_token": CSRF_TOKEN, "password": "test-password-1"})
    assert response.status_code == 200 and response.mimetype == "application/json"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Content-Disposition"].startswith('attachment; filename="cliniccare-my-data-')
    body = json.loads(response.get_data(as_text=True))
    assert body["profile"]["full_name"] == "Pat Ient" and body["account"]["email"] == "patient@test.local"
    assert {item["appointment_id"] for item in body["appointments"]} >= {data["future_appt"], data["past_appt"]}
    assert {item["purpose"] for item in body["consents"]} == {"PRIVACY_NOTICE", "HEALTH_DATA", "EXTERNAL_AI"}
    assert len(_actions(app, database, "DATA_EXPORTED")) == 1


def test_export_is_rate_limited(data, login):
    client = login(data["patient_user"])
    statuses = [client.post("/api/v1/privacy/export", json={"password": "test-password-1"},
                            headers=API_HEADERS).status_code for _ in range(6)]
    assert statuses == [200] * 5 + [429]


def test_other_roles_cannot_use_the_patient_privacy_pages(data, login):
    doctor = login(data["doctor_user"])
    assert doctor.get("/api/v1/privacy/consents").status_code == 403
    assert doctor.post("/api/v1/privacy/export", json={"password": "test-password-1"},
                       headers=API_HEADERS).status_code == 403


# ---------- erasure ----------
def _chat(app, database, user_id):
    with app.app_context(), database.transaction():
        chat = _save(database, ChatSession(user_id=user_id, clinic_id=1, status=ChatStatus.ACTIVE,
                                           expires_at=utcnow() + timedelta(days=1)))
        _save(database, ChatMessage(session_id=chat.session_id, sender=Sender.PATIENT, content="my knee hurts"))
        return chat.session_id


def test_erasure_is_two_step_with_password_and_de_identifies_the_account(app, database, data, login):
    user_id = data["patient_user"][0]
    chat_id = _chat(app, database, user_id)
    client = login(data["patient_user"])
    review = client.post("/account/privacy/delete", data={"csrf_token": CSRF_TOKEN})
    page = review.get_data(as_text=True)
    assert review.status_code == 200 and 'name="password"' in page and "1 upcoming appointment" in page
    token = page.split('name="confirm_token" value="')[1].split('"')[0]
    wrong = client.post("/account/privacy/delete", data={"csrf_token": CSRF_TOKEN, "confirm_token": token,
                                                         "password": "bad-password"})
    assert wrong.status_code == 302 and wrong.headers["Location"].endswith("/account/privacy")
    with app.app_context():
        assert database.session.get(User, user_id).erased_at is None  # nothing happened
    done = client.post("/account/privacy/delete", data={"csrf_token": CSRF_TOKEN, "confirm_token": token,
                                                        "password": "test-password-1"})
    assert done.status_code == 302 and "/login" in done.headers["Location"]
    with app.app_context():
        session = database.session
        user = session.get(User, user_id)
        assert user.erased_at is not None and user.status == AccountStatus.DISABLED
        assert user.email.endswith("@erased.invalid") and user.password_hash.startswith("!")
        patient = session.execute(select(Patient).where(Patient.user_id == user_id)).scalar_one()
        assert patient.full_name.startswith("Deleted patient #") and patient.phone is None
        future = session.get(Appointment, data["future_appt"])
        assert future.status == AppointmentStatus.CANCELLED and future.cancel_reason == "ACCOUNT_ERASED"
        assert session.get(AvailabilitySlot, future.slot_id).status == SlotStatus.OPEN  # released
        assert session.get(Appointment, data["past_appt"]).status == AppointmentStatus.BOOKED  # record kept
        assert session.get(ChatSession, chat_id) is None
        assert not session.execute(select(ChatMessage).where(ChatMessage.session_id == chat_id)).all()
        assert all(row.revoked_at for row in session.execute(select(Session).where(Session.user_id == user_id))
                   .scalars())
        withdrawn = PrivacyService(database, app.config).current(user_id)
        assert all(not row.granted for row in withdrawn.values())
    assert len(_actions(app, database, "ACCOUNT_ERASED")) == 1
    assert client.get("/appointments").status_code == 302  # signed out
    relogin = _client(app).post("/login", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local",
                                                "password": "test-password-1"})
    assert relogin.status_code == 401


def test_admin_handles_desk_requests_only_for_their_clinics_patients(app, database, data, login):
    admin = login(data["admin"])
    found = admin.get("/admin/privacy?q=Pat").get_data(as_text=True)
    assert "Pat Ient" in found
    with app.app_context(), database.transaction():
        stranger_user = _user(database, "stranger@test.local", Role.PATIENT)
        stranger = _save(database, Patient(user_id=stranger_user.user_id, full_name="Pat Stranger"))
        stranger_id = stranger.patient_id
    assert "Pat Stranger" not in admin.get("/admin/privacy?q=Pat").get_data(as_text=True)  # no appointment here
    assert admin.post(f"/admin/privacy/patients/{stranger_id}/export",
                      data={"csrf_token": CSRF_TOKEN, "password": "test-password-1"}).status_code == 302  # 404 flash
    with app.app_context():
        patient_id = database.session.execute(select(Patient.patient_id).where(Patient.full_name == "Pat Ient")
                                              ).scalar_one()
    export = admin.post(f"/admin/privacy/patients/{patient_id}/export",
                        data={"csrf_token": CSRF_TOKEN, "password": "test-password-1"})
    assert export.status_code == 200 and json.loads(export.get_data(as_text=True))["profile"]["full_name"] == "Pat Ient"
    assert _actions(app, database, "DATA_EXPORTED_BY_STAFF")[0].actor_user_id == data["admin"][0]
    review = admin.post(f"/admin/privacy/patients/{patient_id}/erase", data={"csrf_token": CSRF_TOKEN})
    token = review.get_data(as_text=True).split('name="confirm_token" value="')[1].split('"')[0]
    admin.post(f"/admin/privacy/patients/{patient_id}/erase", data={"csrf_token": CSRF_TOKEN, "confirm_token": token,
                                                                   "password": "test-password-1"})
    with app.app_context():
        assert database.session.get(Patient, patient_id).full_name.startswith("Deleted patient")
    assert _actions(app, database, "ACCOUNT_ERASED")[0].actor_user_id == data["admin"][0]


# ---------- reception: verbal consent ----------
def test_reception_registration_records_verbal_consent(app, database, data, login):
    with app.app_context(), database.transaction():
        user = _user(database, "desk@test.local", Role.SUPPORT)
        _save(database, SupportStaff(user_id=user.user_id, clinic_id=data["clinic_a"], full_name="Desk"))
        desk = (user.user_id, Role.SUPPORT, data["clinic_a"])
    client = login(desk)
    client.post("/reception/patients", data={"csrf_token": CSRF_TOKEN, "full_name": "No Consent",
                                             "phone": "01005556666"})
    with app.app_context():
        assert database.session.execute(select(Patient).where(Patient.phone == "+201005556666")).first() is None
    client.post("/reception/patients", data={"csrf_token": CSRF_TOKEN, "full_name": "Walk In",
                                             "phone": "01005556666", "consent_verbal": "yes"})
    with app.app_context():
        patient = database.session.execute(select(Patient).where(Patient.full_name == "Walk In")).scalar_one()
        rows = database.session.execute(select(Consent).where(Consent.user_id == patient.user_id)).scalars().all()
        assert {row.purpose for row in rows} == {ConsentPurpose.PRIVACY_NOTICE, ConsentPurpose.HEALTH_DATA}
        assert {(row.method, row.recorded_by) for row in rows} == {(ConsentMethod.VERBAL_STAFF, desk[0])}


# ---------- external-AI kill switch ----------
class CountingLlm:
    provider = "fake"

    def __init__(self):
        self.calls = 0

    def answer(self, question, sources):
        self.calls += 1
        return "The clinic is open Sunday to Thursday from 9:00 to 17:00 [1]."


@pytest.fixture
def published(app, database, data):
    with app.app_context():
        knowledge = KnowledgeGovernanceService(database, app.config)
        admin = Actor.of(*data["admin"])
        knowledge.publish_document(admin, knowledge.ingest_document(
            admin, {"title": "Opening hours",
                    "content": "The clinic is open Sunday to Thursday from 9:00 to 17:00."}).document_id)


def _ask(app, database, identity):
    llm = CountingLlm()
    with app.app_context():
        reply = AssistantService(database, app.config, llm_client=llm).ask(Actor.of(*identity),
                                                                           "When is the clinic open?")
    return llm, reply


def _set_clinic_ai(app, database, clinic_id, enabled):
    with app.app_context(), database.transaction():
        database.session.get(Clinic, clinic_id).external_ai_enabled = enabled


def test_llm_is_used_only_when_deployment_clinic_and_patient_allow_it(app, database, data, published):
    llm, reply = _ask(app, database, data["patient_user"])
    assert llm.calls == 1 and reply["mode"] == "fake"

    _set_clinic_ai(app, database, data["clinic_a"], False)
    llm, reply = _ask(app, database, data["patient_user"])
    assert llm.calls == 0 and reply["kind"] == "answer" and reply["mode"] == "extractive"
    _set_clinic_ai(app, database, data["clinic_a"], True)

    with app.app_context():
        PrivacyService(database, app.config).set_ai_opt_in(Actor.of(*data["patient_user"]), False)
    llm, reply = _ask(app, database, data["patient_user"])
    assert llm.calls == 0 and reply["mode"] == "extractive"


def test_deployment_switch_blocks_staff_previews_too(app, database, data, published):
    app.config["EXTERNAL_AI_ENABLED"] = False
    try:
        llm = CountingLlm()
        with app.app_context():
            result = AssistantService(database, app.config, llm_client=llm).preview(Actor.of(*data["admin"]),
                                                                                  "When is the clinic open?")
        assert llm.calls == 0 and result["mode"] == "extractive"
    finally:
        app.config["EXTERNAL_AI_ENABLED"] = True


def test_voice_is_local_only_when_outside_ai_is_off(app, database, data, login):
    client = login(data["patient_user"])
    assert client.get("/api/v1/voice/config").get_json()["data"]["local_only"] is False
    _set_clinic_ai(app, database, data["clinic_a"], False)
    config = client.get("/api/v1/voice/config").get_json()["data"]
    assert config["local_only"] is True and config["stt"]["server"] is False and config["browser_fallback"] is False
    blocked = client.post("/api/v1/voice/speak", json={"text": "hello"}, headers=API_HEADERS)
    assert blocked.status_code == 503
    assert blocked.get_json()["error"]["details"] == {"fallback": "none", "reason": "external_ai_disabled"}
    transcribe = client.post("/api/v1/voice/transcribe", headers=API_HEADERS)
    assert transcribe.status_code == 503


def test_admin_turns_outside_ai_off_through_the_review_step(app, database, data, login):
    admin = login(data["admin"])
    review = admin.post("/admin/privacy/external-ai", data={"csrf_token": CSRF_TOKEN})
    page = review.get_data(as_text=True)
    assert review.status_code == 200 and "Turn third-party AI off" in page
    with app.app_context():
        assert database.session.get(Clinic, data["clinic_a"]).external_ai_enabled is True  # not yet
    token = page.split('name="confirm_token" value="')[1].split('"')[0]
    admin.post("/admin/privacy/external-ai", data={"csrf_token": CSRF_TOKEN, "confirm_token": token})
    with app.app_context():
        assert database.session.get(Clinic, data["clinic_a"]).external_ai_enabled is False
    assert _actions(app, database, "EXTERNAL_AI_DISABLED")
    assert login(data["patient_user"]).get("/api/v1/voice/config").get_json()["data"]["local_only"] is True


# ---------- worker liveness ----------
def test_worker_health_reports_missing_ok_failing_and_stale(app, database):
    client = app.test_client()
    missing = client.get("/api/v1/health/worker")
    assert missing.status_code == 503 and missing.get_json()["status"] == "missing"
    assert client.get("/api/v1/health").get_json()["worker"] == "missing"

    started = utcnow()
    worker.heartbeat(app, "w-test", 30, started, counted=False)
    worker.heartbeat(app, "w-test", 30, started)
    ok = client.get("/api/v1/health/worker")
    assert ok.status_code == 200 and ok.get_json()["workers"][0]["passes"] == 1
    assert worker.check(app, "w-test") == 0

    with app.app_context(), database.transaction():
        row = database.session.get(WorkerHeartbeat, "w-test")
        row.last_success_at = utcnow() - timedelta(minutes=10)
    worker.heartbeat(app, "w-test", 30, started, ok=False, error="SMTPException")
    failing = client.get("/api/v1/health/worker").get_json()
    assert failing["status"] == "failing" and failing["workers"][0]["failures"] == 1

    with app.app_context(), database.transaction():
        database.session.get(WorkerHeartbeat, "w-test").last_beat_at = utcnow() - timedelta(minutes=5)
    assert client.get("/api/v1/health/worker").get_json()["status"] == "stale"
    assert worker.check(app, "w-test") == 1


def test_worker_pass_writes_its_heartbeat(app, database, monkeypatch):
    monkeypatch.setenv("WORKER_ID", "w-once")
    monkeypatch.setattr("backend.app.create_app", lambda *a, **k: app)
    assert worker.main(["--once", "--interval", "30"]) == 0
    with app.app_context():
        row = database.session.get(WorkerHeartbeat, "w-once")
        assert row.passes == 1 and row.failures == 0 and row.last_success_at is not None


def test_ops_page_shows_the_worker_badge(data, login):
    page = login(data["admin"]).get("/admin/ops").get_data(as_text=True)
    assert 'id="worker-health"' in page and "never started" in page


# ---------- production guards ----------
def test_production_rate_limiter_requires_redis():
    config = {"CONFIG_NAME": "production", "RATE_LIMIT_ENABLED": True, "RATE_LIMIT_BACKEND": "memory"}
    with pytest.raises(rate_limit.RateLimitConfigError):
        rate_limit.build_backend(config)
    with pytest.raises(rate_limit.RateLimitConfigError):
        rate_limit.build_backend({**config, "RATE_LIMIT_BACKEND": "redis"})  # no REDIS_URL
    assert isinstance(rate_limit.build_backend({**config, "RATE_LIMIT_ALLOW_MEMORY": True}), rate_limit.MemoryBackend)
    assert isinstance(rate_limit.build_backend({"CONFIG_NAME": "development"}), rate_limit.MemoryBackend)


def test_production_fails_fast_when_redis_does_not_answer():
    pytest.importorskip("redis")
    with pytest.raises(rate_limit.RateLimitConfigError, match="PING"):
        rate_limit.build_backend({"CONFIG_NAME": "production", "RATE_LIMIT_BACKEND": "redis",
                                  "REDIS_URL": "redis://127.0.0.1:1/0"})


def test_production_uses_a_shared_redis_limiter_across_processes():
    """Two backends (= two gunicorn processes) share one window in Redis. Runs in the Docker suite."""
    import os

    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("needs TEST_REDIS_URL (Redis)")
    config = {"CONFIG_NAME": "production", "RATE_LIMIT_BACKEND": "redis", "REDIS_URL": url}
    first, second = rate_limit.build_backend(config), rate_limit.build_backend(config)
    assert isinstance(first, rate_limit.RedisBackend)
    key = f"shared-{utcnow().timestamp()}"
    assert first.hit(key, 2, 60)[0] and second.hit(key, 2, 60)[0]
    assert first.hit(key, 2, 60)[0] is False  # the third hit is refused whichever process counts it


# ---------- log hygiene ----------
def test_console_sender_never_logs_bodies_outside_development(caplog):
    caplog.set_level(logging.INFO, logger="backend.adapters.notify")
    message = OutgoingMessage(Channel.SMS, "+201025687330", "Your code is 482913", "")
    build_senders({"CONFIG_NAME": "production", "DEBUG": False, "NOTIFY_SMS_BACKEND": "console"})[Channel.SMS] \
        .send(message)
    assert "482913" not in caplog.text and "+201025687330" not in caplog.text and "body_chars=19" in caplog.text
    caplog.clear()
    ConsoleSender(Channel.SMS, reveal=True).send(message)
    assert "482913" in caplog.text  # development only


def test_mailed_links_keep_tokens_out_of_the_path(app, data):
    from backend.adapters.notify import senders_for

    client = _client(app)
    client.post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local"})
    body = senders_for(app)[Channel.EMAIL].outbox[-1].body
    assert "/reset-password?token=" in body and "/reset-password/" not in body
