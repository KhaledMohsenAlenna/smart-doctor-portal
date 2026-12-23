"""AdminCopilotService: Phase 5 AI operations copilot (support queue and RAG governance).

Support queue: patient handoff requests (UC-18) and Contact-admin tickets from any role
(SupportTicketService), with a triage label, a draft reply from the
clinic's approved documents, and an approval gate. Crisis, emergency and medical requests are
escalated: no AI draft is offered and the reply must be written by staff.
Every chat and ticket records its clinic (patients ask the assistant of DEFAULT_CLINIC_ID; staff tickets
belong to the sender's clinic), and an admin sees and answers only their own clinic's queue and log.
"""
from datetime import timedelta

from ..adapters.embedding import cosine, from_storage
from ..daos.chat_dao import (ChatMessageDAO, ChatSessionDAO, HandoffRequestDAO, open_handoffs,
                             previous_patient_message, recent_assistant_messages_without_citations)
from ..daos.knowledge_dao import KnowledgeChunkDAO, KnowledgeDocumentDAO
from ..daos.user_dao import UserDAO
from ..models import ChatMessage, HandoffStatus, Sender, utcnow
from ..models.exceptions import ConflictException, NotFoundException, ValidationException
from .assistant_service import AssistantService, is_ticket_notice
from .audit_service import AuditService
from .doctor_directory_service import DoctorDirectoryService
from .grounding import _numbers
from .knowledge_governance_service import KnowledgeGovernanceService
from .safety_rules import CRISIS, EMERGENCY, MEDICAL, abstain_reply, classify

ESCALATE = {CRISIS, EMERGENCY, MEDICAL}
MAX_REPLY_CHARS = 2000
EXPIRING_DAYS = 14
STALE_DAYS = 180
CONFLICT_SIMILARITY = 0.75
ABSTAIN_TEXTS = {abstain_reply("clinic"), abstain_reply("عيادة")}


def triage(question):
    category = classify(question or "")
    return {"category": category or "general", "escalate": category in ESCALATE}


