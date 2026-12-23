"""Phase 2: receptionist console, family members (dependents), waitlist offers and no-show risk."""
import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from backend.adapters.notify import senders_for
from backend.models import (Actor, Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot, BookingChannel,
                            Channel, Patient, Role, SlotStatus, SupportStaff, User, WaitlistEntry, WaitlistStatus,
                            utcnow)
from backend.models.exceptions import (ConflictException, NotFoundException, PolicyViolationException,
                                       SlotUnavailableException)
from backend.services.auth_service import AuthService
from backend.services.booking_service import BookingService
from backend.services.family_service import FamilyService
from backend.services.no_show import level_for, risk_for
from backend.services.reception_service import ReceptionService
from backend.services.waitlist_service import WaitlistService
from conftest import API_HEADERS, CSRF_TOKEN, _save, _user


# ---------- helpers ----------
@pytest.fixture
def reception(app, database, data):
    with app.app_context(), database.transaction():
        user = _user(database, "front@test.local", Role.SUPPORT)
        _save(database, SupportStaff(user_id=user.user_id, clinic_id=data["clinic_a"], full_name="Front Desk"))
        return (user.user_id, Role.SUPPORT, data["clinic_a"])


def _slot(app, database, doctor_id, start, status=SlotStatus.OPEN):
    with app.app_context(), database.transaction():
        slot = _save(database, AvailabilitySlot(doctor_id=doctor_id, starts_at=start,
                                                ends_at=start + timedelta(minutes=30), status=status, version=0))
        return slot.slot_id


def _patient(app, database, email, name, phone=None):
    with app.app_context(), database.transaction():
        user = _user(database, email, Role.PATIENT)
        patient = _save(database, Patient(user_id=user.user_id, full_name=name, phone=phone))
        return (user.user_id, Role.PATIENT, None), patient.patient_id


def _token(response):
    return re.search(r'name="confirm_token" value="([^"]+)"', response.get_data(as_text=True)).group(1)


def _later(hours):
    return utcnow().replace(microsecond=0) + timedelta(hours=hours)


# ---------- reception ----------
def test_support_sign_in_takes_the_clinic_and_name_of_the_receptionist(app, database, data, reception):
    with app.app_context():
        user = database.session.get(User, reception[0])
        identity = AuthService(database, app.config).session_identity(user)
    assert identity["clinic_id"] == data["clinic_a"] and identity["display_name"] == "Front Desk"


def test_console_lists_the_clinic_day_and_is_for_reception_only(app, database, data, login, reception):
    page = login(reception).get("/reception")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "Pat Ient" in body and "Doctor One" in body and "Schedule conflicts" in body
    assert login(data["patient_user"]).get("/reception").status_code == 403
    assert login(data["admin"]).get("/reception").status_code == 403
    assert login(reception).get("/").headers["Location"].endswith("/reception")


def test_reception_of_another_clinic_sees_nothing_of_this_clinic(app, database, data, login):
    with app.app_context(), database.transaction():
        user = _user(database, "front-b@test.local", Role.SUPPORT)
        _save(database, SupportStaff(user_id=user.user_id, clinic_id=data["clinic_b"], full_name="Desk B"))
        other = (user.user_id, Role.SUPPORT, data["clinic_b"])
    client = login(other)
    assert "Pat Ient" not in client.get("/reception").get_data(as_text=True)
    with app.app_context():
        service = ReceptionService(database, app.config)
        with pytest.raises(NotFoundException):
            service.check_in(Actor.of(*other), data["future_appt"])
        assert service.find_patients(Actor.of(*other), "Pat Ient") == []  # names: own clinic's patients only


