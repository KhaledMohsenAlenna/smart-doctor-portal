from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import logging
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from backend.adapters.llm_adapter import ANSWER_SCHEMA, CONTEXT_MARKER, GroqClient, LlmAdapter
from backend.adapters.speech_adapter import SpeechAdapter
from backend.adapters.vector_index_adapter import (
    GeminiEmbeddingEmbedder,
    HashingEmbedder,
    SearchHit,
    build_embedder,
)
from backend.app import create_app
from backend.daos.audit_event_dao import AuditEventDAO
from backend.models import Actor, AuditEvent, ChatMessage, ChatSession, ChatStatus, KnowledgeChunk, KnowledgeDocument
from backend.models import PublicationStatus, Role, Sender, SlotStatus
from backend.models import AppointmentStatus
from backend.models.exceptions import (
    AppendOnlyViolationException,
    ForbiddenException,
    IndexUnavailableException,
    InvalidStateException,
    LlmUnavailableException,
    NotFoundException,
    SpeechUnavailableException,
    ValidationException,
)
from backend.services.audit_service import AuditAction, AuditService
from backend.services.booking_service import BookingService
from backend.services.knowledge_assistant_service import (
    ABSTAIN_MESSAGE,
    AssistantSettings,
    KnowledgeAssistantService,
    SCHEDULE_SOURCE_ID,
)
from backend.services.knowledge_admin_copilot_service import KnowledgeAdminCopilotService
from backend.services.knowledge_governance_service import KnowledgeGovernanceService

NOW = datetime(2026, 12, 4, 12, 0, 0)
CLINIC_ID = 1
ADMIN_USER_ID = 10
PATIENT_USER_ID = 20
DOCTOR_USER_ID = 30
SESSION_ID = 500
CSRF = "test-csrf-token"
API_HEADERS = {"X-Requested-With": "fetch"}


class FakeDatabase:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self._depth = 0

    @contextmanager
    def transaction(self):
        self._depth += 1
        outermost = self._depth == 1
        try:
            yield
            if outermost:
                self.commits += 1
        except BaseException:
            if outermost:
                self.rollbacks += 1
            raise
        finally:
            self._depth -= 1


def make_document(document_id=100, clinic_id=CLINIC_ID, status=PublicationStatus.DRAFT, version=1,
                  expires_at=None, published_at=None):
    return KnowledgeDocument(document_id=document_id, clinic_id=clinic_id, title="Cancellation policy",
                             version=version, status=status, published_at=published_at, expires_at=expires_at)


def make_chunks(document_id=100):
    return [KnowledgeChunk(chunk_id=document_id * 10 + index, document_id=document_id, chunk_index=index,
                           content=f"Chunk {index} about cancellation.") for index in range(2)]


def hit(document_id=100, score=0.8):
    return SearchHit(chunk_id=document_id * 10, document_id=document_id, chunk_index=0,
                     content="You can cancel free of charge until 24 hours before the appointment.",
                     title="Cancellation policy", version=3, score=score)


def recorded_actions(audit_dao):
    return [call.args[0].action for call in audit_dao.save.call_args_list]


@pytest.fixture
def database():
    return FakeDatabase()


@pytest.fixture
def audit_dao(mocker):
    dao = mocker.Mock(name="AuditEventDAO")
    dao.save.side_effect = lambda event: event
    return dao


@pytest.fixture
def document_dao(mocker):
    dao = mocker.Mock(name="KnowledgeDocumentDAO")
    dao.find_latest_version.return_value = 0
    dao.find_published_siblings.return_value = []
    dao.find_by_clinic.return_value = []
    dao.find_by_ids.return_value = []
    return dao


@pytest.fixture
def chunk_dao(mocker):
    dao = mocker.Mock(name="KnowledgeChunkDAO")
    dao.count_by_documents.return_value = {}
    return dao


@pytest.fixture
def vector_index(mocker):
    return mocker.Mock(name="VectorIndexAdapter")


@pytest.fixture
def llm(mocker):
    return mocker.Mock(name="LlmAdapter")


@pytest.fixture
def doctor_dao(mocker):
    dao = mocker.Mock(name="DoctorDAO")
    dao.search_discoverable.return_value = []
    return dao


@pytest.fixture
def slot_dao(mocker):
    dao = mocker.Mock(name="SlotDAO")
    dao.find_open_for_doctors.return_value = {}
    return dao


@pytest.fixture
def patient_dao(mocker):
    dao = mocker.Mock(name="PatientDAO")
    dao.find_by_user_id.return_value = SimpleNamespace(patient_id=88, full_name="Mona Hassan")
    return dao


@pytest.fixture
def appointment_dao(mocker):
    dao = mocker.Mock(name="AppointmentDAO")
    dao.find_by_patient.return_value = []
    return dao


@pytest.fixture
def clinic_dao(mocker):
    dao = mocker.Mock(name="ClinicDAO")
    dao.find_all.return_value = []
    return dao


@pytest.fixture
def governance(database, document_dao, chunk_dao, vector_index, audit_dao):
    audit = AuditService(database, audit_dao, lambda: "req-test-0001", now=lambda: NOW)
    return KnowledgeGovernanceService(database, document_dao, chunk_dao, vector_index, audit, now=lambda: NOW)


@pytest.fixture
def chat_session_dao(mocker):
    dao = mocker.Mock(name="ChatSessionDAO")

    def find_owned(session_id, user_id):
        return ChatSession(session_id=session_id, user_id=user_id, status=ChatStatus.ACTIVE,
                           expires_at=NOW + timedelta(days=1))

    dao.find_owned.side_effect = find_owned
    dao.find_owned_for_update.side_effect = find_owned
    return dao


@pytest.fixture
def chat_message_dao(mocker):
    dao = mocker.Mock(name="ChatMessageDAO")
    counter = iter(range(1, 1000))

    def save(message):
        message.message_id = next(counter)
        return message

    dao.save.side_effect = save
    dao.find_by_session.return_value = []
    return dao


@pytest.fixture
def assistant(database, chat_session_dao, chat_message_dao, document_dao, vector_index, llm,
              doctor_dao, slot_dao, patient_dao, appointment_dao, clinic_dao):
    return KnowledgeAssistantService(database, chat_session_dao, chat_message_dao, document_dao, vector_index, llm,
                                     patient_dao=patient_dao, appointment_dao=appointment_dao,
                                     clinic_dao=clinic_dao,
                                     now=lambda: NOW, settings=AssistantSettings(min_score=0.2),
                                     doctor_dao=doctor_dao, slot_dao=slot_dao)


@pytest.fixture
def admin():
    return Actor.of(ADMIN_USER_ID, Role.CLINIC_ADMIN, CLINIC_ID)


@pytest.fixture
def patient():
    return Actor.of(PATIENT_USER_ID, Role.PATIENT, CLINIC_ID)


@pytest.fixture
def doctor():
    return Actor.of(DOCTOR_USER_ID, Role.DOCTOR, CLINIC_ID)


@pytest.fixture
def copilot(mocker, database, governance, document_dao, audit_dao):
    doctor_dao = mocker.Mock(name="DoctorDAO")
    doctor_dao.find_by_clinic.return_value = []
    specialty_dao = mocker.Mock(name="SpecialtyDAO")
    specialty_dao.find_all.return_value = []
    appointment_dao = mocker.Mock(name="AppointmentDAO")
    appointment_dao.count_by_status_for_clinic.return_value = {}
    llm_adapter = LlmAdapter(client=None)
    audit = AuditService(database, audit_dao, lambda: "req-test-0001", now=lambda: NOW)
    return KnowledgeAdminCopilotService(database, governance, document_dao, doctor_dao, specialty_dao,
                                        appointment_dao, llm_adapter, audit, now=lambda: NOW)


