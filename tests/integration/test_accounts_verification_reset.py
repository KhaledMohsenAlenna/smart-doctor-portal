"""E-mail verification and password reset: hashed single-use tokens, expiry, no account enumeration,
sessions revoked on reset, booking gated on a confirmed e-mail."""
import re
from datetime import timedelta

from sqlalchemy import select

from backend.adapters.notify import senders_for
from backend.models import AuthToken, AvailabilitySlot, Channel, SlotStatus, TokenType, User, utcnow
from conftest import API_HEADERS, CSRF_TOKEN

REGISTRATION = {"csrf_token": CSRF_TOKEN, "full_name": "Nour Samir", "email": "nour@test.local",
                "phone": "+201001112223", "password": "goodpass123", "confirm_password": "goodpass123",
                "accept_privacy": "yes", "accept_health_data": "yes"}


def _client(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return client


def _outbox(app):
    return senders_for(app)[Channel.EMAIL].outbox


def _link(app, path):
    message = _outbox(app)[-1]
    found = re.search(rf"(/{path}\?token=[A-Za-z0-9_\-]+)", message.body)
    assert found, "links carry the token in the query string (kept out of access logs)"
    return found.group(1)


def _register(app):
    client = _client(app)
    response = client.post("/register", data=REGISTRATION)
    assert response.status_code == 302
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return client


def _open_slot(app, database, doctor_id, days=2):
    with app.app_context(), database.transaction():
        start = utcnow().replace(microsecond=0) + timedelta(days=days)
        slot = AvailabilitySlot(doctor_id=doctor_id, starts_at=start, ends_at=start + timedelta(minutes=30),
                                status=SlotStatus.OPEN, version=0)
        database.session.add(slot)
        database.session.flush()
        return slot.slot_id


def test_registration_sends_a_verification_link_and_booking_waits_for_it(app, database, data):
    client = _register(app)
    assert _outbox(app)[-1].to == "nour@test.local" and "Confirm your ClinicCare e-mail" == _outbox(app)[-1].subject
    slot_id = _open_slot(app, database, data["doctor"])
    blocked = client.post("/api/v1/appointments", json={"slot_id": slot_id}, headers=API_HEADERS)
    assert blocked.status_code == 403 and "Confirm your e-mail" in blocked.get_json()["error"]["message"]
    assert "Send the link again" in client.get("/appointments").get_data(as_text=True)

    assert client.get(_link(app, "verify-email")).status_code == 302
    assert client.post("/api/v1/appointments", json={"slot_id": slot_id}, headers=API_HEADERS).status_code == 201
    assert "Send the link again" not in client.get("/appointments").get_data(as_text=True)


def test_tokens_are_stored_hashed_and_work_once(app, database, data):
    _register(app)
    link = _link(app, "verify-email")
    raw = link.rsplit("/", 1)[1]
    with app.app_context():
        stored = database.session.execute(select(AuthToken)).scalar_one()
    assert stored.token_hash != raw and len(stored.token_hash) == 64
    client = _client(app)
    assert client.get(link).status_code == 302
    client.get(link)
    with client.session_transaction() as session:
        flashes = session.get("_flashes", [])
    assert any("invalid or has expired" in message for _, message in flashes)


def test_resending_invalidates_the_previous_link(app, database, data):
    client = _register(app)
    first = _link(app, "verify-email")
    client.post("/verify-email/resend", data={"csrf_token": CSRF_TOKEN})
    second = _link(app, "verify-email")
    assert first != second
    client.get(first)
    with app.app_context():
        assert database.session.execute(select(User).where(User.email == "nour@test.local")
                                        ).scalar_one().email_verified_at is None
    client.get(second)
    with app.app_context():
        assert database.session.execute(select(User).where(User.email == "nour@test.local")
                                        ).scalar_one().email_verified_at is not None


def test_verification_link_expires(app, database, data):
    _register(app)
    link = _link(app, "verify-email")
    with app.app_context():
        token = database.session.execute(select(AuthToken)).scalar_one()
        token.expires_at = utcnow() - timedelta(seconds=1)
        database.session.commit()
    _client(app).get(link)
    with app.app_context():
        assert database.session.execute(select(User).where(User.email == "nour@test.local")
                                        ).scalar_one().email_verified_at is None


def test_registration_remembers_the_interface_language(app, database, data):
    client = _client(app)
    client.get("/lang/ar")
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    client.post("/register", data=REGISTRATION)
    assert _outbox(app)[-1].subject == "أكّد إيميلك في ClinicCare"
    with app.app_context():
        assert database.session.execute(select(User).where(User.email == "nour@test.local")
                                        ).scalar_one().preferred_language == "ar"


# ---------- password reset ----------
def test_forgot_password_gives_the_same_answer_for_unknown_emails(app, data):
    client = _client(app)
    known = client.post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local"})
    unknown = client.post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "ghost@test.local"})
    assert known.status_code == unknown.status_code == 200
    strip = lambda body: re.sub(r'name="csrf_token" value="[^"]*"', "", body)  # noqa: E731
    assert strip(known.get_data(as_text=True)) == strip(unknown.get_data(as_text=True))
    assert len(_outbox(app)) == 1 and _outbox(app)[0].to == "patient@test.local"


def test_reset_changes_the_password_clears_lockout_and_signs_out_every_device(app, database, data, login):
    other_device = login(data["patient_user"])
    assert other_device.get("/appointments").status_code == 200
    with app.app_context():
        user = database.session.get(User, data["patient_user"][0])
        user.locked_until = utcnow() + timedelta(minutes=10)
        database.session.commit()
    client = _client(app)
    client.post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local"})
    link = _link(app, "reset-password")
    assert client.get(link).status_code == 200
    weak = client.post(link, data={"csrf_token": CSRF_TOKEN, "password": "short", "confirm_password": "short"})
    assert weak.status_code == 422
    done = client.post(link, data={"csrf_token": CSRF_TOKEN, "password": "brandnew123", "confirm_password": "brandnew123"})
    assert done.status_code == 302 and "/login" in done.headers["Location"]
    assert other_device.get("/appointments").status_code == 302  # signed out everywhere
    assert client.get(link).status_code == 410  # single use
    fresh = _client(app)
    assert fresh.post("/login", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local",
                                      "password": "brandnew123"}).status_code == 302


def test_reset_link_expires_after_thirty_minutes(app, database, data):
    client = _client(app)
    client.post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local"})
    link = _link(app, "reset-password")
    with app.app_context():
        token = database.session.execute(select(AuthToken).where(AuthToken.type == TokenType.RESET_PASSWORD)
                                         ).scalar_one()
        assert timedelta(minutes=29) < token.expires_at - utcnow() <= timedelta(minutes=30)
        token.expires_at = utcnow() - timedelta(seconds=1)
        database.session.commit()
    assert client.get(link).status_code == 410


def test_password_reset_requests_are_rate_limited_per_account(app, data):
    statuses = []
    for index in range(4):
        client = app.test_client()
        with client.session_transaction() as session:
            session["csrf_token"] = CSRF_TOKEN
        statuses.append(client.post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local"},
                                    environ_base={"REMOTE_ADDR": f"10.1.0.{index}"}).status_code)
    assert statuses == [200, 200, 200, 429]


def test_disabled_accounts_get_no_reset_mail(app, database, data):
    from backend.models import AccountStatus

    with app.app_context():
        database.session.get(User, data["patient_user"][0]).status = AccountStatus.DISABLED
        database.session.commit()
    _client(app).post("/forgot-password", data={"csrf_token": CSRF_TOKEN, "email": "patient@test.local"})
    assert len(_outbox(app)) == 0
