"""ScheduleController -> ScheduleService -> DAOs -> SQLite."""
from sqlalchemy import func, select

from backend.models import AuditEvent, AvailabilitySlot, SlotStatus
from conftest import API_HEADERS, CSRF_TOKEN


def test_app_starts_and_health_is_ok(app):
    assert app.test_client().get("/api/v1/health").get_json()["status"] == "ok"


def test_without_login_api_returns_401_with_request_id(app, data):
    response = app.test_client().get("/api/v1/schedule/working-hours")
    assert response.status_code == 401
    assert response.get_json()["error"]["request_id"]


def test_patient_cannot_use_doctor_api(data, login):
    assert login(data["patient_user"]).get("/api/v1/schedule/working-hours").status_code == 403


def test_write_without_csrf_header_is_rejected(data, login):
    response = login(data["doctor_user"]).put("/api/v1/schedule/working-hours", json={"hours": []})
    assert response.status_code == 403


def test_overlapping_working_hours_return_422(data, login):
    body = {"hours": [{"weekday": 6, "start": "09:00", "end": "13:00"},
                      {"weekday": 6, "start": "12:00", "end": "15:00"}]}
    response = login(data["doctor_user"]).put("/api/v1/schedule/working-hours", json=body, headers=API_HEADERS)
    assert response.status_code == 422
    assert "overlap" in response.get_json()["error"]["message"]


def test_generate_slots_twice_creates_no_duplicates(app, database, data, login):
    client = login(data["doctor_user"])
    every_day = [{"weekday": day, "start": "09:00", "end": "11:00"} for day in range(7)]
    assert client.put("/api/v1/schedule/working-hours", json={"hours": every_day}, headers=API_HEADERS).status_code == 200

    first = client.post("/api/v1/schedule/slots/generate", json={"days": 7}, headers=API_HEADERS).get_json()["data"]
    second = client.post("/api/v1/schedule/slots/generate", json={"days": 7}, headers=API_HEADERS).get_json()["data"]
    assert first["created"] > 0 and second["created"] == 0
    with app.app_context():
        count = database.session.execute(select(func.count()).select_from(AvailabilitySlot).where(
            AvailabilitySlot.doctor_id == data["doctor"], AvailabilitySlot.status == SlotStatus.OPEN)).scalar()
    assert count == first["created"]


def test_generate_without_working_hours_returns_422(data, login):
    response = login(data["doctor_user"]).post("/api/v1/schedule/slots/generate", json={"days": 3}, headers=API_HEADERS)
    assert response.status_code == 422


def test_doctor_completes_started_appointment_and_it_is_audited(app, database, data, login):
    client = login(data["doctor_user"])
    url = f"/api/v1/schedule/appointments/{data['past_appt']}/status"
    response = client.patch(url, json={"status": "COMPLETED"}, headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["data"]["status"] == "COMPLETED"
    assert client.patch(url, json={"status": "NO_SHOW"}, headers=API_HEADERS).status_code == 409
    with app.app_context():
        actions = database.session.execute(select(AuditEvent.action)).scalars().all()
    assert "APPOINTMENT_COMPLETED" in actions


def test_future_appointment_cannot_be_closed_yet(data, login):
    url = f"/api/v1/schedule/appointments/{data['future_appt']}/status"
    assert login(data["doctor_user"]).patch(url, json={"status": "COMPLETED"}, headers=API_HEADERS).status_code == 409


def test_doctor_cannot_change_another_doctors_appointment(data, login):
    url = f"/api/v1/schedule/appointments/{data['other_appt']}/status"
    assert login(data["doctor_user"]).patch(url, json={"status": "COMPLETED"}, headers=API_HEADERS).status_code == 403


def test_workspace_page_renders_and_form_saves_hours(data, login):
    client = login(data["doctor_user"])
    page = client.get("/doctor/workspace")
    assert page.status_code == 200 and b"Doctor workspace" in page.data and b"Pat Ient" in page.data

    form = {"csrf_token": CSRF_TOKEN, "weekday": ["6", "6"], "start": ["09:00", ""], "end": ["12:00", ""]}
    response = client.post("/doctor/working-hours", data=form, follow_redirects=True)
    assert response.status_code == 200 and b"Working hours saved" in response.data


def test_form_without_csrf_token_is_rejected(data, login):
    response = login(data["doctor_user"]).post("/doctor/slots/generate", data={"days": "3"})
    assert response.status_code == 302  # redirected back with an error message, nothing generated