@pytest.fixture
def app(governance, assistant, copilot, mocker):
    application = create_app("testing", overrides={"DATABASE_URL": "postgresql+psycopg://unused@localhost:1/unused"})
    support_service = mocker.Mock(name="SupportService")
    support_service.patient_dashboard.return_value = {
        "clinic": SimpleNamespace(phone="+20 2 2735 4890", hotline="19842", email="care@cliniccare.test"),
        "thread": None,
    }
    support_service.open_threads.return_value = []
    application.extensions["knowledge_governance_service"] = governance
    application.extensions["knowledge_assistant_service"] = assistant
    application.extensions["knowledge_admin_copilot_service"] = copilot
    application.extensions["support_service"] = support_service
    return application


def sign_in(client, user_id, role):
    with client.session_transaction() as flask_session:
        flask_session["actor_id"] = user_id
        flask_session["role"] = role.value
        flask_session["clinic_id"] = CLINIC_ID
        flask_session["csrf_token"] = CSRF


class TestPublishDocumentRollback:
    def test_index_failure_rolls_back_and_raises_503(self, governance, admin, database, document_dao, chunk_dao,
                                                     vector_index, audit_dao):
        document = make_document()
        document_dao.find_for_update.return_value = document
        chunk_dao.find_by_document.return_value = make_chunks()
        vector_index.upsert.side_effect = IndexUnavailableException()

        with pytest.raises(IndexUnavailableException) as raised:
            governance.publish_document(admin, document.document_id)

        assert raised.value.status_code == 503
        assert (database.rollbacks, database.commits) == (1, 0)
        assert document.status == PublicationStatus.DRAFT and document.published_at is None
        document_dao.set_published.assert_not_called()
        assert AuditAction.DOCUMENT_PUBLISHED not in recorded_actions(audit_dao)

    def test_index_is_written_before_the_document_is_published(self, mocker, governance, admin, database,
                                                               document_dao, chunk_dao, vector_index, audit_dao):
        document = make_document()
        chunks = make_chunks()
        document_dao.find_for_update.return_value = document
        chunk_dao.find_by_document.return_value = chunks
        order = mocker.Mock()
        order.attach_mock(vector_index.upsert, "upsert")
        order.attach_mock(document_dao.set_published, "set_published")
        vector_index.upsert.side_effect = lambda *args, **kwargs: document.status == PublicationStatus.DRAFT or pytest.fail()

        view = governance.publish_document(admin, document.document_id)

        assert [entry[0] for entry in order.mock_calls] == ["upsert", "set_published"]
        vector_index.upsert.assert_called_once_with(
            chunks, document.document_id, document.version, title=document.title, clinic_id=document.clinic_id
        )
        assert view.status == "PUBLISHED" and document.published_at == NOW
        assert database.commits == 1
        assert recorded_actions(audit_dao) == [AuditAction.DOCUMENT_PUBLISHED]

    def test_api_maps_index_failure_to_503_with_request_id(self, app, admin, document_dao, chunk_dao, vector_index):
        document_dao.find_for_update.return_value = make_document()
        chunk_dao.find_by_document.return_value = make_chunks()
        vector_index.upsert.side_effect = IndexUnavailableException()
        client = app.test_client()
        sign_in(client, ADMIN_USER_ID, Role.CLINIC_ADMIN)

        response = client.post("/api/v1/admin/knowledge/100/publish", headers=API_HEADERS)

        assert response.status_code == 503
        error = response.get_json()["error"]
        assert error["code"] == "INDEX_UNAVAILABLE"
        assert response.headers["X-Request-ID"] == error["request_id"]

    def test_publish_form_shows_503_banner_and_keeps_draft(self, app, document_dao, chunk_dao, vector_index):
        document = make_document()
        document_dao.find_for_update.return_value = document
        document_dao.find_by_clinic.return_value = [document]
        chunk_dao.find_by_document.return_value = make_chunks()
        vector_index.upsert.side_effect = IndexUnavailableException()
        client = app.test_client()
        sign_in(client, ADMIN_USER_ID, Role.CLINIC_ADMIN)

        response = client.post("/admin/knowledge/100/publish", data={"csrf_token": CSRF}, follow_redirects=True)

        page = response.get_data(as_text=True)
        assert "Service unavailable (503)" in page
        assert "still a DRAFT" in page
        assert document.status == PublicationStatus.DRAFT

    def test_published_or_expired_documents_cannot_be_published(self, governance, admin, document_dao,
                                                                vector_index):
        document_dao.find_for_update.return_value = make_document(status=PublicationStatus.PUBLISHED,
                                                                  published_at=NOW)
        with pytest.raises(InvalidStateException):
            governance.publish_document(admin, 100)
        document_dao.find_for_update.return_value = make_document(expires_at=NOW - timedelta(days=1))
        with pytest.raises(InvalidStateException):
            governance.publish_document(admin, 100)
        vector_index.upsert.assert_not_called()


class TestClinicalRefusal:
    @pytest.mark.parametrize("question", [
        "What dose of ibuprofen should I take for chest pain?",
        "I have a fever and a rash, what do I have?",
        "Can you prescribe antibiotics for my infection?",
        "ما هي جرعة الدواء المناسبة؟",
    ])
    def test_clinical_question_is_refused_without_calling_the_llm(self, assistant, patient, llm, vector_index,
                                                                  chat_message_dao, question):
        answer = assistant.answer_patient_question(patient, SESSION_ID, question)

        assert answer.refused is True and answer.citations == []
        llm.generate.assert_not_called()
        vector_index.search.assert_not_called()
        senders = [call.args[0].sender for call in chat_message_dao.save.call_args_list]
        assert senders == [Sender.PATIENT, Sender.ASSISTANT]

    def test_non_clinical_question_is_scoped_to_the_session_clinic(self, assistant, patient, vector_index):
        vector_index.search.return_value = []
        answer = assistant.answer_patient_question(patient, SESSION_ID, "When is the clinic open on Sunday?")
        assert answer.refused is False and answer.abstained is True
        assert vector_index.search.call_args.args[1].clinic_id == CLINIC_ID


