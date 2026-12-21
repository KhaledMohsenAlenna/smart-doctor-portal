"""Hybrid assistant: staff tickets do not lock the chat, and role-scoped database tools behind the confirmation gate."""
import re
import shutil
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from backend.app import create_app
from backend.daos.base_dao import BaseDAO
from backend.models import (Appointment, AppointmentStatus, AuditEvent, AvailabilitySlot, Doctor, HandoffRequest,
                            HandoffStatus, Role, SlotStatus, Specialty, User, utcnow)
from backend.models.base import local_to_utc, to_local
from backend.services.assistant_service import CLOSED_REPLY
from conftest import API_HEADERS, CSRF_TOKEN

STAFF_LOCK_TEXT = "A staff member is handling this conversation"
DOCS = [{"title": "Insurance and location",
         "content": "The clinic accepts AXA and Allianz insurance cards.\n\n"
                    "ClinicCare is located at 12 Nile Street, Downtown Cairo, next to the metro station."},
        {"title": "Cancellation policy",
         "content": "You can cancel an appointment free of charge until 24 hours before its start time."}]


def _save(database, entity):
    return BaseDAO(database, type(entity)).save(entity)


def _cairo(days, hour, minute=0):
    local_day = to_local(utcnow(), "Africa/Cairo").date() + timedelta(days=days)
    return local_to_utc(datetime.combine(local_day, time(hour, minute)), "Africa/Cairo")


@pytest.fixture
def world(app, database, data):
    """data + an internal-medicine doctor with open slots, open cardiology slots, a cancellable appointment and
    published clinic documents."""
    app.config["DEFAULT_CLINIC_ID"] = data["clinic_a"]
    with app.app_context(), database.transaction():
        internal = _save(database, Specialty(name="Internal Medicine"))
        user = _save(database, User(email="karim@test.local", password_hash=User.hash_password("test-password-1"),
                                    role=Role.DOCTOR, status=data_status(), failed_logins=0, email_verified_at=utcnow()))
        karim = _save(database, Doctor(user_id=user.user_id, clinic_id=data["clinic_a"],
                                       specialty_id=internal.specialty_id, full_name="Dr. Karim Mansour",
                                       is_active=True))
        slots = {}
        for doctor_id, key in ((karim.doctor_id, "karim"), (data["doctor"], "cardio")):
            for days, hour in ((2, 10), (2, 11), (3, 9)):
                slot = _save(database, AvailabilitySlot(doctor_id=doctor_id, starts_at=_cairo(days, hour),
                                                        ends_at=_cairo(days, hour, 30), status=SlotStatus.OPEN,
                                                        version=1))
                slots[(key, days, hour)] = slot.slot_id
        booked = _save(database, AvailabilitySlot(doctor_id=data["doctor"], starts_at=_cairo(4, 12),
                                                  ends_at=_cairo(4, 12, 30), status=SlotStatus.BOOKED, version=1))
        patient_id = database.session.execute(select(Appointment.patient_id)).scalars().first()
        appointment = _save(database, Appointment(patient_id=patient_id, slot_id=booked.slot_id,
                                                  status=AppointmentStatus.BOOKED, reschedule_count=0,
                                                  created_at=utcnow()))
    from backend.services.knowledge_governance_service import KnowledgeGovernanceService
    from backend.models.actor import Actor
    with app.app_context():
        knowledge, admin = KnowledgeGovernanceService(database, app.config), Actor.of(*data["admin"])
        for doc in DOCS:
            document = knowledge.ingest_document(admin, doc)
            knowledge.publish_document(admin, document.document_id)
    return {**data, "internal": internal.specialty_id, "karim": karim.doctor_id, "slots": slots,
            "cancellable": appointment.appointment_id}


def data_status():
    from backend.models import AccountStatus
    return AccountStatus.ACTIVE


def _ask(client, question):
    response = client.post("/api/v1/chat/messages", json={"question": question}, headers=API_HEADERS)
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()["data"]


def _query(client, question):
    response = client.post("/api/v1/assistant/query", json={"question": question}, headers=API_HEADERS)
    assert response.status_code in (200, 201), response.get_data(as_text=True)
    return response.get_json()["data"]


def _post(client, url, **form):
    return client.post(url, data={"csrf_token": CSRF_TOKEN, **form})