def test_check_in_on_the_day_only_and_once(app, database, data, reception):
    actor = Actor.of(*reception)
    with app.app_context():
        appointment = database.session.get(Appointment, data["future_appt"])
        start = appointment.slot.starts_at
        service = ReceptionService(database, app.config)
        with pytest.raises(ConflictException):
            service.check_in(actor, data["future_appt"], now=start - timedelta(days=2))
        service.check_in(actor, data["future_appt"], now=start - timedelta(minutes=10))
        with pytest.raises(ConflictException):
            service.check_in(actor, data["future_appt"], now=start - timedelta(minutes=5))
        assert database.session.get(Appointment, data["future_appt"]).checked_in_at is not None
        actions = [event.action for event in database.session.execute(select(AuditEvent)).scalars()]
    assert "PATIENT_CHECKED_IN" in actions


def test_find_patients_by_exact_phone_or_clinic_name(app, database, data, reception):
    _, other_id = _patient(app, database, "walkin@test.local", "Hala Walkin", "+201009998887")
    actor = Actor.of(*reception)
    with app.app_context():
        service = ReceptionService(database, app.config)
        assert [p["full_name"] for p in service.find_patients(actor, "+20 100 999 8887")] == ["Hala Walkin"]
        assert [p["full_name"] for p in service.find_patients(actor, "walkin@test.local")] == ["Hala Walkin"]
        assert service.find_patients(actor, "Hala") == []  # never seen by this clinic: no browsing by name
        assert [p["full_name"] for p in service.find_patients(actor, "pat ")] == ["Pat Ient"]
        assert service.find_patients(actor, "ab") == []


def test_register_phone_patient_without_email_has_no_placeholder_and_no_password(app, database, data, login,
                                                                                 reception):
    client = login(reception)
    response = client.post("/reception/patients", data={"csrf_token": CSRF_TOKEN, "full_name": "Samir Phone",
                                                        "phone": "0100 111 2222", "language": "ar",
                                                        "consent_verbal": "yes"})
    assert response.status_code == 302 and "patient_id=" in response.headers["Location"]
    with app.app_context():
        patient = database.session.execute(select(Patient).where(Patient.full_name == "Samir Phone")).scalar_one()
        user = database.session.get(User, patient.user_id)
        assert patient.phone == "+201001112222" and user.email is None
        assert user.phone_e164 == "+201001112222" and user.phone_verified_at is None
        assert not user.verify_password("") and user.preferred_language == "ar"
    duplicate = client.post("/reception/patients", data={"csrf_token": CSRF_TOKEN, "full_name": "Again",
                                                         "phone": "01001112222", "consent_verbal": "yes"})
    assert duplicate.status_code == 302  # flashed 409, nothing created
    with app.app_context():
        assert database.session.execute(select(Patient).where(Patient.full_name == "Again")).first() is None


def test_register_with_email_sends_a_set_password_link(app, database, data, login, reception):
    outbox = senders_for(app)[Channel.EMAIL].outbox
    before = len(outbox)
    login(reception).post("/reception/patients", data={"csrf_token": CSRF_TOKEN, "full_name": "Rana Mail",
                                                       "phone": "01223334444", "email": "rana@test.local",
                                                       "consent_verbal": "yes"})
    assert len(outbox) == before + 1 and outbox[-1].to == "rana@test.local"


def test_reception_books_by_phone_through_the_gate_without_email_verification(app, database, data, login,
                                                                              reception):
    identity, patient_id = _patient(app, database, "unverified@test.local", "Nadia Phone", "01055556666")
    with app.app_context(), database.transaction():
        patient = database.session.get(Patient, patient_id)
        database.session.get(User, patient.user_id).email_verified_at = None
    slot_id = _slot(app, database, data["doctor"], _later(30))
    client = login(reception)
    fields = {"patient_id": patient_id, "slot_id": slot_id, "channel": "PHONE", "csrf_token": CSRF_TOKEN}
    preview = client.post("/reception/book", data=fields)
    assert preview.status_code == 200 and "Nadia Phone" in preview.get_data(as_text=True)
    with app.app_context():
        assert database.session.get(AvailabilitySlot, slot_id).status == SlotStatus.OPEN  # preview writes nothing
    token = _token(preview)
    done = client.post("/reception/book", data={"csrf_token": CSRF_TOKEN, "confirm_token": token})
    assert done.status_code == 302 and done.headers["Location"].endswith("/reception")
    assert client.post("/reception/book", data={"csrf_token": CSRF_TOKEN,
                                                "confirm_token": token}).status_code == 302  # replay refused
    with app.app_context():
        rows = database.session.execute(select(Appointment).where(Appointment.patient_id == patient_id)).scalars().all()
        assert len(rows) == 1
        assert rows[0].booking_channel == BookingChannel.PHONE and rows[0].booked_by_user_id == reception[0]
        actions = [event.action for event in database.session.execute(select(AuditEvent)).scalars()]
    assert "APPOINTMENT_BOOKED_BY_STAFF" in actions


