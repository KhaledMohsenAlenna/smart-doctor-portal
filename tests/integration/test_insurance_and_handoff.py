"""Phase 2: insurance catalog (admin, search filter, assistant answers), automatic staff handoff and
"did you mean" for near-miss doctor names."""
from sqlalchemy import select

from backend.models import Actor, ChatMessage, Doctor, HandoffRequest, Insurer, Role, Sender
from backend.services.assistant_service import AssistantService
from backend.services.assistant_tools import AssistantTools
from backend.services.insurance_service import InsuranceService
from conftest import API_HEADERS, CSRF_TOKEN, _save, _user


def _insurers(app, database, data, contracted=("AXA",), extra=("Allianz",)):
    with app.app_context(), database.transaction():
        ids = {}
        for name in contracted + extra:
            ids[name] = _save(database, Insurer(name=name, name_ar=None, is_active=True)).insurer_id
    with app.app_context():
        service = InsuranceService(database)
        for name in contracted:
            service.set_contract(Actor.of(*data["admin"]), ids[name], True)
    return ids


# ---------- insurance ----------
def test_admin_manages_catalog_contracts_and_doctor_lists(app, database, data, login):
    client = login(data["admin"])
    assert client.get("/admin/insurance").status_code == 200
    client.post("/admin/insurance/insurers", data={"csrf_token": CSRF_TOKEN, "name": "AXA", "name_ar": "أكسا"})
    client.post("/admin/insurance/insurers", data={"csrf_token": CSRF_TOKEN, "name": "axa"})  # duplicate: 409
    client.post("/admin/insurance/insurers", data={"csrf_token": CSRF_TOKEN, "name": "Bupa"})
    with app.app_context():
        ids = {item.name: item.insurer_id for item in database.session.execute(select(Insurer)).scalars()}
    assert set(ids) == {"AXA", "Bupa"}
    for name in ids:
        client.post(f"/admin/insurance/insurers/{ids[name]}/contract", data={"csrf_token": CSRF_TOKEN,
                                                                            "contracted": "true"})
    with app.app_context():
        doctor = database.session.get(Doctor, data["doctor"])
        assert InsuranceService(database).accepted_ids(doctor) == set(ids.values())  # no own list: all contracts
    client.post(f"/admin/insurance/doctors/{data['doctor']}", data={"csrf_token": CSRF_TOKEN,
                                                                    "insurer_id": [ids["Bupa"], "999", "x"]})
    with app.app_context():
        doctor = database.session.get(Doctor, data["doctor"])
        assert InsuranceService(database).accepted_ids(doctor) == {ids["Bupa"]}
    assert login(data["patient_user"]).get("/admin/insurance").status_code in (302, 403)


def test_admin_cannot_set_insurers_for_another_clinics_doctor(app, database, data, login):
    with app.app_context(), database.transaction():
        user = _user(database, "doc-b@test.local", Role.DOCTOR)
        doctor_b = _save(database, Doctor(user_id=user.user_id, clinic_id=data["clinic_b"],
                                          specialty_id=data["specialty"], full_name="Doctor Bee", is_active=True))
        doctor_b_id = doctor_b.doctor_id
    login(data["admin"]).post(f"/admin/insurance/doctors/{doctor_b_id}", data={"csrf_token": CSRF_TOKEN})
    with app.app_context():
        from backend.models import AuditEvent

        actions = [event.action for event in database.session.execute(select(AuditEvent)).scalars()]
    assert "DOCTOR_INSURERS_SET" not in actions


def test_search_filter_and_doctor_page_show_insurance(app, database, data, login):
    ids = _insurers(app, database, data)
    client = login(data["patient_user"])
    found = client.get(f"/api/v1/doctors?insurer_id={ids['AXA']}").get_json()["data"]
    assert {doctor["full_name"] for doctor in found} == {"Doctor One", "Doctor Two"}
    assert client.get(f"/api/v1/doctors?insurer_id={ids['Allianz']}").get_json()["data"] == []  # no contract
    assert "Insurance accepted" in client.get(f"/doctors/{data['doctor']}").get_data(as_text=True)
    assert "Any (or paying myself)" in client.get("/doctors").get_data(as_text=True)
    public = client.get(f"/api/v1/doctors/{data['doctor']}/insurers").get_json()["data"]
    assert [item["name"] for item in public] == ["AXA"]


def _ahmed(app, database, data):
    with app.app_context(), database.transaction():
        user = _user(database, "ahmed@test.local", Role.DOCTOR)
        return _save(database, Doctor(user_id=user.user_id, clinic_id=data["clinic_a"], specialty_id=data["specialty"],
                                      full_name="Dr. Ahmed Fathy", is_active=True)).doctor_id