def _token(body):
    return re.search(r'name="confirm_token" value="([^"]+)"', body).group(1)


def _audit(app, database):
    with app.app_context():
        return [event.action for event in database.session.execute(select(AuditEvent)).scalars()]


def _count(app, database, model, *where):
    with app.app_context():
        return database.session.execute(select(func.count()).select_from(model).where(*where)).scalar()


# ================= a) a staff ticket does not lock the chat =================
def test_chat_keeps_answering_faq_while_a_staff_ticket_is_open(app, database, world, login):
    patient = login(world["patient_user"])
    _ask(patient, "I need help with my invoice")
    ticket = patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    assert ticket.status_code == 201 and ticket.get_json()["data"]["text"].startswith("Staff ticket #")

    insurance = _ask(patient, "Which insurance cards do you accept?")
    location = _ask(patient, "Where is the clinic located?")
    doctors = _ask(patient, "i wanna Cardiologist")
    assert insurance["kind"] == "answer" and "AXA" in insurance["text"] and insurance["sources"]
    assert location["kind"] == "answer" and "Nile Street" in location["text"] and location["sources"]
    assert doctors["kind"] == "tool"
    chat = patient.get("/api/v1/chat/messages", headers=API_HEADERS).get_json()["data"]
    assert chat["status"] == "ACTIVE" and chat["open_ticket"]["status"] == "OPEN" and chat["session_ticket_open"]
    assert not any(STAFF_LOCK_TEXT in message["text"] for message in chat["messages"])
    with app.app_context():
        assert database.session.execute(select(HandoffRequest)).scalar_one().status == HandoffStatus.OPEN


def test_one_compact_banner_and_new_chat_control_while_the_ticket_is_open(world, login):
    patient = login(world["patient_user"])
    _ask(patient, "I need help with my invoice")
    patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    _ask(patient, "Which insurance cards do you accept?")
    page = patient.get("/dashboard").get_data(as_text=True)
    assert page.count("ticket-banner") == 1 and "you can keep chatting with the assistant" in page
    assert "New conversation" in page and STAFF_LOCK_TEXT not in page
    assert patient.post("/api/v1/chat/handoff", headers=API_HEADERS).status_code == 409  # one ticket per chat


def test_admin_queue_shows_the_escalated_question_not_later_chat(app, world, login):
    patient, admin = login(world["patient_user"]), login(world["admin"])
    _ask(patient, "I need help with my invoice")
    patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    _ask(patient, "Where is the clinic located?")
    tickets = _query(admin, "open support tickets")
    assert tickets["tool"] == "support_tickets" and "I need help with my invoice" in tickets["text"]
    assert "Where is the clinic located?" not in tickets["text"]


def test_resolved_ticket_can_be_reopened_and_staff_reply_lands_in_the_live_chat(app, database, world, login):
    patient, admin = login(world["patient_user"]), login(world["admin"])
    _ask(patient, "I need help with my invoice")
    patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    with app.app_context():
        handoff_id = database.session.execute(select(HandoffRequest.handoff_id)).scalar_one()
    url = f"/admin/copilot/handoffs/{handoff_id}/reply"
    review = _post(admin, url).get_data(as_text=True)
    assert _post(admin, url, confirm_token=_token(review), reply="We emailed you the invoice.").status_code == 302
    chat = patient.get("/api/v1/chat/messages", headers=API_HEADERS).get_json()["data"]
    assert chat["messages"][-1]["text"] == "We emailed you the invoice." and chat["open_ticket"] is None
    assert _ask(patient, "Which insurance cards do you accept?")["kind"] == "answer"
    assert patient.post("/api/v1/chat/handoff", headers=API_HEADERS).status_code == 201  # reopened
    with app.app_context():
        assert database.session.execute(select(HandoffRequest)).scalar_one().status == HandoffStatus.OPEN


def test_closed_chat_reply_is_not_the_staff_lock_message():
    assert STAFF_LOCK_TEXT not in CLOSED_REPLY


