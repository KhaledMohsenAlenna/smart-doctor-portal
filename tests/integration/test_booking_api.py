"""BookingController -> BookingService -> DAOs -> SQLite (UC-07, 09, 10, 11, 12, 13)."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from backend.daos.user_dao import UserDAO
from backend.models import AppointmentStatus, AvailabilitySlot, Notification, SlotStatus, utcnow
from conftest import API_HEADERS, CSRF_TOKEN, _save


@pytest.fixture
def open_slots(app, database, data):
    """Four free slots of Doctor One: one in 2 hours (inside the 24 h window) and three in later days."""
    now = utcnow().replace(second=0, microsecond=0)
    offsets = [timedelta(hours=2), timedelta(days=2), timedelta(days=3), timedelta(days=4)]
    ids = []
    with app.app_context(), database.transaction():
        for offset in offsets:
            slot = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=now + offset,
                                                    ends_at=now + offset + timedelta(minutes=30),
                                                    status=SlotStatus.OPEN, version=0))
            ids.append(slot.slot_id)
    return {"soon": ids[0], "later": ids[1:]}


def _book(client, slot_id):
    return client.post("/api/v1/appointments", json={"slot_id": slot_id}, headers=API_HEADERS)


def _slot_status(app, database, slot_id):
    with app.app_context():
        return database.session.get(AvailabilitySlot, slot_id).status


def test_search_and_free_slots_are_public(app, data, open_slots):
    client = app.test_client()
    doctors = client.get("/api/v1/doctors?q=one").get_json()["data"]
    assert [d["full_name"] for d in doctors] == ["Doctor One"]
    assert doctors[0]["next_slot"] is not None
    days = client.get(f"/api/v1/doctors/{data['doctor']}/slots").get_json()["data"]["days"]
    assert sum(len(day["slots"]) for day in days) == 4
    assert b"Doctor One" in client.get("/doctors").data


def test_book_reserves_the_slot_and_queues_a_notification(app, database, data, login, open_slots):
    client = login(data["patient_user"])
    response = _book(client, open_slots["later"][0])
    assert response.status_code == 201 and response.get_json()["data"]["status"] == "BOOKED"
    assert _slot_status(app, database, open_slots["later"][0]) == SlotStatus.BOOKED
    with app.app_context():
        types = database.session.execute(select(Notification.type)).scalars().all()
    assert [t.value for t in types] == ["BOOKED"]


def test_same_slot_cannot_be_booked_twice(app, database, data, login, open_slots):
    first = login(data["patient_user"])
    assert _book(first, open_slots["later"][0]).status_code == 201
    other = app.test_client()
    other.post("/api/v1/auth/register", json={"full_name": "Second", "email": "second@test.local",
                                               "password": "secret-pass1", "accept_privacy": True,
                                               "accept_health_data": True}, headers=API_HEADERS)
    assert _book(other, open_slots["later"][0]).status_code == 403  # email not verified yet (SD-1)
    with app.app_context(), database.transaction():
        UserDAO(database).find_by_email("second@test.local").email_verified_at = utcnow()
    response = _book(other, open_slots["later"][0])
    assert response.status_code == 409 and response.get_json()["error"]["code"] == "SLOT_UNAVAILABLE"


def test_patient_limit_of_active_appointments(data, login, open_slots):
    client = login(data["patient_user"])  # already has one upcoming appointment (future_appt)
    assert _book(client, open_slots["later"][0]).status_code == 201
    assert _book(client, open_slots["later"][1]).status_code == 201
    response = _book(client, open_slots["later"][2])
    assert response.status_code == 422 and response.get_json()["error"]["code"] == "POLICY_VIOLATION"


def test_cancel_respects_the_24_hour_window(app, database, data, login, open_slots):
    client = login(data["patient_user"])
    soon = _book(client, open_slots["soon"]).get_json()["data"]["appointment_id"]
    later = _book(client, open_slots["later"][0]).get_json()["data"]["appointment_id"]
    assert client.post(f"/api/v1/appointments/{soon}/cancel", json={}, headers=API_HEADERS).status_code == 422
    response = client.post(f"/api/v1/appointments/{later}/cancel", json={"reason": "travel"}, headers=API_HEADERS)
    assert response.status_code == 200 and response.get_json()["data"]["status"] == "CANCELLED"
    assert _slot_status(app, database, open_slots["later"][0]) == SlotStatus.OPEN


def test_reschedule_moves_in_one_step(app, database, data, login, open_slots):
    client = login(data["patient_user"])
    old_id = _book(client, open_slots["later"][0]).get_json()["data"]["appointment_id"]
    response = client.post(f"/api/v1/appointments/{old_id}/reschedule", json={"slot_id": open_slots["later"][1]},
                           headers=API_HEADERS)
    new = response.get_json()["data"]
    assert response.status_code == 200 and new["reschedule_count"] == 1
    assert _slot_status(app, database, open_slots["later"][0]) == SlotStatus.OPEN
    assert _slot_status(app, database, open_slots["later"][1]) == SlotStatus.BOOKED
    old = client.get(f"/api/v1/appointments/{old_id}").get_json()["data"]
    assert old["status"] == AppointmentStatus.CANCELLED.value


def test_patient_cannot_see_another_patients_appointment(app, data, open_slots):
    other = app.test_client()
    other.post("/api/v1/auth/register", json={"full_name": "Nosy", "email": "nosy@test.local",
                                               "password": "secret-pass1", "accept_privacy": True,
                                               "accept_health_data": True}, headers=API_HEADERS)
    assert other.get(f"/api/v1/appointments/{data['future_appt']}").status_code == 404
    assert other.post(f"/api/v1/appointments/{data['future_appt']}/cancel", json={},
                      headers=API_HEADERS).status_code == 404


def test_doctor_cannot_book(data, login, open_slots):
    assert _book(login(data["doctor_user"]), open_slots["later"][0]).status_code == 403


def test_booking_pages_flow(data, login, open_slots):
    client = login(data["patient_user"])
    slot_id = open_slots["later"][0]
    assert b"Confirm appointment" in client.get(f"/book/{slot_id}").data
    response = client.post(f"/book/{slot_id}", data={"csrf_token": CSRF_TOKEN}, follow_redirects=True)
    assert response.status_code == 200 and b"Appointment confirmed" in response.data
    assert b"My appointments" in client.get("/appointments").data
