"""429 Too Many Requests through the real app (Design Document error codes; security NFR)."""
from conftest import API_HEADERS, CSRF_TOKEN


def _limited_app(app, auth="3/60", assistant="2/60"):
    app.config.update(RATE_LIMIT_AUTH=auth, RATE_LIMIT_ASSISTANT=assistant)
    app.extensions["rate_limiter"].reset()
    return app


def test_too_many_logins_from_one_address_get_429_with_retry_after(app, data):
    client = _limited_app(app).test_client()
    body = {"email": "ghost@test.local", "password": "wrong-password"}
    codes = [client.post("/api/v1/auth/login", json=body, headers=API_HEADERS).status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]
    response = client.post("/api/v1/auth/login", json={"email": "doc1@test.local", "password": "test-password-1"},
                           headers=API_HEADERS)
    error = response.get_json()["error"]
    assert response.status_code == 429 and int(response.headers["Retry-After"]) >= 1
    assert error["code"] == "RATE_LIMITED" and error["request_id"] and error["details"]["retry_after_seconds"] >= 1


def test_login_page_shows_a_429_page(app, data):
    client = _limited_app(app, auth="1/60").test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    form = {"csrf_token": CSRF_TOKEN, "email": "patient@test.local", "password": "bad"}
    assert client.post("/login", data=form).status_code == 401
    response = client.post("/login", data=form)
    assert response.status_code == 429 and b"Too many requests" in response.data


def test_assistant_questions_are_limited_per_user(app, data, login):
    _limited_app(app)
    patient, doctor = login(data["patient_user"]), login(data["doctor_user"])
    ask = {"question": "What are the opening hours?"}
    codes = [patient.post("/api/v1/chat/messages", json=ask, headers=API_HEADERS).status_code for _ in range(3)]
    assert codes == [201, 201, 429]
    assert patient.post("/api/v1/chat/messages", json=ask, headers=API_HEADERS).status_code == 429
    # another user is not affected
    assert doctor.post("/api/v1/assistant/query", json={"question": "opening hours"},
                       headers=API_HEADERS).status_code != 429


def test_reads_and_other_writes_are_not_limited(app, data, login):
    client = login(data["patient_user"])
    _limited_app(app, auth="1/60", assistant="1/60")
    assert all(client.get("/api/v1/auth/me").status_code == 200 for _ in range(5))


def test_rate_limiting_can_be_switched_off(app, data):
    client = _limited_app(app, auth="1/60").test_client()
    app.config["RATE_LIMIT_ENABLED"] = False
    body = {"email": "ghost@test.local", "password": "wrong-password"}
    assert {client.post("/api/v1/auth/login", json=body, headers=API_HEADERS).status_code for _ in range(4)} == {401}
