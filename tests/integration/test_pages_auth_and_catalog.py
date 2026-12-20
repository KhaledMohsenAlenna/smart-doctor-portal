"""Page flows of AuthController (S1) and AdminCatalogController (S11) through the real app, plus the catalog
JSON endpoints that the API tests do not reach. app.test_client() -> controller -> service -> DAO -> SQLite."""
from conftest import API_HEADERS, CSRF_TOKEN

NEW_PATIENT = {"full_name": "Page Patient", "email": "page.patient@example.test", "phone": "+201001112224",
               "password": "secret-pass1", "confirm_password": "secret-pass1"}


def _anonymous(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = CSRF_TOKEN
    return client


# ---------- S1: register / login / logout pages ----------
def test_register_page_creates_the_account_and_logs_in(app, data):
    client = _anonymous(app)
    assert b"Full name" in client.get("/register").data
    response = client.post("/register", data=dict(NEW_PATIENT, csrf_token=CSRF_TOKEN))
    assert response.status_code == 302 and response.headers["Location"].endswith("/")
    me = client.get("/api/v1/auth/me").get_json()["data"]
    assert me["role"] == "PATIENT"
    home = client.get("/", follow_redirects=True).get_data(as_text=True)
    assert "Welcome, Page Patient" in home and "Please confirm your e-mail" in home


def test_register_page_shows_the_error_and_never_echoes_the_password(app, data):
    client = _anonymous(app)
    weak = dict(NEW_PATIENT, password="short", confirm_password="short", csrf_token=CSRF_TOKEN)
    response = client.post("/register", data=weak)
    page = response.get_data(as_text=True)
    assert response.status_code == 422
    assert "page.patient@example.test" in page and 'value="short"' not in page
    duplicate = dict(NEW_PATIENT, email="patient@test.local", csrf_token=CSRF_TOKEN)
    assert client.post("/register", data=duplicate).status_code == 409


def test_logged_in_users_are_sent_home_from_login_and_register(data, login):
    client = login(data["patient_user"])
    for path in ("/login", "/register"):
        response = client.get(path)
        assert response.status_code == 302 and response.headers["Location"].endswith("/")


def test_logout_page_clears_the_session(data, login):
    client = login(data["patient_user"])
    response = client.post("/logout", data={"csrf_token": CSRF_TOKEN})
    assert response.status_code == 302 and "/login" in response.headers["Location"]
    assert client.get("/api/v1/auth/me").status_code == 401
    assert b"You have been logged out" in client.get("/login").data


def test_logout_page_needs_the_csrf_token(data, login):
    client = login(data["patient_user"])
    refused = client.post("/logout")  # forged form: refused, the page flashes "The form expired"
    assert "/login" not in refused.headers.get("Location", "")
    assert client.get("/api/v1/auth/me").status_code == 200


# ---------- S11: clinic setup page ----------
def test_admin_manages_clinics_specialties_and_doctors_from_the_page(data, login):
    client = login(data["admin"])
    created = client.post("/admin/clinics", data={"csrf_token": CSRF_TOKEN, "name": "Clinic C",
                                                  "timezone": "Africa/Cairo"}, follow_redirects=True)
    assert created.status_code == 200 and b"Clinic &#39;Clinic C&#39; created." in created.data
    saved = client.post(f"/admin/clinics/{data['clinic_a']}",
                        data={"csrf_token": CSRF_TOKEN, "name": "Clinic A Renamed", "timezone": "Africa/Cairo",
                              "is_active": "on"}, follow_redirects=True)
    assert saved.status_code == 200 and b"Clinic A Renamed" in saved.data
    specialty = client.post("/admin/specialties", data={"csrf_token": CSRF_TOKEN, "name": "Dermatology"},
                            follow_redirects=True)
    assert b"Specialty &#39;Dermatology&#39; added." in specialty.data
    doctor = client.post("/admin/doctors", data={"csrf_token": CSRF_TOKEN, "email": "page.doc@test.local",
                                                 "password": "temporary-pass", "full_name": "Page Doc",
                                                 "specialty_id": data["specialty"]}, follow_redirects=True)
    assert b"Page Doc added to your clinic." in doctor.data


def test_clinic_setup_page_is_for_admins_only(data, login):
    assert login(data["patient_user"]).get("/admin/clinics").status_code in (302, 403)
    assert login(data["doctor_user"]).post("/admin/specialties",
                                           data={"csrf_token": CSRF_TOKEN, "name": "X"}).status_code in (302, 403)


# ---------- S11: catalog JSON endpoints ----------
def test_catalog_api_lists_and_updates(data, login):
    client = login(data["admin"])
    clinics = client.get("/api/v1/admin/clinics").get_json()["data"]
    assert {c["name"] for c in clinics} >= {"Clinic A", "Clinic B"}
    specialties = client.get("/api/v1/admin/specialties").get_json()["data"]
    assert [s["name"] for s in specialties] == ["Cardiology"]
    renamed = client.put(f"/api/v1/admin/specialties/{data['specialty']}", json={"name": "Heart"},
                         headers=API_HEADERS)
    assert renamed.status_code == 200 and renamed.get_json()["data"]["name"] == "Heart"
    doctors = client.get("/api/v1/admin/doctors").get_json()["data"]
    assert {d["full_name"] for d in doctors} == {"Doctor One", "Doctor Two"}
    assert all(d["specialty_name"] == "Heart" for d in doctors)
    updated = client.put(f"/api/v1/admin/doctors/{data['doctor']}",
                         json={"full_name": "Doctor One Updated", "specialty_id": data["specialty"],
                               "bio": "Cardiologist"}, headers=API_HEADERS)
    assert updated.status_code == 200
    assert updated.get_json()["data"]["full_name"] == "Doctor One Updated"
    off = client.patch(f"/api/v1/admin/doctors/{data['doctor']}/active", json={"is_active": False},
                       headers=API_HEADERS)
    assert off.status_code == 200 and off.get_json()["data"]["is_active"] is False


def test_catalog_api_validation_errors_use_the_common_error_body(data, login):
    client = login(data["admin"])
    response = client.put(f"/api/v1/admin/doctors/{data['doctor']}", json={"full_name": "No Specialty",
                                                                           "specialty_id": 99999},
                          headers=API_HEADERS)
    body = response.get_json()
    assert response.status_code == 422
    assert {"code", "message", "status", "request_id"} <= set(body["error"])
