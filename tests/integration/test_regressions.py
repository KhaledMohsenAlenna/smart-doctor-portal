"""One test per corrected defect (#2, #3, #4, #6) and the LLM transaction rule."""
from datetime import date, datetime, time, timedelta

import pytest

from backend.adapters.embedding import cosine, from_storage
from backend.daos.appointment_dao import AppointmentDAO
from backend.daos.knowledge_dao import KnowledgeChunkDAO
from backend.daos.slot_dao import SlotDAO
from backend.daos.user_dao import UserDAO
from backend.models import EMBEDDING_DIMENSIONS, AccountStatus, AvailabilitySlot, Role, SlotStatus, WorkingHours, utcnow
from backend.models.actor import Actor
from backend.models.exceptions import ConflictException, LlmUnavailableException
from backend.services.assistant_service import AssistantService
from backend.services.booking_service import BookingService
from backend.services.knowledge_governance_service import KnowledgeGovernanceService
from backend.services.schedule_service import ScheduleService, compute_slot_times
from conftest import _save


def actor(identity):
    return Actor.of(identity[0], identity[1], identity[2])


# ---------- #4 the session follows the account ----------
@pytest.mark.parametrize("change", [{"status": AccountStatus.DISABLED}, {"status": AccountStatus.SUSPENDED},
                                    {"deleted_at": datetime(2026, 1, 1)}, {"role": Role.DOCTOR}])
def test_open_session_ends_when_the_account_changes(app, database, data, login, change):
    client = login(data["patient_user"])
    assert client.get("/api/v1/appointments").status_code == 200
    with app.app_context(), database.transaction():
        user = UserDAO(database).find_by_id(data["patient_user"][0])
        for field, value in change.items():
            setattr(user, field, value)
    assert client.get("/api/v1/appointments").status_code == 401


# ---------- #2 reschedule onto a time the patient already has ----------
def test_reschedule_cannot_create_two_appointments_at_the_same_time(app, database, data):
    with app.app_context():
        start = utcnow() + timedelta(days=3)
        with database.transaction():
            def slot(doctor_id, at):
                return _save(database, AvailabilitySlot(doctor_id=doctor_id, starts_at=at, status=SlotStatus.OPEN,
                                                        ends_at=at + timedelta(minutes=30), version=0)).slot_id
            other = AppointmentDAO(database).find_by_id(data["other_appt"]).slot.doctor_id
            mine, same_time, with_other = slot(data["doctor"], start + timedelta(hours=2)), slot(data["doctor"], start), \
                slot(other, start)
        service, patient = BookingService(database), actor(data["patient_user"])
        booked = service.book(patient, mine)
        service.book(patient, with_other)
        with pytest.raises(ConflictException):
            service.reschedule(patient, booked["appointment_id"], same_time)
        assert SlotDAO(database).find_by_id(mine).status == SlotStatus.BOOKED  # original booking untouched


# ---------- #6 time zones and stale slots ----------
def midnight_shift(day):
    return [WorkingHours(doctor_id=1, weekday=day.weekday(), start_time=time(0, 0), end_time=time(2, 0))]


def test_cairo_spring_change_skips_times_that_do_not_exist():
    day = date(2026, 4, 24)  # clocks go from 00:00 to 01:00
    slots = compute_slot_times(midnight_shift(day), day, 1, "Africa/Cairo", 30)
    assert [start for start, _ in slots] == [datetime(2026, 4, 23, 22, 0), datetime(2026, 4, 23, 22, 30)]


def test_cairo_autumn_change_keeps_slot_length():
    day = date(2026, 10, 29)  # 23:00-24:00 happens twice
    row = WorkingHours(doctor_id=1, weekday=day.weekday(), start_time=time(22, 0), end_time=time(23, 59))
    slots = compute_slot_times([row], day, 1, "Africa/Cairo", 30)
    assert len(slots) == 3 and all(end - start == timedelta(minutes=30) for start, end in slots)


def test_new_hours_remove_old_open_slots_and_never_overlap_a_booking(app, database, data):
    with app.app_context():
        service, doctor = ScheduleService(database, app.config), actor(data["doctor_user"])
        now = datetime(2027, 1, 4, 0, 0)
        day = lambda start, end: [{"weekday": number, "start": start, "end": end} for number in range(7)]
        service.set_working_hours(doctor, day("09:00", "11:00"), now=now)
        service.generate_slots(doctor, 3, now=now)
        slots = SlotDAO(database)
        before = slots.find_open_by_doctor(data["doctor"], now)
        with database.transaction():
            before[0].reserve()
            used, released = before[0].slot_id, before[1]
            appointment = AppointmentDAO(database).find_by_id(data["past_appt"])
            appointment.slot_id = released.slot_id  # history points at an open slot
        service.set_working_hours(doctor, day("09:15", "11:15"), now=now)
        assert slots.find_open_by_doctor(data["doctor"], now) == []
        assert slots.find_by_id(used).status == SlotStatus.BOOKED
        assert slots.find_by_id(released.slot_id).status == SlotStatus.BLOCKED
        service.generate_slots(doctor, 3, now=now)
        ranges = sorted(slots.find_ranges(data["doctor"], now, now + timedelta(days=5)))
        assert len(ranges) > 4 and all(first[1] <= second[0] for first, second in zip(ranges, ranges[1:]))


