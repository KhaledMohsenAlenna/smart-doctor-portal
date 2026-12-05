from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql

from backend.models import Actor, ChatMessage, Role, Sender, SupportSenderRole, SupportThreadStatus
from backend.models.exceptions import ForbiddenException, NotFoundException
from backend.services.knowledge_assistant_service import ABSTAIN_MESSAGE
from backend.services.support_service import SupportService


class FakeDatabase:
    @contextmanager
    def transaction(self):
        yield


@pytest.fixture
def support_service(mocker):
    patients = mocker.Mock(name="PatientDAO")
    patients.find_by_user_id.return_value = SimpleNamespace(patient_id=88)
    clinics = mocker.Mock(name="ClinicDAO")
    clinics.find_by_id.return_value = SimpleNamespace(clinic_id=1, is_active=True)
    threads = mocker.Mock(name="SupportThreadDAO")
    messages = mocker.Mock(name="SupportMessageDAO")
    chat_messages = mocker.Mock(name="ChatMessageDAO")
    return (
        SupportService(FakeDatabase(), patients, clinics, threads, messages, chat_messages),
        threads,
        messages,
        chat_messages,
    )


def test_patient_handoff_records_only_owned_ai_context(support_service):
    service, threads, messages, chat_messages = support_service
    chat_messages.find_by_session.return_value = [
        ChatMessage(session_id=500, sender=Sender.PATIENT, content="Which doctors are available?"),
        ChatMessage(session_id=500, sender=Sender.ASSISTANT, content=ABSTAIN_MESSAGE),
    ]
    threads.find_open_for_patient.return_value = None
    threads.save.side_effect = lambda thread: setattr(thread, "thread_id", 71) or thread
    actor = Actor.of(20, Role.PATIENT, 1)

    thread = service.send_patient_message(actor, "Please contact me about openings.", chat_session_id=500)

    assert thread.status == SupportThreadStatus.OPEN
    assert thread.question_context == "Which doctors are available?"
    threads.find_open_for_patient.assert_called_once_with(88, 1)
    message = messages.save.call_args.args[0]
    assert message.thread_id == 71
    assert message.sender_role == SupportSenderRole.PATIENT
    assert message.body == "Please contact me about openings."


def test_patient_handoff_requires_patient_role(support_service):
    service, threads, _messages, _chat_messages = support_service

    with pytest.raises(ForbiddenException):
        service.send_patient_message(Actor.of(10, Role.CLINIC_ADMIN, 1), "Hello")

    threads.find_open_for_patient.assert_not_called()


def test_admin_reply_is_scoped_to_its_clinic(support_service):
    service, threads, messages, _chat_messages = support_service
    from backend.models import SupportThread

    thread = SupportThread(thread_id=9, patient_id=88, clinic_id=1, status=SupportThreadStatus.OPEN)
    threads.find_in_clinic_for_update.return_value = thread

    service.reply_as_admin(Actor.of(10, Role.CLINIC_ADMIN, 1), 9, "We can help you.")

    threads.find_in_clinic_for_update.assert_called_once_with(9, 1)
    assert messages.save.call_args.args[0].sender_role == SupportSenderRole.CLINIC_ADMIN


def test_admin_cannot_reply_to_a_thread_outside_its_clinic(support_service):
    service, threads, messages, _chat_messages = support_service
    threads.find_in_clinic_for_update.return_value = None

    with pytest.raises(NotFoundException):
        service.reply_as_admin(Actor.of(10, Role.CLINIC_ADMIN, 1), 9, "Not for this clinic.")

    messages.save.assert_not_called()


def test_locked_support_queries_only_lock_the_thread_table():
    from backend.daos.support_dao import SupportThreadDAO

    class CapturingSession:
        statement = ""

        def execute(self, statement):
            self.statement = str(statement.compile(dialect=postgresql.dialect()))
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    database = SimpleNamespace(session=CapturingSession())
    dao = SupportThreadDAO(database)

    dao.find_in_clinic_for_update(1, 1)
    assert "FOR UPDATE OF support_threads" in database.session.statement
    dao.find_for_patient_for_update(1, 2, 1)
    assert "FOR UPDATE OF support_threads" in database.session.statement


def test_support_tables_and_contact_columns_are_created_for_existing_schema():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE clinics (clinic_id INTEGER PRIMARY KEY, name TEXT, timezone TEXT, is_active BOOLEAN)"
        ))

    SupportService.ensure_schema(SimpleNamespace(engine=engine))

    inspector = inspect(engine)
    assert {"support_threads", "support_messages"}.issubset(set(inspector.get_table_names()))
    assert {"phone", "hotline", "email"}.issubset(
        {column["name"] for column in inspector.get_columns("clinics")}
    )
    engine.dispose()


def test_build_does_not_run_schema_ddl_per_request(mocker):
    ensure_schema = mocker.patch.object(SupportService, "ensure_schema")

    service = SupportService.build(FakeDatabase())

    assert isinstance(service, SupportService)
    ensure_schema.assert_not_called()