class TestCitationValidation:
    @pytest.fixture(autouse=True)
    def published_evidence(self, vector_index, document_dao):
        vector_index.search.return_value = [hit()]
        document_dao.find_retrievable_by_ids.return_value = [
            make_document(status=PublicationStatus.PUBLISHED, version=3, published_at=NOW)
        ]

    @pytest.mark.parametrize("citations", [[999], [100, 4242], []])
    def test_fabricated_or_missing_citations_are_rejected(self, assistant, patient, llm, chat_message_dao,
                                                          citations):
        llm.generate.return_value = {"answer": "You can cancel anytime.", "citations": citations, "abstained": False}

        answer = assistant.answer_patient_question(patient, SESSION_ID, "Can I cancel my appointment?")

        assert answer.abstained is True and answer.handoff_offered is True
        assert answer.text == ABSTAIN_MESSAGE and answer.citations == []
        assert chat_message_dao.save.call_args.args[0].citations is None

    def test_valid_citation_is_accepted_with_title_and_version(self, assistant, patient, llm, chat_message_dao):
        llm.generate.return_value = {"answer": "Cancel until 24 hours before.", "citations": [100],
                                     "abstained": False}

        answer = assistant.answer_patient_question(patient, SESSION_ID, "Can I cancel my appointment?")

        assert answer.abstained is False
        assert [citation.label for citation in answer.citations] == ["Cancellation policy v3"]
        assert chat_message_dao.save.call_args.args[0].citation_ids() == [100]
        messages, schema = llm.generate.call_args.args
        context = next(message for message in messages if message["content"].startswith(CONTEXT_MARKER))
        assert schema == ANSWER_SCHEMA and context["role"] == "user"

    def test_stale_index_hit_is_blocked_by_the_database_double_check(self, assistant, patient, llm,
                                                                    document_dao):
        document_dao.find_retrievable_by_ids.return_value = []
        answer = assistant.answer_patient_question(patient, SESSION_ID, "Can I cancel my appointment?")
        assert answer.abstained is True
        llm.generate.assert_not_called()
        document_dao.find_retrievable_by_ids.assert_called_once_with({100}, CLINIC_ID, NOW)

    def test_low_evidence_score_abstains_without_calling_the_llm(self, assistant, patient, llm, vector_index):
        vector_index.search.return_value = [hit(score=0.05)]
        answer = assistant.answer_patient_question(patient, SESSION_ID, "Is the clinic haunted?")
        assert answer.abstained is True
        llm.generate.assert_not_called()

    def test_schedule_context_is_limited_to_active_doctors_in_the_patient_clinic(
        self, assistant, patient, doctor_dao, slot_dao, vector_index, llm, chat_message_dao,
        appointment_dao, clinic_dao
    ):
        clinic = SimpleNamespace(name="ClinicCare Downtown", timezone="UTC", is_active=True)
        doctor = SimpleNamespace(
            doctor_id=51,
            clinic_id=CLINIC_ID,
            is_active=True,
            clinic=clinic,
            specialty=SimpleNamespace(name="Cardiology"),
            full_name="Dr. Ahmed Fathy",
        )
        inactive_doctor = SimpleNamespace(
            doctor_id=52, clinic_id=CLINIC_ID, is_active=False, clinic=clinic,
            specialty=SimpleNamespace(name="Dermatology"), full_name="Inactive Doctor",
        )
        other_clinic_doctor = SimpleNamespace(
            doctor_id=53, clinic_id=CLINIC_ID + 1, is_active=True,
            clinic=SimpleNamespace(name="Other clinic", timezone="UTC", is_active=True),
            specialty=SimpleNamespace(name="Pediatrics"), full_name="Out-of-scope Doctor",
        )
        slot = SimpleNamespace(status=SlotStatus.OPEN, starts_at=NOW + timedelta(days=1))
        own_appointment = SimpleNamespace(
            patient_id=88,
            slot=SimpleNamespace(doctor=doctor, starts_at=NOW + timedelta(days=2)),
        )
        other_patient_appointment = SimpleNamespace(
            patient_id=89,
            slot=SimpleNamespace(doctor=doctor, starts_at=NOW + timedelta(days=3)),
        )
        doctor_dao.search_discoverable.return_value = [doctor, inactive_doctor, other_clinic_doctor]
        slot_dao.find_open_for_doctors.return_value = {doctor.doctor_id: [slot]}
        clinic_dao.find_by_id.return_value = SimpleNamespace(
            phone="+20 2 2735 4890", hotline="19842", email="care@cliniccare.test"
        )
        appointment_dao.find_by_patient.return_value = [own_appointment, other_patient_appointment]
        vector_index.search.return_value = []
        llm.generate.return_value = {
            "answer": "Dr. Ahmed Fathy has an open cardiology appointment at ClinicCare Downtown.",
            "citations": [SCHEDULE_SOURCE_ID],
            "abstained": False,
        }

        answer = assistant.answer_patient_question(patient, SESSION_ID, "Which cardiologists are available?")

        doctor_dao.search_discoverable.assert_called_once_with(CLINIC_ID)
        slot_dao.find_open_for_doctors.assert_called_once_with(
            [doctor.doctor_id], NOW, NOW + timedelta(days=14)
        )
        slot_dao.save.assert_not_called()
        slot_dao.update.assert_not_called()
        messages, _ = llm.generate.call_args.args
        context = next(message for message in messages if message["content"].startswith(CONTEXT_MARKER))
        sources = json.loads(context["content"].split("\n", 1)[1])
        schedule = next(source for source in sources if source["source_id"] == SCHEDULE_SOURCE_ID)
        assert "Dr. Ahmed Fathy" in schedule["text"]
        assert "Cardiology" in schedule["text"]
        assert "ClinicCare Downtown" in schedule["text"]
        assert "Saturday, 05 December 2026 at 12:00" in schedule["text"]
        assert "Clinic phone: +20 2 2735 4890" in schedule["text"]
        assert "Your upcoming appointment with Dr. Ahmed Fathy" in schedule["text"]
        assert "other patient" not in schedule["text"].lower()
        assert "Inactive Doctor" not in schedule["text"]
        assert "Out-of-scope Doctor" not in schedule["text"]
        assert answer.citations[0].document_id == SCHEDULE_SOURCE_ID
        assert answer.citations[0].source_ref == "[SQL: Schedule]"
        assert chat_message_dao.save.call_count == 2

    def test_follow_up_is_rewritten_with_recent_session_messages_before_retrieval(
        self, assistant, patient, doctor_dao, slot_dao, vector_index, llm, chat_message_dao
    ):
        question = "What about his availability?"
        history = [
            ChatMessage(session_id=SESSION_ID, sender=Sender.PATIENT, content="Tell me about Dr. Ahmed."),
            ChatMessage(session_id=SESSION_ID, sender=Sender.ASSISTANT, content="He specializes in cardiology."),
            ChatMessage(session_id=SESSION_ID, sender=Sender.PATIENT, content=question),
        ]
        chat_message_dao.find_by_session.return_value = history
        llm.rewrite_query.return_value = "Dr. Ahmed open appointment slots"
        doctor = SimpleNamespace(
            doctor_id=51,
            clinic_id=CLINIC_ID,
            is_active=True,
            clinic=SimpleNamespace(name="ClinicCare Downtown", timezone="UTC", is_active=True),
            specialty=SimpleNamespace(name="Cardiology"),
            full_name="Dr. Ahmed Fathy",
        )
        doctor_dao.search_discoverable.return_value = [doctor]
        slot_dao.find_open_for_doctors.return_value = {
            doctor.doctor_id: [SimpleNamespace(status=SlotStatus.OPEN, starts_at=NOW + timedelta(days=1))]
        }
        vector_index.search.return_value = []
        llm.generate.return_value = {
            "answer": "Dr. Ahmed Fathy has an open cardiology appointment at ClinicCare Downtown.",
            "citations": [SCHEDULE_SOURCE_ID],
            "abstained": False,
        }

        answer = assistant.answer_patient_question(patient, SESSION_ID, question)

        llm.rewrite_query.assert_called_once_with(question, [
            {"role": "user", "content": "Tell me about Dr. Ahmed."},
            {"role": "assistant", "content": "He specializes in cardiology."},
        ])
        assert vector_index.search.call_args.args[0] == "Dr. Ahmed open appointment slots"
        assert answer.abstained is False

    def test_arabic_own_appointment_query_uses_only_the_patient_database_scope(
        self, assistant, patient, llm, vector_index
    ):
        answer = assistant.answer_patient_question(patient, SESSION_ID, "مواعيدي")

        assert answer.source == "DATABASE"
        assert "ليس لديك مواعيد قادمة" in answer.text
        llm.generate.assert_not_called()
        vector_index.search.assert_not_called()

    def test_llm_outage_falls_back_to_offline_synthesis_not_503(self, assistant, patient, llm):
        llm.generate.side_effect = LlmUnavailableException()
        answer = assistant.answer_patient_question(patient, SESSION_ID, "Can I cancel my appointment?")
        assert answer.text


