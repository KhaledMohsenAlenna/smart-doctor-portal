"""AssistantService: the patient assistant (UC-17) and handoff to clinic staff (UC-18).

The assistant answers ONLY from the clinic's published documents (retrieval-augmented).
Three outcomes:
  answer    - text built from the retrieved chunks, with the source documents cited
  abstained - nothing relevant in the approved documents; the patient can ask for a human
  refusal   - crisis, emergency and medical messages are never answered (see safety_rules)
With an LLM key (Groq / OpenAI / Gemini, see llm_client) the answer is written by the model from the same chunks;
without one, or when every model call fails, the service returns the most relevant sentences ("extractive" mode),
so the feature works offline and in tests.

Database tools (assistant_tools): before retrieval, a question about doctors, free times or the patient's own
appointments is answered from the database, and a booking / cancel / reschedule request becomes a proposal whose
button opens the two-step confirmation page; the assistant itself never writes clinic data.
A staff ticket (UC-18) does not lock the chat: the ticket goes to the admin queue and the assistant keeps answering.

Before retrieval the question goes through query_understanding (typos, speech-to-text slips, Arabic letter variants).
Every reply carries "confidence": verified | low | unverified, and "mode": the provider that wrote it or "extractive".
"""
import logging
import re
from datetime import timedelta

from ..adapters.text_normalizer import is_arabic, tokens, topics
from ..adapters.llm_client import build_llm_client
from ..daos.chat_dao import ChatMessageDAO, ChatSessionDAO, HandoffRequestDAO, handoffs_for_user
from ..models import ChatMessage, ChatSession, ChatStatus, HandoffRequest, HandoffStatus, Role, Sender, utcnow
from ..models.exceptions import ConflictException, ForbiddenException, LlmUnavailableException, ValidationException
from .assistant_tools import AssistantTools
from .audit_service import AuditService
from .privacy_service import PrivacyService
from .grounding import check_answer
from .knowledge_governance_service import KnowledgeGovernanceService
from .query_understanding import admin_redirect_reply, domain_vocabulary, is_admin_request, understand
from .safety_rules import CRISIS, EMERGENCY, OUT_OF_SCOPE, abstain_reply, classify, refusal_reply

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 1000
MAX_ANSWER_SENTENCES = 3
SENTENCE_END = re.compile(r"(?<=[.!?؟])\s+")

CLOSED_REPLY = "This conversation was closed. Start a new conversation to keep chatting."
CLOSED_REPLY_AR = "المحادثة دي اتقفلت. ابدأ محادثة جديدة عشان نكمّل كلام."
TICKET_NOTICE_PREFIX = "Staff ticket #"
TICKET_NOTICE = (TICKET_NOTICE_PREFIX + "{ticket_id} is open. A staff member will reply here during opening hours. "
                 "You can keep chatting with the assistant.")
TICKET_NOTICE_PREFIX_AR = "تذكرة الدعم رقم #"
TICKET_NOTICE_AR = (TICKET_NOTICE_PREFIX_AR + "{ticket_id} مفتوحة. حد من فريق العيادة هيرد عليك هنا في مواعيد العمل. "
                    "وتقدر تكمّل كلام مع المساعد عادي.")
# an extractive answer quotes the approved documents as written; an Arabic question gets an Arabic lead-in
QUOTE_LEAD_AR = "ده المكتوب في مستندات العيادة المعتمدة (بالإنجليزي):"
# automatic staff handoff (UC-18): a crisis, an annoyed patient, or the assistant failing twice in a row
FRUSTRATION = re.compile(
    r"\b(useless|not helpful|unhelpful|waste of time|this is stupid|frustrat\w*|you (don'?t|do not|can'?t) understand|"
    r"(talk|speak) to (a |an )?(human|person|agent|someone|staff|real person)|real person|human agent)\b|"
    r"مش فاهم|مش بتفهم|مبتفهمش|(عايز|عاوز|محتاج) (اكلم|أكلم) (حد|موظف|بني ?[اآ]دم)|كلمني حد|زهقت|مفيش فايد[هة]|"
    r"انت مش مفيد", re.IGNORECASE)