def test_reception_cannot_book_another_clinics_slot(app, database, data, reception):
    with app.app_context(), database.transaction():
        from backend.models import Doctor

        user = _user(database, "doc-b@test.local", Role.DOCTOR)
        doctor_b = _save(database, Doctor(user_id=user.user_id, clinic_id=data["clinic_b"],
                                          specialty_id=data["specialty"], full_name="Doctor Bee", is_active=True))
        doctor_b_id = doctor_b.doctor_id
    slot_id = _slot(app, database, doctor_b_id, _later(30))
    with app.app_context():
        patient_id = database.session.execute(select(Patient.patient_id)).scalars().first()
        service = ReceptionService(database, app.config)
        with pytest.raises(NotFoundException):
            service.book(Actor.of(*reception), {"patient_id": patient_id, "slot_id": slot_id, "channel": "PHONE"})
        with pytest.raises(NotFoundException):
            service.open_slots(Actor.of(*reception), doctor_b_id)


def test_booking_page_flow_renders(app, database, data, login, reception):
    client = login(reception)
    assert "Find the patient" in client.get("/reception/book").get_data(as_text=True)
    with app.app_context():
        patient_id = database.session.execute(select(Patient.patient_id)).scalars().first()
    _slot(app, database, data["doctor"], _later(26))
    body = client.get(f"/reception/book?patient_id={patient_id}&doctor_id={data['doctor']}"
                      f"&date={(utcnow() + timedelta(hours=26 + 2)).date().isoformat()}").get_data(as_text=True)
    assert "Pat Ient" in body and "Show free times" in body


# ---------- family ----------
def test_family_member_bookings_count_per_person(app, database, data, login):
    patient = Actor.of(*data["patient_user"])
    start = _later(48)
    mine, childs = _slot(app, database, data["doctor"], start), None
    with app.app_context():
        from backend.models import Doctor

        other = database.session.execute(select(Doctor).where(Doctor.doctor_id != data["doctor"])).scalars().first()
    childs = _slot(app, database, other.doctor_id, start)  # same time, another doctor
    with app.app_context():
        booking = BookingService(database, app.config)
        guardian = booking.patient_for(patient)
        child = FamilyService(database).add(patient, guardian, {"full_name": "Kid Ient", "relationship": "child"})
        booking.book(patient, mine)
        view = booking.book(patient, childs, dependent_id=child["dependent_id"])  # parent takes the child: allowed
        assert view["for"] == "Kid Ient"
        third = _slot(app, database, data["doctor"], start + timedelta(minutes=10))
        with pytest.raises(ConflictException):
            booking.book(patient, third, dependent_id=child["dependent_id"])  # the child cannot be in two places
        with pytest.raises(ConflictException):
            FamilyService(database).remove(patient, guardian, child["dependent_id"])  # has an upcoming visit
    page = login(data["patient_user"]).get("/appointments").get_data(as_text=True)
    assert "Kid Ient" in page