# ================= b) specialty search reads real doctors and slots =================
@pytest.mark.parametrize("question", ["عايز دكتور بطنه", "عايز دكتور باطنة", "I need an internist"])
def test_arabic_and_english_synonyms_find_the_internal_medicine_doctor(world, login, question):
    reply = _ask(login(world["patient_user"]), question)
    assert reply["kind"] == "tool" and reply["tool"] == "search_doctors"
    # the reply speaks the language of the question; the rows keep the stored (English) record
    assert ("د. كريم منصور" if question[0] > "z" else "Dr. Karim Mansour") in reply["text"]
    assert any(row["doctor"] == "Dr. Karim Mansour" for row in reply["rows"])
    slot_ids = {world["slots"][("karim", 2, 10)], world["slots"][("karim", 2, 11)]}
    assert {action["url"] for action in reply["actions"]} >= {f"/assistant/actions/book/{sid}" for sid in slot_ids}


@pytest.mark.parametrize("question", ["i wanna Cardiologist", "I need a cardiologst", "دكتور قلب"])
def test_cardiology_search_lists_real_cardiologists_with_free_slots(world, login, question):
    reply = _ask(login(world["patient_user"]), question)
    assert reply["tool"] == "search_doctors" and "Doctor One" in reply["text"] and "Dr. Karim" not in reply["text"]
    assert any(action["url"] == f"/assistant/actions/book/{world['slots'][('cardio', 2, 10)]}"
               for action in reply["actions"])


def test_booking_request_picks_the_exact_time_asked_for(world, login):
    reply = _ask(login(world["patient_user"]), "احجز مع دكتور بطنه بعد بكرة الساعة 11")
    assert reply["tool"] == "book" and reply["write"] is True
    assert reply["actions"][0]["url"] == f"/assistant/actions/book/{world['slots'][('karim', 2, 11)]}"


def test_specialty_the_clinic_does_not_offer_is_said_honestly(world, login):
    reply = _ask(login(world["patient_user"]), "عايز دكتور جلديه")
    assert reply["tool"] == "search_doctors" and "الجلدية" in reply["text"]  # answered in the language of the question
    assert not any("/assistant/actions/book/" in action["url"] for action in reply["actions"])
    assert "الباطنة" in reply["text"]  # lists the specialties that do exist


@pytest.mark.parametrize("question", ["How can I cancel my appointment?", "Is parking available?",
                                      "Which insurance cards do you accept?"])
def test_policy_and_faq_questions_still_use_rag(world, login, question):
    assert _ask(login(world["patient_user"]), question)["kind"] != "tool"


def test_my_appointments_reads_only_my_own(world, login):
    reply = _ask(login(world["patient_user"]), "show my appointments")
    assert reply["tool"] == "my_appointments" and f"#{world['cancellable']}" in reply["text"]


DEV_DB = Path(__file__).resolve().parents[2] / "portal_dev.db"


@pytest.mark.skipif(not DEV_DB.exists(), reason="portal_dev.db is not present")
def test_specialty_search_reads_portal_dev_db(tmp_path):
    """Runs on a copy of portal_dev.db (the real file is never written)."""
    copy = tmp_path / "portal_dev_copy.db"
    shutil.copy(DEV_DB, copy)
    app = create_app("testing", {"DATABASE_URL": f"sqlite:///{copy.as_posix()}"})
    try:
        from backend.models.actor import Actor
        from backend.services.assistant_tools import AssistantTools
        database = app.extensions["database"]
        with app.app_context():
            patient = database.session.execute(select(User).where(User.role == Role.PATIENT)).scalars().first()
            if patient is None:
                pytest.skip("portal_dev.db has no patient")
            doctors = database.session.execute(select(Doctor).where(Doctor.is_active.is_(True))).scalars().all()
            tools, actor = AssistantTools(database, app.config), Actor.of(patient.user_id, Role.PATIENT, None)
            cardio = tools.route(actor, "i wanna Cardiologist")
            internal = tools.route(actor, "عايز دكتور بطنه")
            cardiologists = [doctor.full_name for doctor in doctors if doctor.specialty.name == "Cardiology"]
            if cardiologists:
                assert cardio["tool"] == "search_doctors" and cardiologists[0] in cardio["text"]
                open_slots = database.session.execute(select(AvailabilitySlot.slot_id).where(
                    AvailabilitySlot.status == SlotStatus.OPEN, AvailabilitySlot.starts_at > utcnow())).scalars().all()
                assert all(int(action["url"].rsplit("/", 1)[1]) in open_slots for action in cardio["actions"])
            has_internal = any(doctor.specialty.name == "Internal Medicine" for doctor in doctors)
            assert internal["tool"] == "search_doctors"
            assert "الباطنة" in internal["text"] or has_internal
            assert has_internal or not any("/book/" in action["url"] for action in internal["actions"])
    finally:
        app.extensions["database"].dispose()