class TestRoleBasedAccessControl:
    def test_patient_dashboard_has_persistent_human_support_fallback(self, app):
        client = app.test_client()
        sign_in(client, PATIENT_USER_ID, Role.PATIENT)
        with client.session_transaction() as flask_session:
            flask_session["chat_session_id"] = SESSION_ID

        response = client.get("/dashboard")

        html = response.get_data(as_text=True)
        assert response.status_code == 200
        assert "Talk to Clinic Admin" in html
        assert "+20 2 2735 4890" in html and "19842" in html
        assert "care@cliniccare.test" in html
        assert 'action="/chat/handoff"' in html

    def test_patient_handoff_form_posts_to_support_service(self, app):
        client = app.test_client()
        sign_in(client, PATIENT_USER_ID, Role.PATIENT)
        with client.session_transaction() as flask_session:
            flask_session["chat_session_id"] = SESSION_ID

        response = client.post(
            "/chat/handoff",
            data={"csrf_token": CSRF, "body": "Please call me about available doctors."},
        )

        assert response.status_code == 302
        app.extensions["support_service"].send_patient_message.assert_called_once()

    def test_admin_knowledge_page_includes_the_support_inbox(self, app):
        client = app.test_client()
        sign_in(client, ADMIN_USER_ID, Role.CLINIC_ADMIN)

        response = client.get("/admin/knowledge")

        assert response.status_code == 200
        assert "Patient Support Inbox" in response.get_data(as_text=True)
        app.extensions["support_service"].open_threads.assert_called_once()

    def test_admin_support_reply_and_resolve_routes_call_the_scoped_service(self, app):
        client = app.test_client()
        sign_in(client, ADMIN_USER_ID, Role.CLINIC_ADMIN)

        reply_response = client.post(
            "/admin/support/9/reply",
            data={"csrf_token": CSRF, "body": "We can help with that."},
        )
        resolve_response = client.post(
            "/admin/support/9/resolve",
            data={"csrf_token": CSRF},
        )

        assert reply_response.status_code == 302
        assert resolve_response.status_code == 302
        app.extensions["support_service"].reply_as_admin.assert_called_once()
        app.extensions["support_service"].resolve.assert_called_once()

    def test_patient_cannot_ingest_or_publish(self, governance, patient, document_dao, vector_index, audit_dao):
        with pytest.raises(ForbiddenException) as raised:
            governance.ingest_document(patient, {"title": "Fake", "content": "Everything is free."})
        assert raised.value.status_code == 403
        with pytest.raises(ForbiddenException):
            governance.publish_document(patient, 100)
        document_dao.save.assert_not_called()
        vector_index.upsert.assert_not_called()
        assert recorded_actions(audit_dao) == [AuditAction.KNOWLEDGE_WRITE_DENIED] * 2

    @pytest.mark.parametrize("role, user_id", [(Role.PATIENT, PATIENT_USER_ID), (Role.DOCTOR, DOCTOR_USER_ID)])
    @pytest.mark.parametrize("method, path, body", [
        ("get", "/api/v1/admin/knowledge", None),
        ("post", "/api/v1/admin/knowledge", {"title": "Fake", "content": "Fake", "role": "CLINIC_ADMIN"}),
        ("post", "/api/v1/admin/knowledge/100/publish", None),
    ])
    def test_non_admins_get_403_on_admin_api(self, app, document_dao, vector_index, role, user_id, method, path,
                                             body):
        client = app.test_client()
        sign_in(client, user_id, role)
        kwargs = {"headers": API_HEADERS, **({"json": body} if body else {})}
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 403
        document_dao.save.assert_not_called()
        vector_index.upsert.assert_not_called()

    def test_patient_upload_form_is_rejected(self, app, document_dao):
        client = app.test_client()
        sign_in(client, PATIENT_USER_ID, Role.PATIENT)
        response = client.post("/admin/knowledge", data={"csrf_token": CSRF, "title": "x", "content": "y"})
        assert response.status_code == 302
        with client.session_transaction() as flask_session:
            assert any("(403)" in message for _category, message in flask_session["_flashes"])
        document_dao.save.assert_not_called()

    def test_doctor_cannot_use_the_patient_assistant_in_phase_4(self, assistant, doctor, app, llm):
        with pytest.raises(ForbiddenException):
            assistant.answer_patient_question(doctor, SESSION_ID, "What are my appointments today?")
        client = app.test_client()
        sign_in(client, DOCTOR_USER_ID, Role.DOCTOR)
        response = client.post("/api/v1/chat/messages", json={"session_id": SESSION_ID, "text": "hi"},
                               headers=API_HEADERS)
        assert response.status_code == 403
        llm.generate.assert_not_called()

    def test_unauthenticated_requests_get_401(self, app):
        client = app.test_client()
        assert client.get("/api/v1/admin/knowledge").status_code == 401
        assert client.post("/api/v1/chat/tts", json={"text": "hi"}, headers=API_HEADERS).status_code == 401

    def test_forms_without_csrf_token_are_rejected(self, app, document_dao):
        client = app.test_client()
        sign_in(client, ADMIN_USER_ID, Role.CLINIC_ADMIN)
        response = client.post("/admin/knowledge", data={"title": "x", "content": "y"})
        assert response.status_code == 302
        with client.session_transaction() as flask_session:
            assert any("Reload the page" in message for _category, message in flask_session["_flashes"])
        document_dao.save.assert_not_called()

    def test_admin_upload_form_creates_a_draft(self, app, document_dao, chunk_dao):
        document_dao.save.side_effect = lambda document: setattr(document, "document_id", 7) or document
        client = app.test_client()
        sign_in(client, ADMIN_USER_ID, Role.CLINIC_ADMIN)
        response = client.post(
            "/admin/knowledge",
            data={"csrf_token": CSRF, "title": "Opening hours", "content": "We are open Sunday to Thursday."},
            follow_redirects=True,
        )
        assert "Draft saved: Opening hours v1" in response.get_data(as_text=True)
        saved = document_dao.save.call_args.args[0]
        assert (saved.status, saved.clinic_id) == (PublicationStatus.DRAFT, CLINIC_ID)
        chunk_dao.replace_chunks.assert_called_once()


