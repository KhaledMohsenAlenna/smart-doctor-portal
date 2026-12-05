"""AdminCatalogController -> DoctorDirectoryService -> DAOs -> SQLite."""
from conftest import API_HEADERS, CSRF_TOKEN


def test_doctor_cannot_use_admin_api(data, login):
    assert login(data["doctor_user"]).get("/api/v1/admin/clinics").status_code == 403


def test_duplicate_specialty_is_409(data, login):
    client = login(data["admin"])
    assert client.post("/api/v1/admin/specialties", json={"name": "Neurology"}, headers=API_HEADERS).status_code == 201
    assert client.post("/api/v1/admin/specialties", json={"name": "Neurology"}, headers=API_HEADERS).status_code == 409


def test_admin_cannot_edit_another_clinic(data, login):
    response = login(data["admin"]).put(f"/api/v1/admin/clinics/{data['clinic_b']}",
                                        json={"name": "Taken", "timezone": "Europe/London"}, headers=API_HEADERS)
    assert response.status_code == 403


def test_invalid_timezone_is_422(data, login):
    response = login(data["admin"]).post("/api/v1/admin/clinics", json={"name": "New", "timezone": "Mars/Base"},
                                         headers=API_HEADERS)
    assert response.status_code == 422


def test_admin_creates_doctor_in_own_clinic(data, login):
    client = login(data["admin"])
    body = {"email": "New.Doc@Test.local", "password": "temporary-pass", "full_name": "New Doc",
            "specialty_id": data["specialty"]}
    response = client.post("/api/v1/admin/doctors", json=body, headers=API_HEADERS)
    assert response.status_code == 201 and response.get_json()["data"]["clinic_id"] == data["clinic_a"]
    assert client.post("/api/v1/admin/doctors", json=body, headers=API_HEADERS).status_code == 409


def test_admin_deactivates_doctor_from_page(data, login):
    client = login(data["admin"])
    assert b"Doctor One" in client.get("/admin/clinics").data
    response = client.post(f"/admin/doctors/{data['doctor']}/active",
                           data={"csrf_token": CSRF_TOKEN, "is_active": "false"}, follow_redirects=True)
    assert response.status_code == 200 and b"Doctor One is now inactive" in response.data


def test_missing_json_body_is_400(data, login):
    response = login(data["admin"]).post("/api/v1/admin/specialties", data="not json", headers=API_HEADERS)
    assert response.status_code == 400