class AdminCopilotService:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._directory = DoctorDirectoryService(database)
        self._sessions = ChatSessionDAO(database)
        self._messages = ChatMessageDAO(database)
        self._handoffs = HandoffRequestDAO(database)
        self._documents = KnowledgeDocumentDAO(database)
        self._chunks = KnowledgeChunkDAO(database)
        self._audit = AuditService(database)
        self._users = UserDAO(database)

    def _clinic_id(self, actor):
        return self._directory.admin_profile(actor).clinic_id

    def _default_clinic_id(self):
        return self._config.get("DEFAULT_CLINIC_ID", 1)

    def handles_patient_chats(self, actor):
        """Patients chat with the default clinic's assistant: other clinics see only their staff tickets."""
        return self._clinic_id(actor) == self._default_clinic_id()

    def _open_handoffs(self, actor):
        return open_handoffs(self._database, self._clinic_id(actor), self._default_clinic_id())

    def _in_clinic(self, actor, handoff):
        session = self._sessions.find_by_id(handoff.session_id)
        if session is None:
            return False
        return (session.clinic_id or self._default_clinic_id()) == self._clinic_id(actor)

    # ---------- support queue ----------
    def _request(self, session_id):
        """(text, source, requester role) of a queue item. An assistant handoff asks with the patient's last question;
        a Contact-admin ticket (no assistant turns) with its first message, whatever the requester's role."""
        messages = self._messages.find_by_session(session_id)
        session = self._sessions.find_by_id(session_id)
        user = self._users.find_by_id(session.user_id) if session else None
        role = user.role.value if user else None
        if any(message.sender == Sender.ASSISTANT for message in messages):
            # the chat goes on after the escalation, so the request is the question asked just before the newest
            # "Staff ticket #N is open" notice (or the last question when there is no notice)
            notices = [index for index, message in enumerate(messages)
                       if message.sender == Sender.ASSISTANT
                       and (message.kind == "notice" or is_ticket_notice(message.content))]
            before = messages[:notices[-1]] if notices else messages
            questions = [message for message in before if message.sender == Sender.PATIENT]
            return (questions[-1].content if questions else ""), "assistant_chat", role
        return (messages[0].content if messages else ""), "contact_form", role

    def support_queue(self, actor):
        draft_service = AssistantService(self._database, self._config, use_configured_llm=False)  # fast list drafts
        rows = []
        for handoff in self._open_handoffs(actor):
            question, source, role = self._request(handoff.session_id)
            label = triage(question)
            draft = None if label["escalate"] or not question else draft_service.preview(actor, question)
            rows.append({"handoff_id": handoff.handoff_id, "status": handoff.status.value, "question": question,
                         "triage": label["category"], "escalate": label["escalate"], "draft": draft,
                         "source": source, "from_role": role})
        return rows

    def queue_summary(self, actor):
        """The open tickets without AI drafts (fast): for the assistant's "open support tickets" answer."""
        rows = []
        for handoff in self._open_handoffs(actor):
            question, source, role = self._request(handoff.session_id)
            label = triage(question)
            rows.append({"handoff_id": handoff.handoff_id, "status": handoff.status.value, "question": question,
                         "triage": label["category"], "escalate": label["escalate"], "source": source,
                         "source_label": "Contact form" if source == "contact_form" else "Assistant chat",
                         "from_role": role})
        rows.sort(key=lambda row: not row["escalate"])  # escalations first
        return rows

    def _own_handoff(self, actor, handoff_id):
        handoff = self._handoffs.find_by_id(handoff_id)
        if handoff is None or not self._in_clinic(actor, handoff):
            raise NotFoundException("Support request not found.")
        return handoff

    def preview_reply(self, actor, handoff_id):
        """Step 1: the draft shown for approval. Uses the configured LLM when there is one."""
        handoff = self._own_handoff(actor, handoff_id)
        if handoff.status == HandoffStatus.RESOLVED:
            raise ConflictException("This request is already resolved.")
        question, source, role = self._request(handoff.session_id)
        label = triage(question)
        draft = None
        if not label["escalate"] and question:
            draft = AssistantService(self._database, self._config).preview(actor, question)
        warnings = ["The reply is sent to the patient's chat as a staff message and the request is resolved."]
        if label["escalate"]:
            warnings.insert(0, f"Escalated ({label['category']}): no AI draft. Write the reply yourself; never give a "
                               "diagnosis or treatment advice in chat. For emergencies direct the patient to 123.")
        return {"title": "Approve a reply to a support request",
                "summary": [f"Request #{handoff.handoff_id}"
                            + (" (Contact-admin form)" if source == "contact_form" else " (assistant chat)"),
                            f"From: {(role or 'unknown').replace('_', ' ').title()}",
                            f"Request: {question or '(no question)'}",
                            f"Triage: {label['category']}"],
                "warnings": warnings, "draft_text": (draft or {}).get("text", "") if draft and draft["kind"] == "answer" else "",
                "draft_sources": (draft or {}).get("sources", []), "escalate": label["escalate"]}

    def send_reply(self, actor, handoff_id, text, now=None):
        text = (text or "").strip()
        if not text:
            raise ValidationException("Write the reply before sending it.")
        if len(text) > MAX_REPLY_CHARS:
            raise ValidationException(f"Replies can have at most {MAX_REPLY_CHARS} characters.")
        now = now or utcnow()
        with self._database.transaction():
            handoff = self._handoffs.find_by_id_for_update(handoff_id)
            if handoff is None or not self._in_clinic(actor, handoff):
                raise NotFoundException("Support request not found.")
            if handoff.status == HandoffStatus.RESOLVED:
                raise ConflictException("This request is already resolved.")
            handoff.assign(actor.user_id)
            self._messages.save(ChatMessage(session_id=handoff.session_id, sender=Sender.STAFF, content=text,
                                            created_at=now))
            handoff.resolve()
            self._audit.record(actor.user_id, "SUPPORT_REPLY_SENT", "handoff_request", handoff.handoff_id)
        return handoff

    # ---------- RAG governance ----------
    def unanswered_queries(self, actor, limit=50, now=None):
        clinic_id = self._clinic_id(actor)
        knowledge = KnowledgeGovernanceService(self._database, self._config)
        rows = []
        for message in recent_assistant_messages_without_citations(self._database, clinic_id,
                                                                   self._default_clinic_id()):
            if message.content not in ABSTAIN_TEXTS:
                continue
            question = previous_patient_message(self._database, message)
            if question is None:
                continue
            best = knowledge.retrieve(clinic_id, question.content, top_k=1, min_score=0.0, now=now or utcnow())
            rows.append({"question": question.content, "asked_at": question.created_at.strftime("%Y-%m-%d %H:%M"),
                         "best_score": round(best[0][0], 3) if best else None,
                         "best_source": best[0][2].citation_label() if best else None})
            if len(rows) >= limit:
                break
        return rows

    def document_flags(self, actor, now=None):
        now = now or utcnow()
        documents = self._documents.find_by_clinic(self._clinic_id(actor))
        flags = []
        for document in documents:
            if not document.is_published():
                continue
            if document.is_expired(now):
                flags.append({"document": document.citation_label(), "flag": "STALE",
                              "detail": "Published but expired: the assistant no longer uses it."})
            elif document.expires_at and document.expires_at <= now + timedelta(days=EXPIRING_DAYS):
                flags.append({"document": document.citation_label(), "flag": "EXPIRING",
                              "detail": f"Expires on {document.expires_at:%Y-%m-%d}."})
            elif document.published_at and document.published_at <= now - timedelta(days=STALE_DAYS):
                flags.append({"document": document.citation_label(), "flag": "STALE",
                              "detail": f"Published more than {STALE_DAYS} days ago; review it."})
        flags += self._conflicts([document for document in documents if document.is_retrievable(now)])
        return flags

    def _conflicts(self, documents):
        """Heuristic: very similar passages in two documents that state different numbers (times, prices)."""
        by_id = {document.document_id: document for document in documents}
        chunks = [(chunk, from_storage(chunk.embedding)) for chunk in self._chunks.find_by_documents(by_id.keys())]
        seen, flags = set(), []
        for index, (first, first_vector) in enumerate(chunks):
            for second, second_vector in chunks[index + 1:]:
                if first.document_id == second.document_id or not first_vector or not second_vector:
                    continue
                pair = tuple(sorted((first.document_id, second.document_id)))
                if pair in seen:
                    continue
                numbers_a, numbers_b = _numbers(first.content), _numbers(second.content)
                if (cosine(first_vector, second_vector) >= CONFLICT_SIMILARITY and numbers_a and numbers_b
                        and numbers_a != numbers_b):
                    seen.add(pair)
                    flags.append({"document": f"{by_id[pair[0]].citation_label()} / {by_id[pair[1]].citation_label()}",
                                  "flag": "POSSIBLE_CONFLICT",
                                  "detail": "Similar passages state different numbers. Check which one is current."})
        return flags
