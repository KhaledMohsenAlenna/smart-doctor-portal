from src.backend.extensions import db
from src.backend.models import AuthToken, Patient, User
from tests.conftest import PASSWORD, make_user

REG = {"email": "Ali@Example.com", "password": PASSWORD, "full_name": "Ali Hassan"}


def register(client, **over):
    return client.post("/api/v1/auth/register", json={**REG, **over})


def login(client, email="ali@example.com", password=PASSWORD):
    return client.post("/api/v1/auth/login", json={"email": email, "password": password})


def csrf_headers(client):
    return {"X-CSRF-Token": client.get_cookie("csrf_token").value}


def test_register_creates_patient_user_and_hashed_token(app, client):
    r = register(client, role="CLINIC_ADMIN")   # a client-supplied role must be ignored
    assert r.status_code == 201
    assert r.json["user"]["role"] == "PATIENT"
    assert r.json["user"]["email"] == "ali@example.com"
    with app.app_context():
        u = User.query.filter_by(email="ali@example.com").one()
        assert u.password_hash != PASSWORD and u.email_verified_at is None
        assert Patient.query.filter_by(user_id=u.user_id).count() == 1
        t = AuthToken.query.filter_by(user_id=u.user_id, type="VERIFY_EMAIL").one()
        assert len(t.token_hash) == 64


def test_register_duplicate_email_409(client):
    assert register(client).status_code == 201
    r = register(client, email="ali@example.com")
    assert r.status_code == 409 and r.json["error"]["code"] == "EMAIL_TAKEN"


def test_register_validation_422_with_field_details(client):
    r = register(client, password="short", email="nope", full_name="")
    assert r.status_code == 422
    assert {"password", "email", "full_name"} <= set(r.json["error"]["details"])
    assert r.json["error"]["request_id"]


def test_register_non_json_400(client):
    r = client.post("/api/v1/auth/register", data="x", content_type="text/plain")
    assert r.status_code == 400


def test_login_sets_cookies_and_me_works(client):
    register(client)
    r = login(client)
    assert r.status_code == 200
    set_cookie = " ".join(r.headers.getlist("Set-Cookie"))
    assert "session_token=" in set_cookie and "HttpOnly" in set_cookie
    assert "csrf_token=" in set_cookie
    me = client.get("/api/v1/auth/me")
    assert me.status_code == 200 and me.json["user"]["full_name"] == "Ali Hassan"


def test_login_generic_error_for_wrong_password_and_unknown_email(client):
    register(client)
    a = login(client, password="Wrong1234")
    b = login(client, email="ghost@example.com")
    assert a.status_code == b.status_code == 401
    assert a.json["error"]["message"] == b.json["error"]["message"]


def test_lockout_after_five_failures_even_with_correct_password(app, client):
    register(client)
    for _ in range(5):
        assert login(client, password="Wrong1234").status_code == 401
    r = login(client)               # correct password, but account is locked
    assert r.status_code == 429 and r.json["error"]["code"] == "ACCOUNT_LOCKED"
    with app.app_context():
        assert User.query.filter_by(email="ali@example.com").one().locked_until is not None


def test_successful_login_resets_failed_counter(app, client):
    register(client)
    login(client, password="Wrong1234")
    assert login(client).status_code == 200
    with app.app_context():
        assert User.query.filter_by(email="ali@example.com").one().failed_logins == 0


def test_suspended_account_cannot_log_in(app, client):
    with app.app_context():
        make_user("sus@example.com", status="SUSPENDED")
        db.session.commit()
    r = login(client, email="sus@example.com")
    assert r.status_code == 403


def test_logout_requires_csrf_and_revokes_session(client):
    register(client)
    login(client)
    assert client.post("/api/v1/auth/logout").status_code == 403       # no CSRF header
    old_cookie = client.get_cookie("session_token").value
    assert client.post("/api/v1/auth/logout", headers=csrf_headers(client)).status_code == 200
    assert client.get("/api/v1/auth/me").status_code == 401
    client.set_cookie("session_token", old_cookie)                     # replay the old token
    assert client.get("/api/v1/auth/me").status_code == 401


def test_session_token_is_stored_hashed(app, client):
    register(client)
    login(client)
    raw = client.get_cookie("session_token").value
    from src.backend.models import AuthSession
    with app.app_context():
        assert AuthSession.query.filter_by(token_hash=raw).count() == 0
        assert AuthSession.query.count() == 1


def test_role_middleware(app, client):
    assert client.get("/api/v1/_test/any-user").status_code == 401     # guest
    register(client)
    login(client)
    assert client.get("/api/v1/_test/any-user").status_code == 200
    assert client.get("/api/v1/_test/doctor-only").status_code == 403  # patient
    assert client.post("/api/v1/_test/change").status_code == 403      # CSRF missing
    assert client.post("/api/v1/_test/change", headers=csrf_headers(client)).status_code == 200


def test_doctor_role_passes_role_check(app, client):
    with app.app_context():
        make_user("dr@example.com", role="DOCTOR")
        db.session.commit()
    assert login(client, email="dr@example.com").status_code == 200
    assert client.get("/api/v1/_test/doctor-only").status_code == 200


def test_unknown_route_uses_unified_error_shape(client):
    r = client.get("/api/v1/nope")
    assert r.status_code == 404 and "request_id" in r.json["error"]