# ================= c) writes need the two-step gate; wrong roles get 403 =================
def test_booking_needs_review_then_confirmation_and_is_audited(app, database, world, login):
    patient = login(world["patient_user"])
    slot_id = world["slots"][("karim", 2, 10)]
    before = _count(app, database, Appointment)
    review = _post(patient, f"/assistant/actions/book/{slot_id}")
    body = review.get_data(as_text=True)
    assert review.status_code == 200 and "Patient: Pat Ient" in body and "Doctor: Dr. Karim Mansour" in body
    assert "Date:" in body and "Time: 10:00" in body
    assert _count(app, database, Appointment) == before  # step 1 wrote nothing
    assert _post(patient, f"/assistant/actions/book/{slot_id}", confirm_token="forged").status_code == 403
    assert _post(patient, f"/assistant/actions/book/{slot_id}", confirm_token=_token(body)).status_code == 302
    assert _count(app, database, Appointment) == before + 1 and "APPOINTMENT_BOOKED" in _audit(app, database)


def test_cancel_needs_review_then_confirmation(app, database, world, login):
    patient = login(world["patient_user"])
    reply = _ask(patient, "I want to cancel my appointment")
    url = f"/assistant/actions/cancel/{world['cancellable']}"
    assert reply["tool"] == "cancel" and any(action["url"] == url for action in reply["actions"])
    body = _post(patient, url).get_data(as_text=True)
    assert "Cancel an appointment" in body and "APPOINTMENT_CANCELLED" not in _audit(app, database)
    assert _post(patient, url, confirm_token=_token(body)).status_code == 302
    assert "APPOINTMENT_CANCELLED" in _audit(app, database)


def test_reschedule_keeps_the_new_slot_inside_the_signed_token(app, database, world, login):
    patient = login(world["patient_user"])
    url = f"/assistant/actions/reschedule/{world['cancellable']}"
    new_slot = world["slots"][("cardio", 3, 9)]
    body = _post(patient, url, slot_id=new_slot).get_data(as_text=True)
    assert "To:" in body
    other = world["slots"][("cardio", 2, 10)]
    assert _post(patient, url, confirm_token=_token(body), slot_id=other).status_code == 302  # form slot ignored
    with app.app_context():
        moved = database.session.execute(select(Appointment).where(
            Appointment.rescheduled_from_id == world["cancellable"])).scalar_one()
        assert moved.slot_id == new_slot
    assert "APPOINTMENT_RESCHEDULED" in _audit(app, database)


def test_add_doctor_needs_review_and_a_typed_temporary_password(app, database, world, login):
    admin = login(world["admin"])
    reply = _query(admin, "add doctor Mona Adel, Internal Medicine, mona.adel@test.local")
    action = reply["actions"][0]
    assert reply["tool"] == "add_doctor" and action["url"] == "/assistant/actions/doctor"
    before = _count(app, database, Doctor)
    body = _post(admin, action["url"], **action["fields"]).get_data(as_text=True)
    assert "Doctor: Dr. Mona Adel" in body and 'type="password"' in body and _count(app, database, Doctor) == before
    token = _token(body)
    done = _post(admin, action["url"], confirm_token=token, temporary_password="temp-pass-123")
    assert done.status_code == 302 and _count(app, database, Doctor) == before + 1
    assert "DOCTOR_CREATED" in _audit(app, database)


