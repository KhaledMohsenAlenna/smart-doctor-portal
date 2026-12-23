"""Phase 1 security: headers/CSP, no inline handlers or demo credentials, rate limits, revocable server-side sessions,
single-use confirmations, audit context, production configuration guards."""
import base64
import hashlib
import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.app import load_config
from backend.middleware.rate_limit import MemoryBackend, RedisBackend
from backend.models import (AccountStatus, AuditEvent, AvailabilitySlot, Session, SlotStatus, User, utcnow)
from backend.services.account_service import SessionService
from conftest import API_HEADERS, CSRF_TOKEN

VIEWS = Path(__file__).resolve().parents[2] / "src" / "frontend" / "views"


def _anon(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return client


def _login_form(client, email="patient@test.local", password="test-password-1"):
    return client.post("/login", data={"csrf_token": CSRF_TOKEN, "email": email, "password": password})


# ---------- headers ----------
def test_every_page_has_the_security_headers(app, data):
    response = app.test_client().get("/login")
    headers = response.headers
    csp = headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp and "form-action 'self'" in csp
    assert "'unsafe-inline'" not in csp
    assert headers["X-Frame-Options"] == "DENY" and headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "same-origin" and "microphone=(self)" in headers["Permissions-Policy"]


def test_inline_bootstrap_script_matches_its_csp_hash(app, data):
    response = app.test_client().get("/login")
    page = response.get_data(as_text=True)
    inline = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert len(inline) == 1
    digest = base64.b64encode(hashlib.sha256(inline[0].encode()).digest()).decode()
    assert f"'sha256-{digest}'" in response.headers["Content-Security-Policy"]


def test_signed_in_pages_are_never_cached(data, login):
    response = login(data["patient_user"]).get("/appointments")
    assert response.headers["Cache-Control"] == "no-store"


def test_templates_have_no_inline_event_handlers_or_styles():
    offenders = []
    for path in VIEWS.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        if re.search(r"\son[a-z]+\s*=", text) or re.search(r"\sstyle\s*=", text):
            offenders.append(path.name)
    assert offenders == []


def test_login_page_shows_no_demo_credentials(app, data):
    page = app.test_client().get("/login").get_data(as_text=True)
    assert "Demo accounts" not in page and "ClinicCare2026" not in page and "@cliniccare.test" not in page
    assert "/forgot-password" in page


# ---------- rate limits ----------
def test_memory_backend_sliding_window_and_weights():
    backend = MemoryBackend()
    assert backend.hit("k", 3, 60, now=0)[0] and backend.hit("k", 3, 60, now=1)[0]
    assert backend.hit("k", 3, 60, weight=1, now=2)[0]
    allowed, retry = backend.hit("k", 3, 60, now=3)
    assert not allowed and retry == 57  # the oldest hit leaves the window at t=60
    assert backend.hit("k", 3, 60, now=61)[0]  # the first hit expired
    assert not backend.hit("chars", 100, 60, weight=101, now=0)[0]


def test_redis_backend_fails_open_when_redis_is_down():
    pytest.importorskip("redis")
    backend = RedisBackend("redis://127.0.0.1:1/0")  # nothing listens there
    assert backend.hit("k", 1, 60) == (True, 0)


def test_login_is_limited_per_ip_with_retry_after(app, data):
    client = _anon(app)
    statuses = [_login_form(client, email=f"nobody{i}@test.local", password="wrong-pass1").status_code
                for i in range(21)]
    assert statuses[:20] == [401] * 20 and statuses[20] == 429


def test_login_is_limited_per_account_across_ips(app, data):
    statuses = []
    for index in range(11):
        client = app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF_TOKEN
        statuses.append(client.post("/login", data={"csrf_token": CSRF_TOKEN, "email": "target@test.local",
                                                     "password": "x"}, environ_base={"REMOTE_ADDR": f"10.0.0.{index}"})
                        .status_code)
    assert statuses[-1] == 429 and 429 not in statuses[:10]


def test_api_429_has_retry_after_and_error_body(app, data, login):
    app.config["RATE_LIMIT_ENABLED"] = True
    client = login(data["patient_user"])
    codes = [client.post("/api/v1/chat/messages", json={"question": "opening hours?"}, headers=API_HEADERS)
             for _ in range(31)]
    last = codes[-1]
    assert last.status_code == 429 and int(last.headers["Retry-After"]) >= 1
    assert last.get_json()["error"]["code"] == "RATE_LIMITED"


def test_text_to_speech_has_a_daily_character_quota(app, data, login):
    client = login(data["patient_user"])
    long_text = "a" * 1500
    statuses = [client.post("/api/v1/voice/speak", json={"text": long_text, "lang": "en"}, headers=API_HEADERS)
                .status_code for _ in range(14)]
    assert statuses[:13].count(429) == 0 and statuses[13] == 429  # 13 x 1500 = 19 500 chars, the 14th passes 20 000


def test_rate_limits_can_be_disabled(app, data):
    app.config["RATE_LIMIT_ENABLED"] = False
    client = _anon(app)
    assert all(_login_form(client, email="x@test.local", password="bad").status_code == 401 for _ in range(25))


# ---------- server-side sessions ----------
def test_logout_revokes_the_session_so_a_copied_cookie_is_useless(app, data):
    client = _anon(app)
    assert _login_form(client).status_code == 302
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN  # login starts a fresh session (no fixation)
        stolen = dict(session)
    assert client.get("/appointments").status_code == 200
    client.post("/logout", data={"csrf_token": stolen["csrf_token"]})
    thief = app.test_client()
    with thief.session_transaction() as session:
        session.update(stolen)
    response = thief.get("/appointments")
    assert response.status_code == 302 and "/login" in response.headers["Location"]


def test_idle_sessions_expire(app, database, data, login):
    client = login(data["patient_user"])
    with app.app_context():
        row = database.session.execute(select(Session)).scalars().first()
        row.last_seen_at = utcnow() - timedelta(minutes=app.config["SESSION_IDLE_MINUTES"] + 1)
        database.session.commit()
    assert client.get("/appointments").status_code == 302


def test_disabling_an_account_ends_its_sessions(app, database, data, login):
    client = login(data["patient_user"])
    with app.app_context():
        user = database.session.get(User, data["patient_user"][0])
        user.status = AccountStatus.DISABLED
        database.session.commit()
    assert client.get("/appointments").status_code == 302


def test_session_service_rejects_other_users_and_revoked_ids(app, database, data):
    with app.app_context():
        sessions = SessionService(database, app.config)
        raw = sessions.start(data["patient_user"][0])
        assert sessions.validate(raw, data["patient_user"][0])
        assert not sessions.validate(raw, data["doctor_user"][0])
        sessions.revoke(raw)
        assert not sessions.validate(raw, data["patient_user"][0])
        assert not sessions.validate("forged", data["patient_user"][0])


# ---------- single-use confirmations ----------
def _token(body):
    return re.search(r'name="confirm_token" value="([^"]+)"', body).group(1)


def test_a_confirmation_token_cannot_be_replayed(app, database, data, login):
    with app.app_context(), database.transaction():
        start = utcnow().replace(microsecond=0) + timedelta(days=3)
        slot = AvailabilitySlot(doctor_id=data["doctor"], starts_at=start, ends_at=start + timedelta(minutes=30),
                                status=SlotStatus.OPEN, version=0)
        database.session.add(slot)
        database.session.flush()
        slot_id = slot.slot_id
    client = login(data["patient_user"])
    preview = client.post(f"/assistant/actions/book/{slot_id}", data={"csrf_token": CSRF_TOKEN})
    token = _token(preview.get_data(as_text=True))
    first = client.post(f"/assistant/actions/book/{slot_id}", data={"csrf_token": CSRF_TOKEN, "confirm_token": token})
    assert first.status_code == 302
    from backend.models import Appointment, AppointmentStatus

    with app.app_context():
        booked = database.session.execute(select(Appointment).where(Appointment.slot_id == slot_id)).scalar_one()
    assert client.post(f"/api/v1/appointments/{booked.appointment_id}/cancel", json={},
                       headers=API_HEADERS).status_code == 200
    replay = client.post(f"/assistant/actions/book/{slot_id}", data={"csrf_token": CSRF_TOKEN, "confirm_token": token},
                         headers={"Referer": "http://localhost/dashboard"})
    assert replay.status_code == 302  # page flow: the 409 is flashed
    with app.app_context():
        rows = database.session.execute(select(Appointment).where(Appointment.slot_id == slot_id)).scalars().all()
    assert [row.status for row in rows] == [AppointmentStatus.CANCELLED]  # the replay booked nothing


def test_a_failed_write_leaves_the_token_usable(app, database, data, login):
    """The nonce is stored with the write: when the write fails (slot taken), nothing is consumed."""
    from backend.models import ConfirmationNonce

    with app.app_context(), database.transaction():
        start = utcnow().replace(microsecond=0) + timedelta(days=4)
        slot = AvailabilitySlot(doctor_id=data["doctor"], starts_at=start, ends_at=start + timedelta(minutes=30),
                                status=SlotStatus.BLOCKED, version=0)
        database.session.add(slot)
        database.session.flush()
        slot_id = slot.slot_id
    with app.app_context():
        from backend.models import Actor, Role
        from backend.services.confirmation import ConfirmationGate

        token = ConfirmationGate(app.config["SECRET_KEY"]).issue(Actor.of(data["patient_user"][0], Role.PATIENT),
                                                                 "assistant.book", slot_id)
    client = login(data["patient_user"])
    client.post(f"/assistant/actions/book/{slot_id}", data={"csrf_token": CSRF_TOKEN, "confirm_token": token})
    with app.app_context():
        assert database.session.execute(select(ConfirmationNonce)).first() is None


# ---------- audit ----------
def test_audit_events_record_ip_and_user_agent(app, database, data):
    client = _anon(app)
    client.post("/login", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local", "password": "test-password-1"},
                headers={"User-Agent": "pytest-agent"}, environ_base={"REMOTE_ADDR": "203.0.113.7"})
    with app.app_context():
        event = database.session.execute(select(AuditEvent).where(AuditEvent.action == "LOGIN_SUCCEEDED")).scalar_one()
    assert event.ip_address == "203.0.113.7" and event.user_agent == "pytest-agent"


def test_reading_a_patient_brief_is_audited(app, database, data, login):
    login(data["doctor_user"]).get(f"/doctor/copilot?brief={data['future_appt']}")
    with app.app_context():
        actions = [event.action for event in database.session.execute(select(AuditEvent)).scalars()]
    assert "PATIENT_HISTORY_VIEWED" in actions


# ---------- configuration ----------
@pytest.mark.parametrize("secret", ["", "short", "dev-only-insecure-secret-key", "change-me-to-a-long-random-string"])
def test_production_refuses_weak_secret_keys(monkeypatch, secret):
    monkeypatch.setenv("SECRET_KEY", secret)
    with pytest.raises(RuntimeError):
        load_config("production")


def test_production_uses_secure_host_only_cookie(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x" * 48)
    config = load_config("production")
    assert config["SESSION_COOKIE_SECURE"] and config["SESSION_COOKIE_NAME"] == "__Host-session"
    assert config["SESSION_COOKIE_HTTPONLY"] and config["SESSION_COOKIE_SAMESITE"] == "Lax"