# ---------- #3 and the LLM call ----------
class FakeLlm:
    def __init__(self, database, reply, during=None):
        self.database, self.reply, self.during, self.in_transaction = database, reply, during, None

    def answer(self, question, sources):
        self.in_transaction = self.database.session.in_transaction()
        if self.during:
            self.during()
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture
def ask(app, database, data):
    with app.app_context():
        knowledge, admin = KnowledgeGovernanceService(database, app.config), actor(data["admin"])
        for title, content in (("Opening hours", "The clinic is open Sunday to Thursday from 9:00 to 17:00."),
                               ("Parking", "Paid parking is next to the clinic and is open all day.")):
            knowledge.publish_document(admin, knowledge.ingest_document(
                admin, {"title": title, "content": content}).document_id)

        def _ask(reply, during=None):
            llm = FakeLlm(database, reply, during)
            service = AssistantService(database, app.config, llm_client=llm)
            return llm, service.ask(actor(data["patient_user"]), "When is the clinic open?")
        yield _ask


def test_llm_runs_outside_a_transaction_and_cites_only_its_source(ask):
    llm, reply = ask("The clinic is open Sunday to Thursday from 9:00 to 17:00 [1].")
    assert llm.in_transaction is False
    assert reply["kind"] == "answer" and reply["sources"] == ["Opening hours v1"]


@pytest.mark.parametrize("reply", ["Take 2 pills of amoxicillin [9].", "", LlmUnavailableException()])
def test_bad_or_missing_llm_answer_falls_back_to_quoted_text(ask, reply):
    _, shown = ask(reply)
    assert shown["kind"] == "answer" and "9:00 to 17:00" in shown["text"]


def test_answer_is_kept_when_the_patient_opens_a_staff_ticket_meanwhile(app, database, data, ask):
    # a staff ticket does not lock the chat any more
    service = AssistantService(database, app.config, use_configured_llm=False)
    _, reply = ask("The clinic is open Sunday to Thursday from 9:00 to 17:00 [1].",
                   during=lambda: service.request_handoff(actor(data["patient_user"])))
    assert reply["kind"] == "answer" and reply["sources"] == ["Opening hours v1"]


def test_answer_is_dropped_when_the_patient_closes_the_chat_meanwhile(app, database, data, ask):
    service = AssistantService(database, app.config, use_configured_llm=False)
    _, reply = ask("The clinic is open Sunday to Thursday from 9:00 to 17:00 [1].",
                   during=lambda: service.new_conversation(actor(data["patient_user"])))
    assert reply["kind"] == "notice" and reply["sources"] == []


# ---------- abstention: a clinic topic that no published document covers ----------
@pytest.mark.parametrize("question", ["Do you have wifi?", "سعر الكشف كام؟", "Do you give refunds at the clinic?"])
def test_clinic_topic_without_evidence_abstains(app, database, data, ask, question):
    service = AssistantService(database, app.config, use_configured_llm=False)
    reply = service.ask(actor(data["patient_user"]), question)
    assert reply["kind"] == "abstained" and reply["sources"] == []


# ---------- embeddings survive a save, a reload and a re-index, with or without pgvector installed ----------
def test_embedding_round_trip_and_reindex(app, database, data):
    with app.app_context():
        knowledge, admin = KnowledgeGovernanceService(database, app.config), actor(data["admin"])
        document = knowledge.ingest_document(admin, {"title": "Parking", "content": "Parking is next to the clinic."})
        knowledge.publish_document(admin, document.document_id)
        database.remove()  # forget cached objects, read from the database

        def stored():
            return from_storage(KnowledgeChunkDAO(database).find_by_document(document.document_id)[0].embedding)
        before = stored()
        assert len(before) == EMBEDDING_DIMENSIONS and cosine(before, before) == pytest.approx(1.0)
        assert knowledge.reindex_all() == 1
        database.remove()
        assert stored() == pytest.approx(before)
        assert knowledge.retrieve(data["clinic_a"], "Where is the parking?")