def test_add_specialty_and_change_doctor_specialty_go_through_the_gate(app, database, world, login):
    admin = login(world["admin"])
    add = _query(admin, "ضيف تخصص عيون")["actions"][0]
    body = _post(admin, add["url"], **add["fields"]).get_data(as_text=True)
    assert "New specialty: Ophthalmology" in body
    assert _post(admin, add["url"], confirm_token=_token(body)).status_code == 302
    assert _count(app, database, Specialty, Specialty.name == "Ophthalmology") == 1

    move = _query(admin, "move Dr Karim Mansour to Ophthalmology")
    assert move["tool"] == "update_doctor"
    action = move["actions"][0]
    body = _post(admin, action["url"], **action["fields"]).get_data(as_text=True)
    assert "From: Internal Medicine" in body and "To: Ophthalmology" in body
    assert _post(admin, action["url"], confirm_token=_token(body)).status_code == 302
    assert "DOCTOR_UPDATED" in _audit(app, database)


def test_deactivation_proposal_warns_about_upcoming_appointments(world, login):
    reply = _query(login(world["admin"]), "deactivate Doctor One")
    assert reply["tool"] == "deactivate_doctor" and "upcoming booked appointment" in reply["text"]
    assert reply["actions"][0]["url"].endswith("/deactivate")


@pytest.mark.parametrize("who,url,form", [
    ("doctor_user", "/assistant/actions/book/1", {}),
    ("admin", "/assistant/actions/book/1", {}),
    ("doctor_user", "/assistant/actions/cancel/1", {}),
    ("patient_user", "/assistant/actions/doctor", {"full_name": "X", "specialty_id": 1, "email": "x@y.z"}),
    ("doctor_user", "/assistant/actions/doctor", {"full_name": "X", "specialty_id": 1, "email": "x@y.z"}),
    ("patient_user", "/assistant/actions/specialty", {"name": "Neurology"}),
    ("patient_user", "/doctor/copilot/slots/1/close", {}),
    ("patient_user", "/admin/ops/doctors/1/deactivate", {}),
])
def test_wrong_roles_get_403_on_every_action_endpoint(world, login, who, url, form):
    assert _post(login(world[who]), url, **form).status_code == 403


def test_wrong_role_write_requests_are_refused_in_chat(world, login):
    doctor = _query(login(world["doctor_user"]), "book an appointment for my patient tomorrow")
    assert doctor["tool"] == "refusal" and not doctor["actions"]
    doctor_admin = _query(login(world["doctor_user"]), "add specialty Neurology")
    assert doctor_admin["tool"] == "refusal"
    patient = _ask(login(world["patient_user"]), "add a new doctor please")
    assert patient["kind"] == "admin_action" and not patient.get("actions")


def test_doctor_tools_are_scoped_to_their_own_schedule(world, login):
    doctor = login(world["doctor_user"])
    slots = _query(doctor, "close my 10:00 slot after tomorrow")
    own = world["slots"][("cardio", 2, 10)]
    assert slots["tool"] == "slot_action" and slots["actions"][0]["url"] == f"/doctor/copilot/slots/{own}/close"
    karim_slot = world["slots"][("karim", 2, 10)]
    assert all(str(karim_slot) not in action["url"] for action in slots["actions"])
    assert _post(doctor, f"/doctor/copilot/slots/{karim_slot}/close").status_code == 403  # another doctor's slot


def test_staff_assistant_page_panel_shows_proposals(world, login):
    admin = login(world["admin"])
    response = _post(admin, "/assistant/tools/ask", question="clinic kpis")
    assert response.status_code == 302 and "/admin/copilot" in response.headers["Location"]
    page = admin.get("/admin/copilot").get_data(as_text=True)
    assert "Ask the assistant" in page and "Clinic KPIs (live)" in page
    assert _post(login(world["patient_user"]), "/assistant/tools/ask", question="kpis").status_code == 403


def test_safety_comes_before_tools(world, login):
    reply = _ask(login(world["patient_user"]), "I have chest pain, book a cardiologist")
    assert reply["kind"] == "refusal" and "123" in reply["text"]


# ================= the reply speaks the language of the question =================
def test_arabic_question_gets_arabic_names_dates_and_buttons(world, login):
    patient = login(world["patient_user"])
    arabic = _ask(patient, "عايز دكتور باطنة")
    english = _ask(patient, "I need an internist")
    assert "د. كريم منصور" in arabic["text"] and "الباطنة" in arabic["text"] and "Karim" not in arabic["text"]
    assert re.search(r"(الاثنين|الثلاثاء|الأربعاء|الخميس|الجمعة|السبت|الأحد) \d+ \S+، 10:00 ص", arabic["text"])
    assert all(action["label"].startswith("احجز د. كريم منصور") for action in arabic["actions"])
    assert all(action["fields"] == {"lang": "ar"} for action in arabic["actions"])
    assert "Dr. Karim Mansour" in english["text"] and not re.search(r"[\u0600-\u06FF]", english["text"])
    assert all(action["label"].startswith("Book Dr. Karim Mansour") for action in english["actions"])


