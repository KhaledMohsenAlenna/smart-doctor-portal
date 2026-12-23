"""SupportTicketService: the Contact-admin page. Any signed-in role sends a ticket to the clinic admins.

A ticket goes into the same queue as the assistant's "Talk to a staff member" handoffs (UC-18), so the admin AI
operations copilot triages it, offers a draft and sends the reply through its two-step confirmation gate.
No new tables: a ticket is a chat session that holds the requester's message and an OPEN handoff request.
The session is stored CLOSED so it never becomes the patient's live assistant chat; the admin reply is written to it
and shown on the requester's Contact-admin page. Tickets are audited (SUPPORT_TICKET_CREATED).
"""
from datetime import timedelta

from ..daos.chat_dao import ChatMessageDAO, ChatSessionDAO, HandoffRequestDAO, count_open_handoffs_for_user, handoffs_for_user
from ..models import ChatMessage, ChatSession, ChatStatus, HandoffRequest, HandoffStatus, Role, Sender, utcnow
from ..models.exceptions import ConflictException, ForbiddenException, ValidationException
from .audit_service import AuditService

CATEGORIES = {
    "appointment": "Appointments",
    "account": "Account and sign-in",
    "technical": "Technical problem",
    "assistant": "Assistant answer",
    "other": "Other",
}
SENDER_BY_ROLE = {Role.PATIENT: Sender.PATIENT, Role.DOCTOR: Sender.DOCTOR, Role.CLINIC_ADMIN: Sender.STAFF,
                  Role.SUPPORT: Sender.STAFF}
MAX_SUBJECT_CHARS = 120
MAX_MESSAGE_CHARS = 2000
MAX_OPEN_TICKETS = 5


def ticket_text(category, subject, message):
    return f"[{CATEGORIES[category]}] {subject}\n\n{message}"


class SupportTicketService:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._sessions = ChatSessionDAO(database)
        self._messages = ChatMessageDAO(database)
        self._handoffs = HandoffRequestDAO(database)
        self._audit = AuditService(database)

    @staticmethod
    def _check_role(actor):
        if actor is None or actor.role not in SENDER_BY_ROLE:
            raise ForbiddenException("Your role cannot send support requests.")

    def create_ticket(self, actor, category, subject, message, now=None):
        self._check_role(actor)
        category = (category or "").strip().lower()
        subject = " ".join((subject or "").split())
        message = (message or "").strip()
        errors = {}
        if category not in CATEGORIES:
            errors["category"] = "Choose a topic."
        if not subject:
            errors["subject"] = "Write a short subject."
        elif len(subject) > MAX_SUBJECT_CHARS:
            errors["subject"] = f"Keep the subject under {MAX_SUBJECT_CHARS} characters."
        if not message:
            errors["message"] = "Describe what you need."
        elif len(message) > MAX_MESSAGE_CHARS:
            errors["message"] = f"Keep the message under {MAX_MESSAGE_CHARS} characters."
        if errors:
            raise ValidationException(" ".join(errors.values()), details=errors)
        now = now or utcnow()
        with self._database.transaction():
            if count_open_handoffs_for_user(self._database, actor.user_id) >= MAX_OPEN_TICKETS:
                raise ConflictException(f"You already have {MAX_OPEN_TICKETS} open requests. Wait for a reply first.")
            hours = self._config.get("CHAT_RETENTION_HOURS", 720)
            session = self._sessions.save(ChatSession(user_id=actor.user_id,
                                                      clinic_id=actor.clinic_id or self._config.get("DEFAULT_CLINIC_ID", 1),
                                                      status=ChatStatus.CLOSED,
                                                      expires_at=now + timedelta(hours=hours)))
            self._messages.save(ChatMessage(session_id=session.session_id, sender=SENDER_BY_ROLE[actor.role],
                                            content=ticket_text(category, subject, message), created_at=now))
            handoff = self._handoffs.save(HandoffRequest(session_id=session.session_id, status=HandoffStatus.OPEN))
            self._audit.record(actor.user_id, "SUPPORT_TICKET_CREATED", "handoff_request", handoff.handoff_id)
        return {"ticket_id": handoff.handoff_id, "status": handoff.status.value, "category": category,
                "subject": subject}

    def my_tickets(self, actor):
        """The requester's own tickets and assistant handoffs with the staff replies. Never other users' rows."""
        self._check_role(actor)
        rows = []
        for handoff, session in handoffs_for_user(self._database, actor.user_id):
            messages = self._messages.find_by_session(session.session_id)
            from_chat = any(m.sender == Sender.ASSISTANT for m in messages)
            if from_chat:  # assistant handoff: the request is the patient's last question
                asked = [m for m in messages if m.sender == Sender.PATIENT]
                request = asked[-1] if asked else None
            else:          # contact form: the first message is the ticket (an admin's ticket is also STAFF)
                request = messages[0] if messages else None
            replies = [m for m in messages if m.sender == Sender.STAFF and m is not request]
            rows.append({"ticket_id": handoff.handoff_id, "status": handoff.status.value,
                         "source": "assistant_chat" if from_chat else "contact_form",
                         "request": request.content if request else "",
                         "created_at": messages[0].created_at.strftime("%Y-%m-%d %H:%M") if messages else "",
                         "replies": [{"text": m.content, "at": m.created_at.strftime("%Y-%m-%d %H:%M")}
                                     for m in replies]})
        return rows