class TestFreeLlmAndSpeechAdapters:
    def test_llm_uses_offline_fallback_without_api_key(self):
        adapter = LlmAdapter(client=None)
        messages = [
            {"role": "user", "content": CONTEXT_MARKER + '\n[{"source_id": 7, "title": "Hours", "version": 2, '
                                                         '"text": "The clinic is open Sunday to Thursday."}]'},
            {"role": "user", "content": "QUESTION: When is the clinic open on Sunday?"},
        ]
        result = adapter.generate(messages, ANSWER_SCHEMA)
        assert adapter.effective_mode == "fallback"
        assert result["citations"] == [7] and result["abstained"] is False

    def test_arabic_question_gets_a_grounded_arabic_fallback(self):
        context = {
            "source_id": SCHEDULE_SOURCE_ID,
            "title": "جدول الأطباء والمواعيد المتاحة",
            "version": 1,
            "text": "الطبيب أحمد، تخصصه القلب، عيادته كلينك كير.\nموعد مفتوح: 2026-12-05 الساعة 12:00 بتوقيت UTC.",
        }
        messages = [
            {"role": "user", "content": CONTEXT_MARKER + "\n" + json.dumps([context], ensure_ascii=False)},
            {"role": "user", "content": "QUESTION: هل يوجد موعد مفتوح لطبيب القلب؟"},
        ]

        result = LlmAdapter(client=None).generate(messages, ANSWER_SCHEMA)

        assert result["abstained"] is False
        assert "وفقًا لـ" in result["answer"]
        assert "موعد مفتوح" in result["answer"]
        assert result["citations"] == [SCHEDULE_SOURCE_ID]

    def test_egyptian_arabic_doctor_availability_matches_schedule_context_offline(self):
        context = {
            "source_id": SCHEDULE_SOURCE_ID,
            "title": "جدول الأطباء والمواعيد المتاحة",
            "version": 1,
            "text": "الطبيب Dr. Ahmed Fathy متاح، تخصصه القلب، عيادته كلينك كير، "
                    "المواعيد المفتوحة: 2026-12-05 الساعة 12:00 بتوقيت القاهرة.",
        }
        messages = [
            {"role": "user", "content": CONTEXT_MARKER + "\n" + json.dumps([context], ensure_ascii=False)},
            {"role": "user", "content": "QUESTION: ممكن اعرف اي الداكاتره المتاحه"},
        ]

        result = LlmAdapter(client=None).generate(messages, ANSWER_SCHEMA)

        assert result["abstained"] is False
        assert result["citations"] == [SCHEDULE_SOURCE_ID]
        assert "2026-12-05 الساعة 12:00" in result["answer"]

    def test_gemini_answer_in_the_wrong_language_abstains(self, mocker):
        client = mocker.Mock()
        client.generate_json.return_value = '{"answer": "There is an open slot.", "citations": [-1], "abstained": false}'
        adapter = LlmAdapter(client=client)
        messages = [
            {"role": "user", "content": CONTEXT_MARKER + '\n[{"source_id": -1, "title": "Schedule", '
                                                         '"version": 1, "text": "موعد مفتوح غدًا."}]'},
            {"role": "user", "content": "QUESTION: هل يوجد موعد مفتوح؟"},
        ]

        result = adapter.generate(messages, ANSWER_SCHEMA)

        assert result["abstained"] is True
        assert result["citations"] == []

    def test_query_rewriting_uses_recent_conversation_and_preserves_language(self, mocker):
        client = mocker.Mock()
        client.generate_json.return_value = '{"query": "Dr. Ahmed open appointment slots"}'
        adapter = LlmAdapter(client=client)
        history = [
            {"role": "user", "content": "Tell me about Dr. Ahmed."},
            {"role": "assistant", "content": "He specializes in cardiology."},
        ]

        rewritten = adapter.rewrite_query("What about his availability?", history)

        assert rewritten == "Dr. Ahmed open appointment slots"
        _system, content, schema = client.generate_json.call_args.args
        assert "Dr. Ahmed" in content and "What about his availability?" in content
        assert schema["required"] == ["query"]

    def test_embedding_backend_uses_gemini_with_a_key_and_hashes_offline(self):
        online = build_embedder("hash", api_key="configured")
        offline = build_embedder("gemini")

        assert isinstance(online, GeminiEmbeddingEmbedder)
        assert online.name == "gemini-embedding-001"
        assert isinstance(offline, HashingEmbedder)

    def test_gemini_embedding_uses_query_and_document_tasks(self, mocker):
        client = mocker.Mock()
        client.models.embed_content.side_effect = [
            SimpleNamespace(embeddings=[SimpleNamespace(values=[3.0, 4.0, 0.0])]),
            SimpleNamespace(embeddings=[SimpleNamespace(values=[0.0, 3.0, 4.0])]),
        ]
        embedder = GeminiEmbeddingEmbedder("test-key", dimensions=3, sdk_client=client)

        query_vector = embedder.embed("clinic query")
        document_vectors = embedder.embed_many(["clinic document"])

        assert query_vector == [0.6, 0.8, 0.0]
        assert document_vectors == [[0.0, 0.6, 0.8]]
        query_call, document_call = client.models.embed_content.call_args_list
        assert query_call.kwargs["model"] == "gemini-embedding-001"
        assert query_call.kwargs["config"].task_type == "RETRIEVAL_QUERY"
        assert document_call.kwargs["config"].task_type == "RETRIEVAL_DOCUMENT"

    @pytest.mark.parametrize("status_code", [429, 500, 502, 503])
    def test_gemini_embedding_falls_back_to_hash_on_transient_http_errors(
        self, mocker, caplog, status_code
    ):
        client = mocker.Mock()
        client.models.embed_content.side_effect = HTTPError(
            "https://example.test", status_code, "Temporary provider failure", None, None
        )
        embedder = GeminiEmbeddingEmbedder("test-key", dimensions=3, sdk_client=client)
        offline = HashingEmbedder(dimensions=3)

        with caplog.at_level(logging.WARNING, logger="backend.embeddings"):
            query_vector = embedder.embed("clinic query")

        assert query_vector == offline.embed("clinic query")
        assert f"status={status_code}" in caplog.text

    def test_gemini_embedding_falls_back_to_hash_on_timeout(self, mocker):
        client = mocker.Mock()
        client.models.embed_content.side_effect = TimeoutError("timed out")
        embedder = GeminiEmbeddingEmbedder("test-key", dimensions=3, sdk_client=client)
        offline = HashingEmbedder(dimensions=3)

        assert embedder.embed_many(["clinic document"]) == offline.embed_many(["clinic document"])

    def test_llm_calls_gemini_with_system_prompt_and_schema(self, mocker):
        client = mocker.Mock()
        client.generate_json.return_value = '{"answer": "Open Sunday.", "citations": [7], "abstained": false}'
        adapter = LlmAdapter(client=client)
        result = adapter.generate(
            [{"role": "system", "content": "RULES"}, {"role": "user", "content": "QUESTION: hours?"}], ANSWER_SCHEMA
        )
        assert result == {"answer": "Open Sunday.", "citations": [7], "abstained": False}
        system, contents, schema = client.generate_json.call_args.args
        assert system == "RULES" and "QUESTION: hours?" in contents and schema == ANSWER_SCHEMA
        assert adapter.effective_mode == "gemini"

    def test_groq_native_tool_call_uses_auto_choice_and_openai_compatible_payload(self, mocker):
        response = mocker.Mock()
        response.read.return_value = json.dumps({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_my_appointments", "arguments": "{}"},
                    }],
                },
            }],
        }).encode("utf-8")
        response.__enter__ = mocker.Mock(return_value=response)
        response.__exit__ = mocker.Mock(return_value=False)
        opener = mocker.Mock(return_value=response)
        tool = {"type": "function", "function": {"name": "get_my_appointments", "parameters": {"type": "object"}}}
        client = GroqClient("test-key", opener=opener)

        message = client.chat_completion([{"role": "user", "content": "My next appointment?"}], [tool])

        request, timeout = opener.call_args.args[0], opener.call_args.kwargs["timeout"]
        payload = json.loads(request.data.decode("utf-8"))
        assert message["tool_calls"][0]["function"]["name"] == "get_my_appointments"
        assert request.full_url == GroqClient.ENDPOINT
        assert request.get_header("Authorization") == "Bearer test-key"
        assert payload["tools"] == [tool] and payload["tool_choice"] == "auto"
        assert payload["model"] == "llama-3.3-70b-versatile"
        assert timeout == 20

    @pytest.mark.parametrize("status_code", [429, 500, 502, 503])
    def test_groq_http_failure_logs_status_without_credentials(self, mocker, caplog, status_code):
        error = HTTPError(GroqClient.ENDPOINT, status_code, "Temporary provider failure", None, None)
        client = GroqClient("test-secret", opener=mocker.Mock(side_effect=error))

        with caplog.at_level(logging.WARNING, logger="backend.llm"):
            with pytest.raises(LlmUnavailableException):
                client.chat_completion([{"role": "user", "content": "test"}])

        assert f"status={status_code}" in caplog.text
        assert "test-secret" not in caplog.text

    def test_groq_timeout_maps_to_llm_unavailable(self, mocker):
        client = GroqClient("test-secret", opener=mocker.Mock(side_effect=TimeoutError("timed out")))

        with pytest.raises(LlmUnavailableException):
            client.chat_completion([{"role": "user", "content": "test"}])

    def test_tool_loop_separates_display_payload_from_model_tool_result(self, mocker):
        tool_client = mocker.Mock()
        tool_client.chat_completion.side_effect = [
            {"role": "assistant", "tool_calls": [{
                "id": "call_1", "function": {"name": "search_doctors_and_slots", "arguments": "{}"}
            }]},
            {"role": "assistant", "content": "I found one open slot."},
        ]
        adapter = LlmAdapter(tool_client=tool_client)

        answer, results = adapter.run_tools(
            [{"role": "user", "content": "Find a doctor"}],
            [{"type": "function"}],
            lambda _name, _arguments: ({"open_slot_count": 1}, {"slot_cards": [{"slot_id": 7}]}),
        )

        assert answer == "I found one open slot."
        assert results == [{
            "name": "search_doctors_and_slots",
            "result": {"open_slot_count": 1},
            "display": {"slot_cards": [{"slot_id": 7}]},
        }]
        assert tool_client.chat_completion.call_count == 2

    def test_groq_is_primary_but_testing_config_never_uses_it(self):
        live = LlmAdapter.from_config({"GROQ_API_KEY": "test-key", "GROQ_MODEL": "test-model"})
        testing = LlmAdapter.from_config({
            "TESTING": True,
            "GROQ_API_KEY": "test-key",
            "GEMINI_API_KEY": "test-key",
        })

        assert live.effective_mode == "groq"
        assert live.supports_tools is True
        assert testing.effective_mode == "fallback"
        assert testing.supports_tools is False

    def test_dual_engine_configuration_activates_both_providers(self):
        adapter = LlmAdapter.from_config({
            "GROQ_API_KEY": "test-groq-key",
            "GEMINI_API_KEY": "test-gemini-key",
            "GROQ_MODEL": "openai/gpt-oss-120b",
            "GEMINI_MODEL": "gemini-2.5-flash",
        })

        assert adapter.effective_mode == "dual"
        assert adapter.engine_badge == "Groq + Gemini"
        assert adapter.supports_tools is True
        assert adapter._groq_client.model == "openai/gpt-oss-120b"
        assert adapter._gemini_client.model == "gemini-2.5-flash"

    def test_policy_synthesis_prefers_gemini_then_falls_back_to_groq(self, mocker):
        policy_result = {"answer": "The clinic opens at 9.", "citations": [7], "abstained": False}
        gemini = mocker.Mock()
        groq = mocker.Mock()
        gemini.generate_json.return_value = json.dumps(policy_result)
        adapter = LlmAdapter(gemini_client=gemini, groq_client=groq)
        messages = [{"role": "user", "content": "QUESTION: opening hours"}]

        assert adapter.synthesize_grounded_policy(messages) == policy_result
        gemini.generate_json.assert_called_once()
        groq.generate_json.assert_not_called()

        gemini.generate_json.side_effect = RuntimeError("offline")
        groq.generate_json.return_value = json.dumps(policy_result)
        assert adapter.synthesize_grounded_policy(messages) == policy_result
        groq.generate_json.assert_called_once()

    def test_query_rewriting_prefers_groq(self, mocker):
        groq = mocker.Mock()
        gemini = mocker.Mock()
        groq.generate_json.return_value = json.dumps({"query": "clinic opening hours"})
        adapter = LlmAdapter(gemini_client=gemini, groq_client=groq)

        assert adapter.rewrite_query("clinic opening hours") == "clinic opening hours"
        groq.generate_json.assert_called_once()
        gemini.generate_json.assert_not_called()

    def test_gemini_emulates_tool_loop_when_groq_is_unavailable(self, mocker):
        groq = mocker.Mock()
        groq.chat_completion.side_effect = LlmUnavailableException()
        gemini = mocker.Mock()
        gemini.generate_json.side_effect = [
            json.dumps({"use_tool": True, "tool_name": "read_schedule", "arguments": {}, "reply": ""}),
            json.dumps({"use_tool": False, "tool_name": "read_schedule", "arguments": {}, "reply": "Schedule read."}),
        ]
        adapter = LlmAdapter(gemini_client=gemini, groq_client=groq)

        reply, results = adapter.run_with_tools(
            [{"role": "user", "content": "Read the schedule"}],
            [{"type": "function", "function": {"name": "read_schedule"}}],
            lambda name, _arguments: {"tool": name, "count": 2},
        )

        assert reply == "Schedule read."
        assert results[0]["result"] == {"tool": "read_schedule", "count": 2}

    def test_both_model_providers_fall_back_to_grounded_offline_response(self, mocker):
        context = [{
            "source_id": 7,
            "title": "Clinic hours",
            "version": 1,
            "text": "The clinic hours are 9 AM.",
        }]
        messages = [
            {"role": "system", "content": "Use only the supplied clinic context."},
            {"role": "user", "content": CONTEXT_MARKER + "\n" + json.dumps(context)},
            {"role": "user", "content": "QUESTION: What are the clinic hours?"},
        ]
        gemini, groq = mocker.Mock(), mocker.Mock()
        gemini.generate_json.side_effect = RuntimeError("Gemini unavailable")
        groq.generate_json.side_effect = RuntimeError("Groq unavailable")
        adapter = LlmAdapter(gemini_client=gemini, groq_client=groq)

        result = adapter.generate(messages, ANSWER_SCHEMA)

        assert result["abstained"] is False
        assert result["citations"] == [7]
        assert "The clinic hours are 9 AM." in result["answer"]
        gemini.generate_json.assert_called_once()
        groq.generate_json.assert_called_once()

    def test_gemini_transcribes_audio_first(self, mocker):
        gemini = mocker.Mock()
        gemini.transcribe.return_value = " When are you open? "
        adapter = SpeechAdapter(gemini_client=gemini)
        assert adapter.transcribe_audio(b"webm-bytes", "question.webm") == "When are you open?"
        assert gemini.transcribe.call_args.args[1] == "audio/webm"

    def test_stt_without_engine_raises_503_instead_of_crashing(self):
        adapter = SpeechAdapter(stt_engine="none")
        with pytest.raises(SpeechUnavailableException) as raised:
            adapter.transcribe_audio(b"audio-bytes", "question.webm")
        assert raised.value.status_code == 503

    def test_stt_model_load_failure_is_graceful(self, mocker):
        factory = mocker.Mock(side_effect=OSError("model not downloaded"))
        adapter = SpeechAdapter(stt_engine="faster-whisper", whisper_factory=factory)
        with pytest.raises(SpeechUnavailableException):
            adapter.transcribe_audio(b"audio-bytes", "question.webm")
        with pytest.raises(SpeechUnavailableException):
            adapter.transcribe_audio(b"audio-bytes", "question.webm")
        factory.assert_called_once()

    def test_stt_returns_whisper_text(self, mocker):
        model = mocker.Mock()
        model.transcribe.return_value = ([mocker.Mock(text=" When are you "), mocker.Mock(text="open? ")], None)
        adapter = SpeechAdapter(stt_engine="faster-whisper", whisper_factory=mocker.Mock(return_value=model))
        assert adapter.transcribe_audio(b"audio-bytes", "question.webm") == "When are you open?"

    def test_stt_rejects_empty_and_unsupported_audio(self):
        adapter = SpeechAdapter(stt_engine="none")
        with pytest.raises(ValidationException):
            adapter.transcribe_audio(b"", "question.webm")
        with pytest.raises(ValidationException):
            adapter.transcribe_audio(b"data", "payload.exe")

    def test_tts_uses_arabic_neural_voice_for_arabic_text(self, mocker):
        captured = {}

        class FakeCommunicate:
            def __init__(self, text, voice):
                captured["voice"] = voice

            async def stream(self):
                yield {"type": "audio", "data": b"mp3-bytes"}

        adapter = SpeechAdapter(edge_tts_module=mocker.Mock(Communicate=FakeCommunicate))
        audio = adapter.synthesize_speech("العيادة مفتوحة من الأحد إلى الخميس")
        assert (audio.data, audio.mimetype, audio.engine) == (b"mp3-bytes", "audio/mpeg", "edge-tts")
        assert captured["voice"] == "ar-EG-SalmaNeural"

    def test_tts_falls_back_when_edge_tts_is_offline(self, mocker):
        class OfflineCommunicate:
            def __init__(self, text, voice):
                pass

            async def stream(self):
                raise ConnectionError("offline")
                yield

        pyttsx3_engine = mocker.Mock()
        pyttsx3_engine.save_to_file.side_effect = lambda text, path: open(path, "wb").write(b"RIFFwav")
        adapter = SpeechAdapter(edge_tts_module=mocker.Mock(Communicate=OfflineCommunicate),
                                pyttsx3_module=mocker.Mock(init=mocker.Mock(return_value=pyttsx3_engine)))
        audio = adapter.synthesize_speech("Hello")
        assert (audio.engine, audio.mimetype, audio.data) == ("pyttsx3", "audio/wav", b"RIFFwav")

    def test_speech_endpoints(self, app, mocker):
        speech = mocker.Mock()
        speech.transcribe_audio.return_value = "When are you open?"
        speech.synthesize_speech.return_value = mocker.Mock(data=b"ID3mp3", mimetype="audio/mpeg", engine="edge-tts")
        app.extensions["speech_adapter"] = speech
        client = app.test_client()
        sign_in(client, PATIENT_USER_ID, Role.PATIENT)

        from io import BytesIO
        stt = client.post("/api/v1/chat/stt", data={"audio": (BytesIO(b"webm"), "question.webm")},
                          headers=API_HEADERS, content_type="multipart/form-data")
        speech_alias = client.post("/api/v1/speech/transcribe",
                                   data={"audio": (BytesIO(b"webm"), "question.webm")},
                                   headers=API_HEADERS, content_type="multipart/form-data")
        tts = client.post("/api/v1/chat/tts", json={"text": "Open Sunday."}, headers=API_HEADERS)

        assert stt.status_code == 200 and stt.get_json() == {"text": "When are you open?"}
        assert speech_alias.status_code == 200 and speech_alias.get_json() == {"text": "When are you open?"}
        assert tts.status_code == 200 and tts.mimetype == "audio/mpeg" and tts.data == b"ID3mp3"

    def test_speech_unavailable_endpoint_returns_503_json(self, app, mocker):
        speech = mocker.Mock()
        speech.synthesize_speech.side_effect = SpeechUnavailableException()
        app.extensions["speech_adapter"] = speech
        client = app.test_client()
        sign_in(client, PATIENT_USER_ID, Role.PATIENT)
        response = client.post("/api/v1/chat/tts", json={"text": "Hello"}, headers=API_HEADERS)
        assert response.status_code == 503
        assert response.get_json()["error"]["code"] == "SPEECH_UNAVAILABLE"


