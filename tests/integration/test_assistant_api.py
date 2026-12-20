"""KnowledgeAdmin + Chat controllers -> services -> SQLite (UC-17, UC-18, UC-31, UC-32)."""
from conftest import API_HEADERS, CSRF_TOKEN

POLICY = {
    "title": "Cancellation policy",
    "content": "You can cancel an appointment free of charge until 24 hours before its start time.\n\n"
               "The clinic accepts AXA and Allianz insurance cards.",
}


def _create_and_publish(client):
    created = client.post("/api/v1/knowledge/documents", json=POLICY, headers=API_HEADERS)
    assert created.status_code == 201 and created.get_json()["data"]["status"] == "DRAFT"
    document_id = created.get_json()["data"]["document_id"]
    assert client.post(f"/api/v1/knowledge/documents/{document_id}/publish", headers=API_HEADERS).status_code == 200
    return document_id


def _ask(client, question):
    response = client.post("/api/v1/chat/messages", json={"question": question}, headers=API_HEADERS)
    assert response.status_code == 201
    return response.get_json()["data"]


def test_assistant_uses_only_published_documents(data, login):
    admin, patient = login(data["admin"]), login(data["patient_user"])
    created = admin.post("/api/v1/knowledge/documents", json=POLICY, headers=API_HEADERS).get_json()["data"]
    assert _ask(patient, "How can I cancel my appointment?")["kind"] == "abstained"  # still a draft

    admin.post(f"/api/v1/knowledge/documents/{created['document_id']}/publish", headers=API_HEADERS)
    answer = _ask(patient, "How can I cancel my appointment?")
    assert answer["kind"] == "answer" and "24 hours" in answer["text"]
    assert answer["sources"] == ["Cancellation policy v1"]

    admin.post(f"/api/v1/knowledge/documents/{created['document_id']}/unpublish", headers=API_HEADERS)
    assert _ask(patient, "How can I cancel my appointment?")["kind"] == "abstained"


def test_unrelated_question_abstains(data, login):
    _create_and_publish(login(data["admin"]))
    patient = login(data["patient_user"])
    assert _ask(patient, "Do you have wheelchair access?")["kind"] == "abstained"  # clinic topic, no document
    assert _ask(patient, "Who won the football match yesterday?")["kind"] == "refusal"  # not a clinic topic


def test_medical_advice_and_emergencies_are_refused(data, login):
    _create_and_publish(login(data["admin"]))
    patient = login(data["patient_user"])
    assert _ask(patient, "What dose of antibiotics should I take?")["kind"] == "refusal"
    emergency = _ask(patient, "I have chest pain right now")
    assert emergency["kind"] == "refusal" and "123" in emergency["text"]


def test_handoff_opens_a_ticket_and_the_assistant_keeps_answering(data, login):
    # The staff ticket no longer locks the chat (it used to answer every turn with a "staff member" notice).
    _create_and_publish(login(data["admin"]))
    patient = login(data["patient_user"])
    _ask(patient, "Which insurance do you accept?")
    assert patient.post("/api/v1/chat/handoff", headers=API_HEADERS).status_code == 201
    assert patient.post("/api/v1/chat/handoff", headers=API_HEADERS).status_code == 409  # one open ticket per chat
    assert _ask(patient, "Which insurance do you accept?")["kind"] == "answer"
    history = patient.get("/api/v1/chat/messages").get_json()["data"]
    assert history["status"] == "ACTIVE" and len(history["messages"]) == 5
    assert history["open_ticket"]["status"] == "OPEN"


def test_published_document_cannot_be_edited_or_deleted(data, login):
    admin = login(data["admin"])
    document_id = _create_and_publish(admin)
    assert admin.put(f"/api/v1/knowledge/documents/{document_id}", json=POLICY, headers=API_HEADERS).status_code == 409
    assert admin.delete(f"/api/v1/knowledge/documents/{document_id}", headers=API_HEADERS).status_code == 409


def test_only_admins_manage_knowledge(data, login):
    assert login(data["patient_user"]).get("/api/v1/knowledge/documents").status_code == 403
    assert login(data["admin"]).get("/api/v1/chat/messages").status_code == 403


def test_dashboard_and_admin_pages(data, login):
    admin = login(data["admin"])
    response = admin.post("/admin/knowledge", data=dict(POLICY, csrf_token=CSRF_TOKEN), follow_redirects=True)
    assert response.status_code == 200 and b"Cancellation policy" in response.data
    patient = login(data["patient_user"])
    page = patient.get("/dashboard")
    assert page.status_code == 200 and b"Clinic assistant" in page.data
    response = patient.post("/assistant/ask", data={"csrf_token": CSRF_TOKEN, "question": "opening hours?"},
                            follow_redirects=True)
    assert response.status_code == 200 and b"opening hours?" in response.data


def test_arabic_medical_question_is_refused_with_staff_option(data, login):
    reply = _ask(login(data["patient_user"]), "أخد كام حباية بنادول؟")
    assert reply["kind"] == "refusal" and reply["sources"] == []
    assert "Talk to a staff member" in reply["text"] and "طبية" in reply["text"]


def test_emergency_reply_is_still_given_after_handoff(data, login):
    patient = login(data["patient_user"])
    _ask(patient, "Which insurance do you accept?")
    patient.post("/api/v1/chat/handoff", headers=API_HEADERS)
    reply = _ask(patient, "عندي وجع في صدري")
    assert reply["kind"] == "refusal" and "123" in reply["text"]