NO_ANSWER_KINDS = {"abstained", "refusal"}  # out-of-scope chit-chat is not counted
REPEATED_NO_ANSWERS = 2
AUTO_HANDOFF_NOTICE = {
    "safety": ("A staff member has been alerted and will contact you. If you are in danger, call 123 now.",
               "تم تنبيه فريق العيادة وهيتواصلوا معاك. لو انت في خطر، كلّم 123 دلوقتي."),
    "frustration": ("Sorry this is not working. I opened staff ticket #{ticket_id}: a person will reply here during "
                    "opening hours.",
                    "آسفين إن ده مش نافع. فتحت تذكرة دعم رقم #{ticket_id}: حد من الفريق هيرد عليك هنا في مواعيد العمل."),
    "no_answer": ("I could not answer twice in a row, so I opened staff ticket #{ticket_id}. A person will reply here "
                  "during opening hours.",
                  "معرفتش أجاوب مرتين ورا بعض، ففتحت تذكرة دعم رقم #{ticket_id}. حد من الفريق هيرد عليك هنا في مواعيد العمل."),
}
# stored by older versions; still recognised when the support queue looks for the escalated question
LEGACY_HANDOFF_REPLY = "Your request was sent to the clinic staff. Someone will contact you during opening hours."


def is_ticket_notice(text):
    return bool(text) and (text.startswith((TICKET_NOTICE_PREFIX, TICKET_NOTICE_PREFIX_AR))
                           or text == LEGACY_HANDOFF_REPLY)


def extractive_answer(question, chunks):
    """The sentences of the retrieved chunks that share the most words with the question.
    Returns (text, indexes of the chunks used), so only the documents really quoted are cited."""
    wanted = set(tokens(question))
    candidates = []
    for rank, chunk in enumerate(chunks):
        for position, sentence in enumerate(SENTENCE_END.split(chunk.content)):
            overlap = len(wanted & set(tokens(sentence)))
            if overlap:
                candidates.append((overlap, -rank, -position, rank, position, sentence.strip()))
    if not candidates:
        return chunks[0].content, {0}
    best = sorted(candidates, reverse=True)[:MAX_ANSWER_SENTENCES]
    best.sort(key=lambda item: (item[3], item[4]))  # keep the original reading order
    return " ".join(item[5] for item in best), {item[3] for item in best}


def supporting_results(question, results):
    """Similarity alone also matches on words like "clinic". Keep only chunks about the topic asked for, and
    return nothing when a concept of the question (price, parking, password) is missing from all of them."""
    concepts, others = topics(question)
    wanted = concepts or others
    if not wanted:
        return results
    found = [(item, wanted & set(tokens(f"{item[2].title} {item[1].content}"))) for item in results]
    if concepts - set().union(*(match for _, match in found)):
        return []
    return [item for item, match in found if match]