def test_doctor_name_typed_in_arabic_matches_the_english_record(world, login):
    reply = _ask(login(world["patient_user"]), "عايز احجز عند دكتور كريم")
    assert reply["tool"] == "book" and "د. كريم منصور" in reply["text"]
    assert {action["url"] for action in reply["actions"]} >= {
        f"/assistant/actions/book/{world['slots'][('karim', 2, 10)]}"}


def test_arabic_policy_question_is_answered_in_arabic_with_citations(world, login):
    patient = login(world["patient_user"])
    arabic = _ask(patient, "بتقبلوا تأمين AXA؟")
    english = _ask(patient, "Which insurance cards do you accept?")
    assert arabic["kind"] == "answer"  # documents are English: an Arabic lead, then the quote, with its source
    if True:
        assert arabic["text"].startswith("ده المكتوب في مستندات العيادة") and arabic["sources"]
    assert english["kind"] == "answer" and not english["text"].startswith("ده المكتوب")


def test_staff_ticket_notice_follows_the_chat_language(world, login):
    patient = login(world["patient_user"])
    _ask(patient, "محتاج مساعدة في الفاتورة")
    ticket = patient.post("/api/v1/chat/handoff", headers=API_HEADERS).get_json()["data"]
    assert ticket["text"].startswith("تذكرة الدعم رقم #")
    again = patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    assert again.status_code == 409 and "مفتوحة بالفعل" in again.get_json()["error"]["message"]


def test_arabic_staff_ticket_still_shows_the_escalated_question_to_the_admin(app, world, login):
    patient = login(world["patient_user"])
    _ask(patient, "محتاج مساعدة في الفاتورة")
    patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    _ask(patient, "بتقبلوا تأمين AXA؟")
    reply = _query(login(world["admin"]), "show open tickets")
    assert "محتاج مساعدة في الفاتورة" in reply["text"] and "AXA" not in reply["text"]


def test_review_page_speaks_arabic_when_the_chat_was_arabic(world, login):
    patient = login(world["patient_user"])
    slot_id = world["slots"][("karim", 2, 10)]
    arabic = _post(patient, f"/assistant/actions/book/{slot_id}", lang="ar").get_data(as_text=True)
    english = _post(patient, f"/assistant/actions/book/{slot_id}").get_data(as_text=True)
    assert "حجز ميعاد" in arabic and "د. كريم منصور" in arabic and "10:00 ص" in arabic
    assert "Book an appointment" in english and "Dr. Karim Mansour" in english
    assert _post(patient, f"/assistant/actions/book/{slot_id}", confirm_token=_token(arabic)).status_code == 302


def test_doctor_and_admin_tools_answer_arabic_in_arabic(world, login):
    doctor = _query(login(world["doctor_user"]), "جدول مواعيدي بعد بكره")
    admin = _query(login(world["admin"]), "اعرض دكاترة العيادة والتخصصات")
    assert admin["tool"] == "catalog" and "د. كريم منصور" in admin["text"] and "الباطنة" in admin["text"]
    assert doctor["tool"] == "day_schedule" and doctor["text"].startswith("جدولك يوم ")


def test_arabic_display_keeps_unknown_names_in_english():
    from backend.services import arabic_display as ar
    assert ar.person("Dr. Ahmed Fathy") == "د. أحمد فتحي"
    assert ar.person("Doctor One") == "Doctor One"  # never half-translated or guessed
    assert ar.clinic("ClinicCare Nasr City") == "كلينك كير مدينة نصر" and ar.clinic("Clinic A") == "Clinic A"
    assert ar.clock("15:30") == "3:30 م" and ar.clock("00:00") == "12:00 ص" and ar.specialty("Unknown") == "Unknown"
    assert ar.latin_spellings("أحمد") == {"ahmed", "ahmad"}
