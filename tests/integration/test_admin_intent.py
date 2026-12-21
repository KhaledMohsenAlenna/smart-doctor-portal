"""Admin/write requests to the assistant are redirected to the admin workflow; reply text has no stray quotes."""
import re

import pytest
from sqlalchemy import func, select

from backend.models import Doctor, Specialty
from backend.services.query_understanding import is_admin_request
from backend.services.safety_rules import CRISIS, EMERGENCY, MEDICAL, OUT_OF_SCOPE, abstain_reply, refusal_reply
from conftest import API_HEADERS, CSRF_TOKEN


def _ask(client, question):
    return client.post("/api/v1/chat/messages", json={"question": question}, headers=API_HEADERS).get_json()["data"]


# ---------- formatting ----------
def _replies():
    texts = [abstain_reply("hello"), abstain_reply("مرحبا")]
    texts += [refusal_reply(c, q) for c in (CRISIS, EMERGENCY, MEDICAL, OUT_OF_SCOPE) for q in ("hello", "مرحبا")]
    return texts


@pytest.mark.parametrize("text", _replies())
def test_staff_button_is_named_without_stray_quotes(text):
    assert '"' not in text  # no quote/period pairs that an RTL page can reorder
    assert text.count("«") == text.count("»")


def test_abstain_reply_names_the_button_in_both_languages():
    assert "press the Talk to a staff member button." in abstain_reply("hello")
    assert "«تحدث مع أحد الموظفين» (Talk to a staff member)" in abstain_reply("مرحبا")


def test_chat_bubbles_follow_their_own_text_direction(data, login):
    patient = login(data["patient_user"])
    patient.post("/assistant/ask", data={"csrf_token": CSRF_TOKEN, "question": "Do you have a swimming pool?"})
    assert '<p dir="auto">' in patient.get("/dashboard").get_data(as_text=True)


# ---------- admin intent ----------
@pytest.mark.parametrize("question", ["Can you add a new doctor?", "please create a dermatology specialty",
                                      "deactivate doctor one", "ad a new docter", "ضيف دكتور جديد",
                                      "عايز اضيف تخصص الجلديه"])
def test_admin_requests_get_directions_not_a_generic_abstain(data, login, question):
    reply = _ask(login(data["patient_user"]), question)
    assert reply["kind"] == "admin_action" and reply["intent"] == "admin_action"
    assert reply["sources"] == [] and reply["confidence"] is None and reply["suggested_action"] is None
    arabic = bool(re.search(r"[\u0600-\u06ff]", question))
    assert ("العيادات والأطباء" if arabic else "Clinics & doctors") in reply["text"]
    assert ("صفحة مراجعة" if arabic else "review page") in reply["text"]


@pytest.mark.parametrize("question", ["How can I cancel my appointment?", "can I change my doctor",
                                      "Which doctors are available?", "عايز احجز مع دكتور جلدية", "اسجل عند دكتور ازاي"])
def test_patient_questions_are_not_mistaken_for_admin_requests(question):
    assert not is_admin_request(question)


def test_admin_request_never_writes(app, database, data, login):
    def counts():
        with app.app_context():
            return (database.session.execute(select(func.count()).select_from(Doctor)).scalar_one(),
                    database.session.execute(select(func.count()).select_from(Specialty)).scalar_one())

    before = counts()
    _ask(login(data["patient_user"]), "add a new doctor called Ali to a new Neurology specialty")
    assert counts() == before


def test_safety_still_comes_first(data, login):
    patient = login(data["patient_user"])
    assert _ask(patient, "add a doctor, I have chest pain and can't breathe")["kind"] == "refusal"


def test_admin_preview_links_to_the_admin_workflow(data, login):
    page = login(data["admin"]).post("/admin/knowledge/preview",
                                     data={"csrf_token": CSRF_TOKEN, "question": "add a new specialty"},
                                     follow_redirects=True).get_data(as_text=True)
    assert 'href="/admin/clinics"' in page and 'href="/admin/ops"' in page


def test_patient_page_shows_admin_only_badge(data, login):
    patient = login(data["patient_user"])
    page = patient.post("/assistant/ask", data={"csrf_token": CSRF_TOKEN, "question": "add a new doctor"},
                        follow_redirects=True).get_data(as_text=True)
    assert "Admin-only task" in page and "/admin/clinics" not in page  # patients get no admin links


def test_admin_pages_still_require_the_admin_role(data, login):
    patient = login(data["patient_user"])
    assert patient.get("/admin/ops").status_code == 403
    assert patient.post("/api/v1/admin/specialties", json={"name": "Neurology"}, headers=API_HEADERS).status_code == 403