def test_dependents_are_private_to_their_guardian(app, database, data, login):
    stranger_identity, _ = _patient(app, database, "stranger@test.local", "Stranger")
    with app.app_context():
        booking = BookingService(database, app.config)
        owner = booking.patient_for(Actor.of(*data["patient_user"]))
        child = FamilyService(database).add(Actor.of(*data["patient_user"]), owner,
                                            {"full_name": "Kid", "relationship": "CHILD"})
        slot_id = _slot(app, database, data["doctor"], _later(50))
        with pytest.raises(NotFoundException):
            booking.book(Actor.of(*stranger_identity), slot_id, dependent_id=child["dependent_id"])
    client = login(data["patient_user"])
    page = client.get("/family")
    assert page.status_code == 200 and "Kid" in page.get_data(as_text=True)
    added = client.post("/family/dependents", data={"csrf_token": CSRF_TOKEN, "full_name": "Grandma",
                                                     "relationship": "PARENT", "date_of_birth": "1950-02-01"})
    assert added.status_code == 302
    assert "Grandma" in client.get("/family").get_data(as_text=True)
    assert client.post("/family/dependents", data={"csrf_token": CSRF_TOKEN, "full_name": "X",
                                                   "relationship": "BOSS"}).status_code == 302  # flashed 422
    assert login(data["doctor_user"]).get("/family").status_code == 302  # patients only (flash + redirect)


# ---------- waitlist ----------
def test_freed_slot_is_held_for_the_first_waiting_patient(app, database, data, login):
    first_identity, _ = _patient(app, database, "first@test.local", "First Waiter")
    second_identity, _ = _patient(app, database, "second@test.local", "Second Waiter")
    taken = _slot(app, database, data["doctor"], _later(30), SlotStatus.OPEN)
    with app.app_context():
        booking = BookingService(database, app.config)
        waitlist = WaitlistService(database, app.config)
        booking.book(Actor.of(*data["patient_user"]), taken)
        appointment_id = database.session.execute(select(Appointment.appointment_id).where(
            Appointment.slot_id == taken, Appointment.status == AppointmentStatus.BOOKED)).scalar_one()
        for identity in (first_identity, second_identity):
            actor = Actor.of(*identity)
            waitlist.join(actor, booking.patient_for(actor), data["doctor"])
        with pytest.raises(ConflictException):
            waitlist.join(Actor.of(*first_identity), booking.patient_for(Actor.of(*first_identity)), data["doctor"])

        booking.cancel(Actor.of(*data["patient_user"]), appointment_id)
        entries = database.session.execute(select(WaitlistEntry).order_by(WaitlistEntry.entry_id)).scalars().all()
        assert [entry.status for entry in entries] == [WaitlistStatus.OFFERED, WaitlistStatus.WAITING]
        assert entries[0].offered_slot_id == taken
        # held: hidden from the public list and refused to everyone else
        days = booking.available_slots(data["doctor"])["days"]
        assert taken not in [slot["slot_id"] for day in days for slot in day["slots"]]
        with pytest.raises(SlotUnavailableException):
            booking.book(Actor.of(*second_identity), taken)
        booking.book(Actor.of(*first_identity), taken)
        assert database.session.get(WaitlistEntry, entries[0].entry_id).status == WaitlistStatus.BOOKED