def test_assistant_answers_insurance_questions_from_the_catalog(app, database, data):
    _ahmed(app, database, data)
    _insurers(app, database, data)
    patient = Actor.of(*data["patient_user"])
    with app.app_context():
        tools = AssistantTools(database, app.config)
        yes = tools.route(patient, "Does Dr Fathy accept AXA insurance?")
        assert yes["tool"] == "insurance" and yes["text"].startswith("Yes")
        no = tools.route(patient, "Does Dr Fathy accept Allianz insurance?")
        assert no["text"].startswith("No")
        listing = tools.route(patient, "Which doctors take AXA insurance?")
        assert "Ahmed Fathy" in listing["text"] and listing["actions"][0]["method"] == "get"
        overview = tools.route(patient, "Which insurance do you accept?")
        assert "AXA" in overview["text"] and "Allianz" not in overview["text"]
        arabic = tools.route(patient, "بتقبلوا تأمين ايه؟")
        assert arabic is not None and "AXA" in arabic["text"]


# ---------- did you mean ----------
def test_near_miss_doctor_name_gets_did_you_mean(app, database, data):
    _ahmed(app, database, data)
    patient = Actor.of(*data["patient_user"])
    with app.app_context():
        tools = AssistantTools(database, app.config)
        result = tools.route(patient, "I want to see Dr Fatty")
        assert result["tool"] == "did_you_mean" and "Ahmed Fathy" in result["text"]
        assert result["actions"][0]["method"] == "get" and result["actions"][0]["url"].startswith("/doctors/")
        exact = tools.route(patient, "Show Dr Fathy")
        assert exact is None or exact["tool"] != "did_you_mean"


def test_link_actions_render_as_links_not_forms(app, database, data, login):
    _insurers(app, database, data)
    client = login(data["patient_user"])
    client.post("/assistant/ask", data={"csrf_token": CSRF_TOKEN, "question": "Which doctors take AXA insurance?"})
    body = client.get("/dashboard").get_data(as_text=True)
    assert 'href="/doctors?insurer_id=' in body and 'action="/doctors' not in body


# ---------- automatic handoff ----------
def _assistant(app, database):
    return AssistantService(database, app.config, use_configured_llm=False)


def _tickets(app, database):
    with app.app_context():
        return database.session.execute(select(HandoffRequest)).scalars().all()


def test_two_unanswered_questions_in_a_row_open_a_ticket(app, database, data):
    patient = Actor.of(*data["patient_user"])
    with app.app_context():
        assistant = _assistant(app, database)
        first = assistant.ask(patient, "Do you have wheelchair access?")
        assert first["kind"] == "abstained" and "handoff" not in first
        second = assistant.ask(patient, "Is parking free?")
        assert second["handoff"]["reason"] == "no_answer"
        third = assistant.ask(patient, "Do you have valet parking?")
        assert "handoff" not in third  # one open ticket per chat
    assert len(_tickets(app, database)) == 1


def test_chit_chat_refusals_do_not_page_staff(app, database, data):
    patient = Actor.of(*data["patient_user"])
    with app.app_context():
        assistant = _assistant(app, database)
        assistant.ask(patient, "Who won the football match yesterday?")
        result = assistant.ask(patient, "What is the capital of France?")
        assert "handoff" not in result
    assert _tickets(app, database) == []


def test_frustration_opens_a_ticket_in_the_patients_language(app, database, data):
    patient = Actor.of(*data["patient_user"])
    with app.app_context():
        result = _assistant(app, database).ask(patient, "انت مش بتفهم، عايز اكلم حد")
        assert result["handoff"]["reason"] == "frustration" and "تذكرة" in result["handoff"]["text"]
        notices = database.session.execute(select(ChatMessage).where(ChatMessage.kind == "notice")).scalars().all()
        assert len(notices) == 1 and notices[0].sender == Sender.ASSISTANT


def test_crisis_alerts_staff_immediately(app, database, data, login):
    patient = Actor.of(*data["patient_user"])
    with app.app_context():
        result = _assistant(app, database).ask(patient, "I want to kill myself")
        assert result["kind"] == "refusal" and result["handoff"]["reason"] == "safety"
        assert "123" in result["handoff"]["text"]
    queue = login(data["admin"]).get("/admin/copilot").get_data(as_text=True)
    assert "kill myself" in queue


def test_api_returns_the_handoff_for_voice_and_chat_clients(app, database, data, login):
    client = login(data["patient_user"])
    reply = client.post("/api/v1/chat/messages", json={"question": "This is useless, let me talk to a human"},
                        headers=API_HEADERS)
    body = reply.get_json()["data"]
    assert body["handoff"]["reason"] == "frustration" and body["handoff"]["ticket_id"]