class AssistantService:
    def __init__(self, database, config, llm_client=None, use_configured_llm=True):
        self._database = database
        self._config = config
        self._llm = llm_client if llm_client is not None else (build_llm_client(config) if use_configured_llm else None)
        self._knowledge = KnowledgeGovernanceService(database, config)
        self._sessions = ChatSessionDAO(database)
        self._messages = ChatMessageDAO(database)
        self._handoffs = HandoffRequestDAO(database)
        self._audit = AuditService(database)
        self.last_mode = None

    @staticmethod
    def _check_patient(actor):
        if actor is None or actor.role != Role.PATIENT:
            raise ForbiddenException("The assistant is available to patients.")

    def _open_session(self, actor, now, create=True):
        session = self._sessions.find_open_for_user(actor.user_id, now)
        if session is None and create:
            hours = self._config.get("CHAT_RETENTION_HOURS", 720)
            session = self._sessions.save(ChatSession(user_id=actor.user_id,
                                                      clinic_id=actor.clinic_id or self._config.get("DEFAULT_CLINIC_ID", 1),
                                                      status=ChatStatus.ACTIVE,
                                                      expires_at=now + timedelta(hours=hours)))
        return session

    def _message_view(self, message, kind=None, titles=None):
        view = {"message_id": message.message_id, "sender": message.sender.value, "text": message.content,
                "created_at": message.created_at.isoformat() + "Z", "sources": titles or []}
        if kind is None:
            kind = ("question" if message.sender == Sender.PATIENT else
                    message.kind or ("answer" if message.citations else "notice"))
        view["kind"] = kind
        return view

    def _source_titles(self, message):
        titles = []
        for document_id in message.citation_ids():
            document = self._knowledge.find_document(document_id)
            if document is not None:
                titles.append(document.citation_label())
        return titles

    # ---------- conversation ----------
    def conversation(self, actor, now=None):
        self._check_patient(actor)
        session = self._open_session(actor, now or utcnow(), create=False)
        ticket = self.open_ticket(actor)
        if session is None:
            return {"session_id": None, "status": None, "messages": [], "open_ticket": ticket,
                    "session_ticket_open": False}
        messages = [self._message_view(message, titles=self._source_titles(message))
                    for message in self._messages.find_by_session(session.session_id)]
        own = self._handoffs.find_by_session(session.session_id)
        return {"session_id": session.session_id, "status": session.status.value, "messages": messages,
                "open_ticket": ticket, "session_ticket_open": bool(own and own.is_open())}

    def open_ticket(self, actor):
        """The newest open staff ticket of this user (assistant escalation or Contact-admin form), or None."""
        for handoff, _ in handoffs_for_user(self._database, actor.user_id):
            if handoff.is_open():
                return {"ticket_id": handoff.handoff_id, "status": handoff.status.value}
        return None

    def ask(self, actor, question, now=None):
        self._check_patient(actor)
        now = now or utcnow()
        question = (question or "").strip()
        if not question:
            raise ValidationException("Type a question first.")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValidationException(f"Questions can have at most {MAX_QUESTION_CHARS} characters.")

        # 1. short transaction: store the question and read the evidence
        with self._database.transaction():
            session = self._open_session(actor, now)
            self._messages.save(ChatMessage(session_id=session.session_id, sender=Sender.PATIENT, content=question,
                                            created_at=now))
            tool = None
            category = classify(question)
            if category is None or category == OUT_OF_SCOPE:  # crisis, emergency and medical replies come first
                tool = AssistantTools(self._database, self._config).route(actor, question, now)
            if tool is not None:
                reply, meta = ("tool", tool["text"], []), {"intent": tool.get("intent"), "tool": tool}
            else:
                reply, meta = self._decide_with_meta(actor.clinic_id, question, now)
            allowed = reply[0] == "evidence" and PrivacyService(self._database, self._config).external_ai_allowed_for(
                actor)
        # 2. no transaction: a slow LLM must not hold a database connection or any lock
        if reply[0] == "evidence":
            reply = self._compose(question, reply[2], meta.get("query"), allow_external=allowed)
            meta["mode"] = self.last_mode
        # 3. short transaction: store the reply, unless the patient moved to staff meanwhile
        with self._database.transaction():
            session = self._sessions.find_by_id_for_update(session.session_id)
            if reply[0] in ("answer", "tool") and not session.accepts_assistant_answers(now):
                reply, meta = ("notice", CLOSED_REPLY_AR if is_arabic(question) else CLOSED_REPLY, []), {}
            kind, text, documents = reply
            message = ChatMessage(session_id=session.session_id, sender=Sender.ASSISTANT, content=text,
                                  created_at=now + timedelta(microseconds=1),
                                  kind="out_of_scope" if meta.get("category") == OUT_OF_SCOPE else kind)
            message.set_citation_ids(document.document_id for document in documents)
            self._messages.save(message)
            handoff = self._auto_handoff(actor, session, question, meta.get("category"), now)
        view = self._message_view(message, kind, [document.citation_label() for document in documents])
        result = {**view, **self._finish_meta(kind, meta)}
        if handoff is not None:
            result["handoff"] = handoff
        if kind == "tool":
            tool = meta["tool"]
            result.update(tool=tool["tool"], actions=tool.get("actions", []), write=tool.get("write", False),
                          rows=tool.get("rows", []))
        return result

    def query(self, actor, question, now=None):
        """One stateless question from a doctor or an admin (their copilot pages and /api/v1/assistant/query).
        Safety first, then the role's database tools, then the clinic's approved documents with citations.
        Nothing is stored and nothing is written: write tools only return confirmation buttons."""
        if actor is None or actor.role not in (Role.DOCTOR, Role.CLINIC_ADMIN):
            raise ForbiddenException("Patients use the chat on their dashboard.")
        now = now or utcnow()
        question = (question or "").strip()
        if not question:
            raise ValidationException("Type a question first.")
        question = question[:MAX_QUESTION_CHARS]
        category = classify(question)
        if category is not None and category != OUT_OF_SCOPE:
            return {"kind": "refusal", "text": refusal_reply(category, question), "sources": [], "actions": [],
                    "rows": [], "tool": None, "write": False, **self._finish_meta("refusal", {})}
        with self._database.transaction():
            tool = AssistantTools(self._database, self._config).route(actor, question, now)
        if tool is not None:
            return {"kind": "tool", "text": tool["text"], "sources": [], "actions": tool["actions"],
                    "rows": tool["rows"], "tool": tool["tool"], "write": tool["write"],
                    **self._finish_meta("tool", {"intent": tool["intent"]})}
        (kind, text, documents), meta = self._answer_with_meta(self._staff_clinic(actor), question, now)
        return {"kind": kind, "text": text, "sources": [document.citation_label() for document in documents],
                "actions": [], "rows": [], "tool": None, "write": False, **self._finish_meta(kind, meta)}

    def _staff_clinic(self, actor):
        if actor.role == Role.CLINIC_ADMIN:
            return self._knowledge.clinic_of(actor)
        from ..daos.doctor_dao import DoctorDAO
        doctor = DoctorDAO(self._database).find_by_user_id(actor.user_id)
        if doctor is None:
            raise ForbiddenException("This account has no doctor profile.")
        return doctor.clinic_id

    def preview(self, actor, question, now=None):
        """Lets a clinic admin test what patients of the clinic would get. Nothing is saved."""
        clinic_id = self._knowledge.clinic_of(actor)
        question = (question or "").strip()[:MAX_QUESTION_CHARS]
        if not question:
            raise ValidationException("Type a question first.")
        (kind, text, documents), meta = self._answer_with_meta(clinic_id, question, now or utcnow())
        return {"kind": kind, "text": text, "sources": [document.citation_label() for document in documents],
                **self._finish_meta(kind, meta)}

    def _answer(self, clinic_id, question, now):
        return self._answer_with_meta(clinic_id, question, now)[0]

    def _answer_with_meta(self, clinic_id, question, now):
        with self._database.transaction():
            reply, meta = self._decide_with_meta(clinic_id, question, now)
            allowed = PrivacyService(self._database, self._config).external_ai_allowed(clinic_id)
        if reply[0] == "evidence":
            reply = self._compose(question, reply[2], meta.get("query"), allow_external=allowed)
            meta["mode"] = self.last_mode
        return reply, meta

    @staticmethod
    def _finish_meta(kind, meta):
        """confidence: verified (documents support the question as asked), low (the answer rests on a corrected or
        ambiguous reading), unverified (nothing in the approved documents reached RAG_MIN_SCORE)."""
        if kind == "answer":
            confidence = "low" if meta.get("low") else "verified"
        elif kind == "abstained":
            confidence = "unverified"
        else:
            confidence = None
        return {"confidence": confidence, "mode": meta.get("mode") if kind == "answer" else None,
                "interpreted_as": meta.get("interpreted_as"), "ambiguous": meta.get("ambiguous", []),
                "intent": meta.get("intent"), "doctor_name": meta.get("doctor_name")}

    def _understand(self, clinic_id, question, now):
        words = self._knowledge.vocabulary(clinic_id, now)
        domain_words, doctors = domain_vocabulary(self._database, clinic_id)
        return understand(question, words | domain_words, doctors)

    def _supported(self, clinic_id, query, now):
        results = self._knowledge.retrieve(clinic_id, query, top_k=self._config.get("RAG_TOP_K", 5),
                                           min_score=self._config.get("RAG_MIN_SCORE", 0.14), now=now)
        return supporting_results(query, results)

    def _decide(self, clinic_id, question, now):
        return self._decide_with_meta(clinic_id, question, now)[0]

    def _decide_with_meta(self, clinic_id, question, now):
        """Safety gate, typo-tolerant reading, then retrieval. No LLM.
        Returns (final reply or ("evidence", None, results), meta)."""
        category = classify(question)
        if category is not None and category != OUT_OF_SCOPE:  # crisis, emergency and medical are final
            return ("refusal", refusal_reply(category, question), []), {"category": category}
        reading = self._understand(clinic_id, question, now)
        meta = {"interpreted_as": reading.interpreted_as, "ambiguous": reading.ambiguous, "intent": reading.intent,
                "doctor_name": reading.doctor_name, "low": bool(reading.ambiguous), "query": reading.query}
        if reading.changed:
            # the corrected reading decides the topic allow-list ("cancle" is a clinic question), and is checked
            # again for crisis / emergency / medical words so a correction cannot slip past the safety gate
            category = classify(reading.query)
        if category is not None and category != OUT_OF_SCOPE:
            meta["category"] = category
            return ("refusal", refusal_reply(category, question), []), meta
        if is_admin_request(question, reading.query):
            # add / change / remove a doctor, specialty, clinic, schedule or document: the assistant never writes,
            # so it points to the admin pages (clinic admins only, every change behind the confirmation gate)
            meta["intent"] = "admin_action"
            return ("admin_action", admin_redirect_reply(question), []), meta
        if category is not None:
            meta["category"] = category
            return ("refusal", refusal_reply(category, question), []), meta
        results = self._supported(clinic_id, reading.query, now)
        if not results:
            return ("abstained", abstain_reply(question), []), meta
        if reading.changed and not self._supported(clinic_id, question, now):
            meta["low"] = True  # only our corrected reading found support
        return ("evidence", None, results), meta

    def _compose(self, question, results, retrieval_query=None, allow_external=True):
        """Returns (kind, text, documents); self.last_mode = provider that wrote the text, or "extractive".
        allow_external=False (PDPL kill switch: deployment, clinic or patient said no): no LLM call at all."""
        sources = [chunk.content for _, chunk, _ in results]
        checked = None
        self.last_mode = "extractive"
        if self._llm is not None and allow_external:
            try:
                raw = self._llm.answer(question, sources)
            except LlmUnavailableException:
                raw = ""
            provider = getattr(self._llm, "last_provider", None) or getattr(self._llm, "provider", None)
            if "NOT_IN_SOURCES" in raw:
                self.last_mode = provider
                return "abstained", abstain_reply(question), []
            checked = check_answer(raw, sources) if raw else None
            if raw and checked is None:
                logger.warning("llm_answer_rejected")  # never log the text
            if checked:
                self.last_mode = provider
        text, used = checked or extractive_answer(retrieval_query or question, [chunk for _, chunk, _ in results])
        if not checked and is_arabic(question) and not is_arabic(text):
            text = f"{QUOTE_LEAD_AR}\n{text}"  # no model to translate: say so in Arabic, then quote
        documents = {results[index][2].document_id: results[index][2] for index in sorted(used)}
        return "answer", text, list(documents.values())

    # ---------- UC-18 handoff ----------
    def handoff_reason(self, session, question, category):
        """safety | frustration | no_answer | None. Called after the newest reply is stored."""
        if category in (CRISIS, EMERGENCY):
            return "safety"
        if FRUSTRATION.search(question or ""):
            return "frustration"
        replies = [message for message in self._messages.find_by_session(session.session_id)
                   if message.sender == Sender.ASSISTANT and message.kind not in (None, "notice", "out_of_scope")]
        recent = replies[-REPEATED_NO_ANSWERS:]
        if len(recent) == REPEATED_NO_ANSWERS and all(message.kind in NO_ANSWER_KINDS for message in recent):
            return "no_answer"
        return None

    def _auto_handoff(self, actor, session, question, category, now):
        """Opens a staff ticket by itself when handoff_reason() says so and none is open. Inside the caller's
        transaction. Returns {"ticket_id", "reason", "text"} or None."""
        reason = self.handoff_reason(session, question, category)
        if reason is None:
            return None
        ticket = self._handoffs.find_by_session(session.session_id)
        if ticket is not None and ticket.is_open():
            return None  # staff already have it
        if ticket is None:
            ticket = self._handoffs.save(HandoffRequest(session_id=session.session_id, status=HandoffStatus.OPEN))
        else:
            ticket.reopen()
        english, arabic_text = AUTO_HANDOFF_NOTICE[reason]
        text = (arabic_text if is_arabic(question) else english).format(ticket_id=ticket.handoff_id)
        if reason == "safety":  # the queue sees the ticket number; the patient sees the safety line
            text = f"{text} ({TICKET_NOTICE_PREFIX if not is_arabic(question) else TICKET_NOTICE_PREFIX_AR}{ticket.handoff_id})"
        self._messages.save(ChatMessage(session_id=session.session_id, sender=Sender.ASSISTANT, content=text,
                                        created_at=now + timedelta(microseconds=2), kind="notice"))
        self._audit.record(actor.user_id, "CHAT_HANDOFF_AUTO", "handoff_request", ticket.handoff_id)
        logger.info("assistant_auto_handoff ticket=%s reason=%s", ticket.handoff_id, reason)
        return {"ticket_id": ticket.handoff_id, "reason": reason, "text": text}
    def request_handoff(self, actor, now=None):
        """Opens (or reopens) a staff ticket for this chat in the admin support queue. The chat stays ACTIVE."""
        self._check_patient(actor)
        now = now or utcnow()
        with self._database.transaction():
            session = self._open_session(actor, now, create=False)
            if session is None:
                raise ConflictException("Ask a question first, then ask for a staff member.")
            ticket = self._handoffs.find_by_session(session.session_id)
            asked = [message.content for message in self._messages.find_by_session(session.session_id)
                     if message.sender == Sender.PATIENT]
            arabic = bool(asked) and is_arabic(asked[-1])  # the notice speaks the language of the chat
            if ticket is not None and ticket.is_open():
                raise ConflictException(
                    f"تذكرة الدعم رقم #{ticket.handoff_id} مفتوحة بالفعل. تقدر تكمّل كلام مع المساعد." if arabic else
                    f"Staff ticket #{ticket.handoff_id} is already open. You can keep chatting with the assistant.")
            if ticket is None:
                ticket = self._handoffs.save(HandoffRequest(session_id=session.session_id, status=HandoffStatus.OPEN))
            else:
                ticket.reopen()
            reply = self._messages.save(ChatMessage(session_id=session.session_id, sender=Sender.ASSISTANT,
                                                    content=(TICKET_NOTICE_AR if arabic else TICKET_NOTICE)
                                                    .format(ticket_id=ticket.handoff_id),
                                                    created_at=now, kind="notice"))
            self._audit.record(actor.user_id, "CHAT_HANDOFF_REQUESTED", "handoff_request", ticket.handoff_id)
        return {**self._message_view(reply, "notice"), "ticket_id": ticket.handoff_id}

    def new_conversation(self, actor, now=None):
        self._check_patient(actor)
        with self._database.transaction():
            session = self._open_session(actor, now or utcnow(), create=False)
            if session is not None:
                session.close()