def test_lapsed_offer_passes_to_the_next_and_offers_are_sent(app, database, data, login):
    first_identity, _ = _patient(app, database, "first@test.local", "First Waiter")
    second_identity, _ = _patient(app, database, "second@test.local", "Second Waiter")
    slot_id = _slot(app, database, data["doctor"], _later(30), SlotStatus.BLOCKED)
    with app.app_context():
        booking = BookingService(database, app.config)
        waitlist = WaitlistService(database, app.config, senders_for(app))
        for identity in (first_identity, second_identity):
            actor = Actor.of(*identity)
            waitlist.join(actor, booking.patient_for(actor), data["doctor"])
        with database.transaction():
            slot = database.session.get(AvailabilitySlot, slot_id)
            slot.reopen()
            database.session.flush()
            first = waitlist.offer_slot(slot, utcnow())
        outbox = senders_for(app)[Channel.EMAIL].outbox
        before = len(outbox)
        assert waitlist.dispatch_offers()["sent"] == 1
        assert outbox[-1].to == "first@test.local" and "held for you" in outbox[-1].body
        assert len(outbox) == before + 1 and waitlist.dispatch_offers()["sent"] == 0  # once only

        assert waitlist.expire_offers(now=utcnow() + timedelta(minutes=31)) == 1
        entries = {entry.entry_id: entry for entry in database.session.execute(select(WaitlistEntry)).scalars()}
        assert entries[first.entry_id].status == WaitlistStatus.EXPIRED
        second = [entry for entry in entries.values() if entry.entry_id != first.entry_id][0]
        assert second.status == WaitlistStatus.OFFERED and second.offered_slot_id == slot_id


def test_declining_an_offer_passes_the_slot_on(app, database, data, login):
    first_identity, _ = _patient(app, database, "first@test.local", "First Waiter")
    second_identity, _ = _patient(app, database, "second@test.local", "Second Waiter")
    slot_id = _slot(app, database, data["doctor"], _later(30), SlotStatus.BLOCKED)
    with app.app_context():
        booking = BookingService(database, app.config)
        waitlist = WaitlistService(database, app.config)
        for identity in (first_identity, second_identity):
            actor = Actor.of(*identity)
            waitlist.join(actor, booking.patient_for(actor), data["doctor"])
        with database.transaction():
            slot = database.session.get(AvailabilitySlot, slot_id)
            slot.reopen()
            database.session.flush()
            first = waitlist.offer_slot(slot, utcnow())
    client = login(first_identity)
    assert "Time held for you" in client.get("/family").get_data(as_text=True)
    assert client.post(f"/waitlist/{first.entry_id}/leave", data={"csrf_token": CSRF_TOKEN}).status_code == 302
    with app.app_context():
        offered = database.session.execute(select(WaitlistEntry).where(
            WaitlistEntry.status == WaitlistStatus.OFFERED)).scalar_one()
        assert offered.entry_id != first.entry_id and offered.offered_slot_id == slot_id


def test_join_waitlist_from_the_doctor_page(app, database, data, login):
    client = login(data["patient_user"])
    assert "Join the waitlist" in client.get(f"/doctors/{data['doctor']}").get_data(as_text=True)
    assert client.post("/waitlist", data={"csrf_token": CSRF_TOKEN, "doctor_id": data["doctor"]}).status_code == 302
    listed = client.get("/api/v1/waitlist", headers=API_HEADERS).get_json()["data"]
    assert [entry["doctor"] for entry in listed] == ["Doctor One"]


# ---------- no-show risk ----------
@pytest.mark.parametrize("no_shows, attended, level", [(0, 5, None), (1, 9, None), (1, 2, "medium"),
                                                       (2, 2, "high"), (3, 20, "high")])
def test_no_show_levels(no_shows, attended, level):
    assert level_for(no_shows, attended) == level


def test_no_show_risk_shows_to_reception_and_the_doctor(app, database, data, login, reception):
    with app.app_context(), database.transaction():
        for days in (10, 20):
            start = utcnow() - timedelta(days=days)
            slot = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=start,
                                                    ends_at=start + timedelta(minutes=30), status=SlotStatus.BOOKED,
                                                    version=1))
            patient_id = database.session.get(Appointment, data["future_appt"]).patient_id
            _save(database, Appointment(patient_id=patient_id, slot_id=slot.slot_id,
                                        status=AppointmentStatus.NO_SHOW, reschedule_count=0, created_at=start))
    with app.app_context():
        assert risk_for(database, [patient_id])[patient_id]["level"] == "high"
    assert "No-show risk" in login(reception).get("/reception").get_data(as_text=True)
    assert "No-show risk" in login(data["doctor_user"]).get("/doctor/workspace").get_data(as_text=True)