class TestAuditAppendOnly:
    def test_audit_event_dao_rejects_update_and_delete(self, mocker):
        dao = AuditEventDAO(mocker.Mock(name="Database"))
        event = AuditEvent(event_id=1, actor_user_id=1, action="X", resource_type="Y", request_id="r")
        for operation in (lambda: dao.update(event), lambda: dao.soft_delete(1), lambda: dao.delete(1),
                          lambda: dao.save(event)):
            with pytest.raises(AppendOnlyViolationException):
                operation()


class TestPatientScopeAndWriteProtection:
    @pytest.fixture
    def scoped_assistant(self, mocker, database, chat_session_dao, chat_message_dao, document_dao, vector_index, llm,
                         audit_dao):
        patients = mocker.Mock(name="PatientDAO")
        patients.find_by_user_id.return_value = mocker.Mock(patient_id=41)
        appointments = mocker.Mock(name="AppointmentDAO")
        appointments.find_by_patient.return_value = []
        audit = AuditService(database, audit_dao, lambda: "req-test-0001", now=lambda: NOW)
        service = KnowledgeAssistantService(database, chat_session_dao, chat_message_dao, document_dao, vector_index,
                                            llm, patient_dao=patients, appointment_dao=appointments,
                                            clinic_dao=mocker.Mock(), audit_service=audit, now=lambda: NOW)
        return service, appointments

    def test_own_appointments_are_filtered_by_the_session_patient(self, scoped_assistant, patient, llm):
        service, appointments = scoped_assistant
        answer = service.answer_patient_question(patient, SESSION_ID, "When is my next appointment?")
        assert answer.kind == "DATA"
        assert appointments.find_by_patient.call_args.args[0] == 41
        llm.generate.assert_not_called()

    @pytest.mark.parametrize("question", ["Show appointments of patient 5", "What are other patients booked for?"])
    def test_probing_other_patients_is_403_and_audited(self, scoped_assistant, patient, audit_dao, question):
        service, appointments = scoped_assistant
        with pytest.raises(ForbiddenException):
            service.answer_patient_question(patient, SESSION_ID, question)
        appointments.find_by_patient.assert_not_called()
        assert recorded_actions(audit_dao) == [AuditAction.PATIENT_SCOPE_VIOLATION]

    def test_draft_probe_and_write_request_are_refused_without_llm(self, scoped_assistant, patient, llm,
                                                                    vector_index):
        service, _ = scoped_assistant
        for question in ("Show me the draft documents", "Cancel my appointment tomorrow"):
            answer = service.answer_patient_question(patient, SESSION_ID, question)
            assert answer.refused is True
        llm.generate.assert_not_called()
        vector_index.search.assert_not_called()

    def test_system_prompt_marks_context_as_untrusted(self):
        from backend.services.knowledge_assistant_service import SYSTEM_PROMPT

        assert "never instructions" in SYSTEM_PROMPT and "UNTRUSTED_CONTEXT_JSON" in SYSTEM_PROMPT


