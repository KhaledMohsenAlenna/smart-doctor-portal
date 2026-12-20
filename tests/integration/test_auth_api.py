"""AuthController -> AuthService -> DAOs -> SQLite (UC-01, UC-03, UC-04)."""
from sqlalchemy import select

from backend.models import AuditEvent
from conftest import API_HEADERS

NEW_PATIENT = {"full_name": "New Patient", "email": "New.Patient@Example.test", "password": "secret-pass1",
               "phone": "+201001112223"}


def test_register_logs_the_patient_in(app, data):
    client = app.test_client()
    response = client.post("/api/v1/auth/register", json=NEW_PATIENT, headers=API_HEADERS)
    assert response.status_code == 201
    assert response.get_json()["data"]["email"] == "new.patient@example.test"
    me = client.get("/api/v1/auth/me").get_json()["data"]
    assert me["role"] == "PATIENT"


def test_register_rejects_duplicate_email_and_weak_password(app, data):
    client = app.test_client()
    assert client.post("/api/v1/auth/register", json=NEW_PATIENT, headers=API_HEADERS).status_code == 201
    other = app.test_client()
    assert other.post("/api/v1/auth/register", json=NEW_PATIENT, headers=API_HEADERS).status_code == 409
    weak = dict(NEW_PATIENT, email="weak@example.test", password="short")
    assert other.post("/api/v1/auth/register", json=weak, headers=API_HEADERS).status_code == 422


def test_login_success_and_logout(app, data):
    client = app.test_client()
    response = client.post("/api/v1/auth/login", json={"email": "DOC1@test.local", "password": "test-password-1"},
                           headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["data"]["role"] == "DOCTOR"
    assert client.get("/api/v1/schedule/working-hours").status_code == 200
    assert client.post("/api/v1/auth/logout", headers=API_HEADERS).status_code == 200
    assert client.get("/api/v1/schedule/working-hours").status_code == 401


def test_wrong_password_and_unknown_email_give_the_same_message(app, data):
    client = app.test_client()
    wrong = client.post("/api/v1/auth/login", json={"email": "doc1@test.local", "password": "nope"},
                        headers=API_HEADERS)
    unknown = client.post("/api/v1/auth/login", json={"email": "ghost@test.local", "password": "nope"},
                          headers=API_HEADERS)
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.get_json()["error"]["message"] == unknown.get_json()["error"]["message"]


def test_account_locks_after_five_failures(app, database, data):
    client = app.test_client()
    body = {"email": "patient@test.local", "password": "wrong-password"}
    codes = [client.post("/api/v1/auth/login", json=body, headers=API_HEADERS).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 401, 423]
    right = {"email": "patient@test.local", "password": "test-password-1"}
    assert client.post("/api/v1/auth/login", json=right, headers=API_HEADERS).status_code == 423
    with app.app_context():
        actions = database.session.execute(select(AuditEvent.action)).scalars().all()
    assert "ACCOUNT_LOCKED" in actions


def test_login_page_form_and_safe_next(app, data):
    client = app.test_client()
    assert b"Log in" in client.get("/login").data
    with client.session_transaction() as session:
        session["csrf_token"] = "token"
    response = client.post("/login?next=//evil.example/steal",
                           data={"csrf_token": "token", "email": "patient@test.local", "password": "test-password-1"})
    assert response.status_code == 302 and response.headers["Location"] == "/"


def test_failed_login_page_shows_error(app, data):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = "token"
    response = client.post("/login", data={"csrf_token": "token", "email": "patient@test.local", "password": "bad"})
    assert response.status_code == 401 and b"Invalid email or password" in response.data


def test_pages_redirect_to_login_when_logged_out(app, data):
    response = app.test_client().get("/doctor/workspace")
    assert response.status_code == 302 and "/login" in response.headers["Location"]


def test_login_upgrades_a_legacy_hash_to_argon2id(app, database, data):
    from werkzeug.security import generate_password_hash

    from backend.models import User

    with app.app_context(), database.transaction():
        user = database.session.query(User).filter_by(email="doc1@test.local").one()
        user.password_hash = generate_password_hash("test-password-1")
    response = app.test_client().post("/api/v1/auth/login",
                                      json={"email": "doc1@test.local", "password": "test-password-1"},
                                      headers=API_HEADERS)
    assert response.status_code == 200
    with app.app_context():
        stored = database.session.query(User).filter_by(email="doc1@test.local").one().password_hash
    assert stored.startswith("$argon2id$")
