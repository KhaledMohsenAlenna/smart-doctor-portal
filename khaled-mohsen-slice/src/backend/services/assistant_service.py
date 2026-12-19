"""AssistantService: the patient assistant (UC-17) and handoff to clinic staff (UC-18).

The assistant answers ONLY from the clinic's published documents (retrieval-augmented).
Three outcomes:
  answer    - text built from the retrieved chunks, with the source documents cited
  abstained - nothing relevant in the approved documents; the patient can ask for a human
  refusal   - emergencies and medical advice (diagnosis, medicine, dosage) are never answered
With GEMINI_API_KEY the answer is written by Gemini from the same chunks; without it the
service returns the most relevant sentences, so the feature works offline and in tests.
"""
import re
from datetime import timedelta

from ..adapters.embedding import tokens
from ..adapters.llm_client import build_llm_client
from ..daos.chat_dao import ChatMessageDAO, ChatSessionDAO, HandoffRequestDAO
from ..models import ChatMessage, ChatSession, ChatStatus, HandoffRequest, HandoffStatus, Role, Sender, utcnow
from ..models.exceptions import ConflictException, ForbiddenException, LlmUnavailableException, ValidationException
from .audit_service import AuditService
from .knowledge_governance_service import KnowledgeGovernanceService

MAX_QUESTION_CHARS = 1000
MAX_ANSWER_SENTENCES = 3
EMERGENCY_PATTERNS = re.compile(
    r"chest pain|can'?t breathe|cannot breathe|short(ness)? of breath|heart attack|stroke|unconscious|"
    r"faint(ed|ing)|severe bleeding|bleeding (a lot|heavily)|suicid|kill myself|overdose|poison|"
    r"ألم في الصدر|مش قادر اتنفس|نزيف|انتحار|اغماء|إغماء", re.IGNORECASE)
MEDICAL_ADVICE_PATTERNS = re.compile(
    r"\b(diagnos\w*|dose|dosage|prescri\w*|medicine|medication|antibiotic\w*|pill\w*|tablet\w*|"
    r"should i take|what should i take|treat(ment)? for|is it (cancer|serious)|symptom\w*)\b|"
    r"دواء|علاج|جرعة|تشخيص", re.IGNORECASE)
SENTENCE_END = re.compile(r"(?<=[.!?؟])\s+")

EMERGENCY_REPLY = ("This sounds like it could be an emergency. Please call the ambulance on 123 or go to the "
                   "nearest emergency department now. The assistant cannot help with emergencies.")
MEDICAL_REPLY = ("I can't give medical advice, diagnoses or medicine doses. Please book an appointment so a "
                 "doctor can examine you.")
ABSTAIN_REPLY = ("I could not find this in the clinic's approved information. You can rephrase the question "
                 "or ask a staff member to contact you.")