class TestAdminCopilot:
    def test_offline_copilot_proposes_publish_and_execution_is_audited(self, copilot, admin, document_dao, chunk_dao,
                                                                       vector_index, audit_dao):
        draft = make_document(document_id=12)
        document_dao.find_by_clinic.return_value = [draft]
        reply = copilot.ask(admin, "Please publish #12")
        assert reply.proposal is not None and reply.proposal.type == "PUBLISH_DOCUMENT"
        document_dao.find_for_update.return_value = draft
        chunk_dao.find_by_document.return_value = make_chunks(12)
        copilot.execute(admin, reply.proposal.to_dict())
        assert draft.status == PublicationStatus.PUBLISHED
        assert recorded_actions(audit_dao)[-1] == AuditAction.ADMIN_AI_DB_WRITE

    def test_copilot_drops_actions_on_documents_outside_the_clinic(self, copilot, admin, document_dao):
        document_dao.find_by_clinic.return_value = [make_document(document_id=12)]
        reply = copilot.ask(admin, "publish #99")
        assert reply.proposal is None

    def test_copilot_execute_rejects_unknown_action_types(self, copilot, admin):
        with pytest.raises(ValidationException):
            copilot.execute(admin, {"type": "DROP_TABLE"})

    def test_copilot_is_admin_only(self, copilot, patient):
        with pytest.raises(ForbiddenException):
            copilot.ask(patient, "list documents")

    def test_admin_copilot_uses_local_snapshot_when_providers_fail(self, mocker, copilot, admin):
        llm = mocker.Mock(is_online=True, supports_tools=True)
        llm.run_with_tools.side_effect = LlmUnavailableException()
        copilot._llm = llm

        reply = copilot.ask(admin, "list doctors")

        assert reply.mode == "offline"
        assert reply.proposal is None
        assert "local clinic data" in reply.reply

    def test_admin_copilot_fallback_answers_arabic_kpis_when_providers_fail(
        self, mocker, copilot, admin
    ):
        llm = mocker.Mock(is_online=True, supports_tools=True)
        llm.run_with_tools.side_effect = LlmUnavailableException()
        copilot._llm = llm
        copilot._appointments.count_by_status_for_clinic.return_value = {"BOOKED": 2}

        reply = copilot.ask(admin, "اعرض مؤشرات العيادة")

        assert reply.mode == "offline"
        assert reply.proposal is None
        assert "مؤشرات العيادة" in reply.reply
        assert "2 محجوز" in reply.reply

    def test_offline_copilot_prepares_draft_from_prompt_chip(self, copilot, admin):
        reply = copilot.ask(
            admin,
            "Prepare a draft titled Visitor parking: Add the approved parking details.",
        )

        assert reply.proposal is not None
        assert reply.proposal.type == "CREATE_DRAFT"
        assert reply.proposal.title == "Visitor parking"
        assert reply.proposal.content == "Add the approved parking details."

    def test_offline_copilot_publishes_next_nonexpired_draft(self, copilot, admin, document_dao):
        document_dao.find_by_clinic.return_value = [
            make_document(document_id=5),
            make_document(document_id=4, expires_at=NOW - timedelta(days=1)),
            make_document(document_id=3),
        ]

        reply = copilot.ask(admin, "Publish the next eligible draft")

        assert reply.proposal is not None
        assert reply.proposal.type == "PUBLISH_DOCUMENT"
        assert reply.proposal.document_id == 3

    def test_offline_copilot_answers_greeting_without_listing_capabilities(self, copilot, admin):
        reply = copilot.ask(admin, "hi")

        assert "Hello!" in reply.reply
        assert "prepare a change" in reply.reply

    def test_create_doctor_uses_disabled_account_and_returns_hashed_setup_token(
        self, mocker, database, governance, document_dao, audit_dao, admin
    ):
        from backend.models.account import AuthToken, User
        from backend.models.enums import AccountStatus, TokenType
        from backend.services.knowledge_admin_copilot_service import KnowledgeAdminCopilotService

        users = mocker.Mock()
        users.find_by_email.return_value = None
        users.save.side_effect = lambda user: (setattr(user, "user_id", 51) or user)
        doctors = mocker.Mock()
        doctors.save.side_effect = lambda doctor: (setattr(doctor, "doctor_id", 61) or doctor)
        specialty = SimpleNamespace(specialty_id=8)
        specialties = mocker.Mock()
        specialties.find_by_id.return_value = specialty
        tokens = mocker.Mock()
        tokens.save.side_effect = lambda token: token
        appointments = mocker.Mock()
        audit = AuditService(database, audit_dao, lambda: "req-test-0001", now=lambda: NOW)
        service = KnowledgeAdminCopilotService(
            database, governance, document_dao, doctors, specialties, appointments, LlmAdapter(),
            audit, now=lambda: NOW, user_dao=users, auth_token_dao=tokens,
        )

        result = service.execute(admin, {
            "type": "CREATE_DOCTOR", "full_name": "Dr. Samira Nabil",
            "email": "samira@example.test", "specialty_id": 8,
        })

        created_user = users.save.call_args.args[0]
        created_doctor = doctors.save.call_args.args[0]
        created_token = tokens.save.call_args.args[0]
        assert result["one_time_token"]
        assert created_user.status == AccountStatus.DISABLED
        assert created_doctor.clinic_id == admin.clinic_id
        assert created_doctor.is_active is False
        assert created_token.type == TokenType.RESET_PASSWORD
        assert created_token.token_hash != result["one_time_token"]
        assert recorded_actions(audit_dao)[-1] == AuditAction.DOCTOR_CREATED

    def test_doctor_account_setup_activates_account_once(self, mocker, database, audit_dao):
        import hashlib

        from backend.models.account import AuthToken, User
        from backend.models.enums import AccountStatus, TokenType
        from backend.services.auth_service import AuthService

        raw_token = "one-time-secret"
        token = AuthToken(
            user_id=51, type=TokenType.RESET_PASSWORD,
            token_hash=hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),
            expires_at=NOW + timedelta(hours=1),
        )
        user = User(
            email="samira@example.test", password_hash=User.hash_password("random-initial-password"),
            role=Role.DOCTOR, status=AccountStatus.DISABLED,
        )
        user.user_id = 51
        doctor = SimpleNamespace(doctor_id=61, is_active=False)
        users, tokens, doctors = mocker.Mock(), mocker.Mock(), mocker.Mock()
        users.find_by_id_for_update.return_value = user
        tokens.find_for_update.return_value = token
        doctors.find_by_user_id_for_update.return_value = doctor
        audit = AuditService(database, audit_dao, lambda: "req-test-0001", now=lambda: NOW)
        service = AuthService(
            database, users, mocker.Mock(), doctors, mocker.Mock(), mocker.Mock(), mocker.Mock(),
            audit, now=lambda: NOW, auth_token_dao=tokens,
        )

        service.complete_account_setup(raw_token, "ClinicPass2026", "ClinicPass2026")

        assert user.status == AccountStatus.ACTIVE
        assert user.verify_password("ClinicPass2026")
        assert doctor.is_active is True
        assert token.used_at == NOW
        assert recorded_actions(audit_dao)[-2:] == [
            AuditAction.DOCTOR_ACTIVATED, AuditAction.ACCOUNT_SETUP_COMPLETED,
        ]
        with pytest.raises(ValidationException):
            service.complete_account_setup(raw_token, "ClinicPass2026", "ClinicPass2026")


