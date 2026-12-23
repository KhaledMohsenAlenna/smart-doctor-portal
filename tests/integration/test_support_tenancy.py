"""Support queue tenancy: each chat or ticket records its clinic, and staff see and answer only their own."""
import pytest

from backend.models import Actor, ChatSession, ClinicAdmin, Doctor, Role
from backend.models.exceptions import NotFoundException
from backend.services.admin_copilot_service import AdminCopilotService
from backend.services.support_ticket_service import SupportTicketService
from conftest import _save, _user


@pytest.fixture
def clinic_b_staff(app, database, data):
    with app.app_context(), database.transaction():
        admin = _user(database, "admin-b@test.local", Role.CLINIC_ADMIN)
        _save(database, ClinicAdmin(user_id=admin.user_id, clinic_id=data["clinic_b"]))
        doc_user = _user(database, "doc-b@test.local", Role.DOCTOR)
        _save(database, Doctor(user_id=doc_user.user_id, clinic_id=data["clinic_b"], specialty_id=data["specialty"],
                               full_name="Doctor Bee", is_active=True))
        return (Actor.of(admin.user_id, Role.CLINIC_ADMIN, data["clinic_b"]),
                Actor.of(doc_user.user_id, Role.DOCTOR, data["clinic_b"]))


def test_each_clinic_sees_and_answers_only_its_own_tickets(app, database, data, clinic_b_staff):
    admin_b, doctor_b = clinic_b_staff
    admin_a = Actor.of(*data["admin"])
    with app.app_context():
        tickets = SupportTicketService(database, app.config)
        from_b = tickets.create_ticket(doctor_b, "technical", "Printer", "The label printer is offline.")["ticket_id"]
        from_a = tickets.create_ticket(Actor.of(*data["patient_user"]), "appointment", "Moving",
                                       "Can I change my visit?")["ticket_id"]
        copilot = AdminCopilotService(database, app.config)
        assert [row["handoff_id"] for row in copilot.queue_summary(admin_a)] == [from_a]
        assert [row["handoff_id"] for row in copilot.queue_summary(admin_b)] == [from_b]
        with pytest.raises(NotFoundException):
            copilot.send_reply(admin_a, from_b, "Not yours")
        with pytest.raises(NotFoundException):
            copilot.preview_reply(admin_b, from_a)
        copilot.send_reply(admin_b, from_b, "A technician is on the way.")
        assert copilot.queue_summary(admin_b) == []


def test_chats_written_before_the_clinic_column_belong_to_the_default_clinic(app, database, data, clinic_b_staff):
    admin_b, _ = clinic_b_staff
    with app.app_context():
        ticket = SupportTicketService(database, app.config).create_ticket(
            Actor.of(*data["patient_user"]), "other", "Old", "An old request.")["ticket_id"]
        with database.transaction():
            from backend.models import HandoffRequest

            handoff = database.session.get(HandoffRequest, ticket)
            database.session.get(ChatSession, handoff.session_id).clinic_id = None
        copilot = AdminCopilotService(database, app.config)
        assert [row["handoff_id"] for row in copilot.queue_summary(Actor.of(*data["admin"]))] == [ticket]
        assert copilot.queue_summary(admin_b) == []