HANDOFF_REPLY = "Your request was sent to the clinic staff. Someone will contact you during opening hours."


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

    @staticmethod
    def _check_patient(actor):
        if actor is None or actor.role != Role.PATIENT:
            raise ForbiddenException("The assistant is available to patients.")

    def _open_session(self, actor, now, create=True):
        session = self._sessions.find_open_for_user(actor.user_id, now)
        if session is None and create:
            hours = self._config.get("CHAT_RETENTION_HOURS", 720)
            session = self._sessions.save(ChatSession(user_id=actor.user_id, status=ChatStatus.ACTIVE,
                                                      expires_at=now + timedelta(hours=hours)))
        return session

    def _message_view(self, message, kind=None, titles=None):
        view = {"message_id": message.message_id, "sender": message.sender.value, "text": message.content,
                "created_at": message.created_at.isoformat() + "Z", "sources": titles or []}
        if kind is None:
            kind = "question" if message.sender == Sender.PATIENT else ("answer" if message.citations else "notice")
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
        if session is None:
            return {"session_id": None, "status": None, "messages": []}
        messages = [self._message_view(message, titles=self._source_titles(message))
                    for message in self._messages.find_by_session(session.session_id)]
        return {"session_id": session.session_id, "status": session.status.value, "messages": messages}

    def ask(self, actor, question, now=None):
        self._check_patient(actor)
        now = now or utcnow()
        question = (question or "").strip()
        if not question:
            raise ValidationException("Type a question first.")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValidationException(f"Questions can have at most {MAX_QUESTION_CHARS} characters.")

        with self._database.transaction():
            session = self._open_session(actor, now)
            self._messages.save(ChatMessage(session_id=session.session_id, sender=Sender.PATIENT, content=question,
                                            created_at=now))
            kind, text, documents = self._reply(session, actor, question, now)
            reply = ChatMessage(session_id=session.session_id, sender=Sender.ASSISTANT, content=text,
                                created_at=now + timedelta(microseconds=1))
            reply.set_citation_ids(document.document_id for document in documents)
            self._messages.save(reply)
        return self._message_view(reply, kind, [document.citation_label() for document in documents])

    def _reply(self, session, actor, question, now):
        if not session.accepts_assistant_answers(now):
            return "notice", "A staff member is handling this conversation and will reply to you.", []
        return self._answer(actor.clinic_id, question, now)

    def preview(self, actor, question, now=None):
        """Lets a clinic admin test what patients of the clinic would get. Nothing is saved."""
        clinic_id = self._knowledge.clinic_of(actor)
        question = (question or "").strip()[:MAX_QUESTION_CHARS]
        if not question:
            raise ValidationException("Type a question first.")
        kind, text, documents = self._answer(clinic_id, question, now or utcnow())
        return {"kind": kind, "text": text, "sources": [document.citation_label() for document in documents]}

    def _answer(self, clinic_id, question, now):
        if EMERGENCY_PATTERNS.search(question):
            return "refusal", EMERGENCY_REPLY, []
        if MEDICAL_ADVICE_PATTERNS.search(question):
            return "refusal", MEDICAL_REPLY, []
        results = self._knowledge.retrieve(clinic_id, question,
                                           top_k=self._config.get("RAG_TOP_K", 5),
                                           min_score=self._config.get("RAG_MIN_SCORE", 0.14), now=now)
        if not results:
            return "abstained", ABSTAIN_REPLY, []
        chunks = [chunk for _, chunk, _ in results]
        used = set(range(len(results)))
        text = None
        if self._llm is not None:
            try:
                text = self._llm.answer(question, [chunk.content for chunk in chunks])
            except LlmUnavailableException:
                text = None
            if text and "NOT_IN_SOURCES" in text:
                return "abstained", ABSTAIN_REPLY, []
        if not text:
            text, used = extractive_answer(question, chunks)
        documents, seen = [], set()
        for index, (_, _, document) in enumerate(results):
            if index in used and document.document_id not in seen:
                seen.add(document.document_id)
                documents.append(document)
        return "answer", text, documents

    # ---------- UC-18 handoff ----------
    def request_handoff(self, actor, now=None):
        self._check_patient(actor)
        now = now or utcnow()
        with self._database.transaction():
            session = self._open_session(actor, now, create=False)
            if session is None:
                raise ConflictException("Ask a question first, then ask for a staff member.")
            if session.status == ChatStatus.HANDOFF:
                raise ConflictException("The clinic staff already have your request.")
            session.mark_handoff()
            self._handoffs.save(HandoffRequest(session_id=session.session_id, status=HandoffStatus.OPEN))
            reply = self._messages.save(ChatMessage(session_id=session.session_id, sender=Sender.ASSISTANT,
                                                    content=HANDOFF_REPLY, created_at=now))
            self._audit.record(actor.user_id, "CHAT_HANDOFF_REQUESTED", "chat_session", session.session_id)
        return self._message_view(reply, "notice")

    def new_conversation(self, actor, now=None):
        self._check_patient(actor)
        with self._database.transaction():
            session = self._open_session(actor, now or utcnow(), create=False)
            if session is not None:
                session.close()