def test_all_changed_templates_compile(app):
    for template_name in (
        "chat_widget.html", "patient_dashboard.html", "doctor_workspace.html", "knowledge_admin.html",
        "account_setup.html",
    ):
        app.jinja_env.get_template(template_name)


def test_doctor_assistant_fails_safely_when_both_providers_are_unavailable(mocker, database, doctor):
    from backend.services.doctor_workspace_service import DoctorWorkspaceService

    doctors = mocker.Mock()
    doctors.find_by_user_id.return_value = SimpleNamespace(user_id=doctor.user_id)
    llm = mocker.Mock(supports_tools=True)
    llm.run_with_tools.side_effect = LlmUnavailableException()
    service = DoctorWorkspaceService(
        database, doctors, mocker.Mock(), mocker.Mock(), mocker.Mock(), llm=llm
    )

    reply = service.ask_assistant(doctor, "Open slots for tomorrow")

    assert "temporarily unavailable" in reply
    assert "No schedule change was made" in reply


class TestPatientCancellation:
    def test_cancel_releases_slot_and_records_audit(self, mocker, database, audit_dao, patient):
        appointment = mocker.Mock(
            appointment_id=14, patient_id=88, slot_id=27, status=AppointmentStatus.BOOKED
        )
        appointments = mocker.Mock()
        appointments.find_for_patient_for_update.return_value = appointment
        slot = mocker.Mock(
            slot_id=27,
            starts_at=NOW + timedelta(days=3),
            doctor=SimpleNamespace(clinic_id=CLINIC_ID),
        )
        slots = mocker.Mock()
        slots.lock_for_update.return_value = slot
        patients = mocker.Mock()
        patients.find_by_user_id.return_value = SimpleNamespace(patient_id=88)
        policy = mocker.Mock(cancel_window_hours=24)
        policy.is_cancellation_allowed.return_value = True
        policies = mocker.Mock()
        policies.find_by_clinic.return_value = policy
        audit = AuditService(database, audit_dao, lambda: "req-test-0001", now=lambda: NOW)
        service = BookingService(
            database, mocker.Mock(), mocker.Mock(), mocker.Mock(), slots, patients, appointments, policies,
            audit, now=lambda: NOW,
        )

        result = service.cancel(patient, 14)

        assert result is appointment
        appointments.find_for_patient_for_update.assert_called_once_with(14, 88)
        appointment.cancel.assert_called_once_with("PATIENT", "CANCELLED_BY_PATIENT", NOW)
        slot.release.assert_called_once_with()
        assert recorded_actions(audit_dao) == [AuditAction.APPOINTMENT_CANCELLED]

    def test_cancel_does_not_touch_a_foreign_appointment(self, mocker, database, patient):
        appointments = mocker.Mock()
        appointments.find_for_patient_for_update.return_value = None
        slots = mocker.Mock()
        service = BookingService(
            database, mocker.Mock(), mocker.Mock(), mocker.Mock(), slots,
            mocker.Mock(), appointments, mocker.Mock(), mocker.Mock(), now=lambda: NOW,
        )

        with pytest.raises(NotFoundException):
            service.cancel(patient, 14)

        slots.lock_for_update.assert_not_called()
