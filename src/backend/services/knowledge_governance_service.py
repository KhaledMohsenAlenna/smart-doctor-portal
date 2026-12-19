"""KnowledgeGovernanceService: the clinic's approved documents for the assistant.

UC-31 add / edit a draft, UC-32 publish / unpublish. Only PUBLISHED and not expired documents
of the patient's clinic are ever used to answer (KnowledgeDocument.is_retrievable).
Each document is split into chunks; every chunk gets an embedding for retrieval.
"""
import re
from datetime import datetime, time

from ..adapters.embedding import (HASH_STRATEGY, HashEmbedder, build_embedder, cosine, from_storage, strategy_of,
                                  tag, to_storage)
from ..models.exceptions import LlmUnavailableException
from ..daos.clinic_admin_dao import ClinicAdminDAO
from ..daos.knowledge_dao import KnowledgeChunkDAO, KnowledgeDocumentDAO
from ..models import KnowledgeChunk, KnowledgeDocument, PublicationStatus, Role, utcnow
from ..models.base import local_to_utc
from ..models.exceptions import ConflictException, ForbiddenException, NotFoundException, ValidationException
from .audit_service import AuditService
from .validation import parse_iso_date, required_text

MAX_DOCUMENT_CHARS = 50_000
SENTENCE_END = re.compile(r"(?<=[.!?؟])\s+")


def split_into_chunks(content, max_chars):
    """Paragraphs are kept together; a paragraph longer than max_chars is cut at sentence ends."""
    chunks = []
    for paragraph in re.split(r"\n\s*\n", content.strip()):
        paragraph = " ".join(paragraph.split())
        if not paragraph:
            continue
        current = ""
        for sentence in SENTENCE_END.split(paragraph):
            if current and len(current) + 1 + len(sentence) > max_chars:
                chunks.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            chunks.append(current)
    return chunks


def document_state(document, now):
    if document.is_published() and document.is_expired(now):
        return "EXPIRED"
    return document.status.value


class KnowledgeGovernanceService:
    def __init__(self, database, config):
        self._database = database
        self._max_chars = config.get("RAG_CHUNK_MAX_CHARS", 500)
        self._embedder = build_embedder(config)  # Strategy: hash (offline) or a semantic API model
        self._lexical = HashEmbedder()
        self._dense_min_score = float(config.get("RAG_MIN_SCORE_DENSE", 0.55))
        self._documents = KnowledgeDocumentDAO(database)
        self._chunks = KnowledgeChunkDAO(database)
        self._admins = ClinicAdminDAO(database)
        self._audit = AuditService(database)

    # ---------- helpers ----------
    def clinic_of(self, actor):
        if actor is None or actor.role != Role.CLINIC_ADMIN:
            raise ForbiddenException("Only clinic admins manage the knowledge base.")
        admin = self._admins.find_by_user_id(actor.user_id)
        if admin is None:
            raise ForbiddenException("This account is not linked to a clinic.")
        return admin.clinic_id

    def _own_document(self, actor, document_id):
        document = self._documents.find_by_id(document_id)
        if document is None or document.clinic_id != self.clinic_of(actor):
            raise NotFoundException("Document not found.")
        return document

    def document_view(self, document, now=None, with_chunks=False):
        now = now or utcnow()
        view = {"document_id": document.document_id, "title": document.title, "version": document.version,
                "status": document_state(document, now),
                "published_at": document.published_at.isoformat() if document.published_at else None,
                "expires_at": document.expires_at.date().isoformat() if document.expires_at else None}
        chunks = self._chunks.find_by_document(document.document_id)
        view["chunk_count"] = len(chunks)
        if with_chunks:
            view["chunks"] = [chunk.content for chunk in chunks]
            view["content"] = "\n\n".join(view["chunks"])
        return view

    def _parse_input(self, data):
        title = required_text(data, "title", 200)
        content = required_text(data, "content", MAX_DOCUMENT_CHARS)
        expires_at = None
        if data.get("expires_on"):
            expires_at = local_to_utc(datetime.combine(parse_iso_date(data["expires_on"]), time(23, 59)), "UTC")
        return title, content, expires_at

    def _index(self, document, content):
        """(Re)builds the chunks and their embeddings of one document."""
        self._chunks.delete_by_document(document.document_id)
        is_sqlite = self._database.is_sqlite
        pieces = split_into_chunks(content, self._max_chars)
        if not pieces:
            raise ValidationException("The document has no text.")
        for index, text in enumerate(pieces):
            name, vector = self._embed_chunk(document.title, text)
            self._chunks.save(KnowledgeChunk(
                document_id=document.document_id, chunk_index=index, content=text,
                embedding_ref=tag(KnowledgeChunk.build_embedding_ref(document.document_id, document.version, index),
                                  name),
                embedding=to_storage(vector, is_sqlite)))

    def _embed_chunk(self, title, text):
        """(strategy name, vector). A failing semantic API never blocks publishing: the chunk gets a hash vector."""
        try:
            return self._embedder.name, self._embedder.embed(f"{title}. {text}")
        except LlmUnavailableException:
            return HASH_STRATEGY, self._lexical.embed(f"{title}. {text}")

    def reindex_all(self):
        """Old and new vectors cannot be compared, so all chunks change in one transaction."""
        with self._database.transaction():
            titles = {document.document_id: document.title for document in self._documents.find_all_by()}
            chunks = self._chunks.find_by_documents(titles.keys())
            for chunk in chunks:
                name, vector = self._embed_chunk(titles[chunk.document_id], chunk.content)
                chunk.embedding = to_storage(vector, self._database.is_sqlite)
                chunk.embedding_ref = tag((chunk.embedding_ref or "").split("@", 1)[0] or
                                          KnowledgeChunk.build_embedding_ref(chunk.document_id, 1, chunk.chunk_index),
                                          name)
        return len(chunks)

    # ---------- UC-31 drafts ----------
    def list_documents(self, actor, now=None):
        now = now or utcnow()
        return [self.document_view(document, now) for document in self._documents.find_by_clinic(self.clinic_of(actor))]

    def get_document(self, actor, document_id):
        return self.document_view(self._own_document(actor, document_id), with_chunks=True)

    def ingest_document(self, actor, data):
        clinic_id = self.clinic_of(actor)
        title, content, expires_at = self._parse_input(data)
        with self._database.transaction():
            if any(document.title.lower() == title.lower() for document in self._documents.find_by_clinic(clinic_id)):
                raise ConflictException(f"A document called '{title}' already exists. Edit it instead.")
            document = self._documents.save(KnowledgeDocument(clinic_id=clinic_id, title=title, version=1,
                                                              status=PublicationStatus.DRAFT, expires_at=expires_at))
            self._index(document, content)
            self._audit.record(actor.user_id, "KNOWLEDGE_DRAFT_CREATED", "knowledge_document", document.document_id)
        return document

    def update_draft(self, actor, document_id, data):
        title, content, expires_at = self._parse_input(data)
        with self._database.transaction():
            document = self._own_document(actor, document_id)
            if not document.is_draft():
                raise ConflictException("Unpublish the document before editing it.")
            document.title, document.expires_at = title, expires_at
            document.version += 1
            self._index(document, content)
            self._audit.record(actor.user_id, "KNOWLEDGE_DRAFT_UPDATED", "knowledge_document", document_id)
        return document

    def delete_draft(self, actor, document_id):
        with self._database.transaction():
            document = self._own_document(actor, document_id)
            if not document.is_draft():
                raise ConflictException("Only a draft can be deleted. Unpublish it first.")
            self._chunks.delete_by_document(document_id)
            self._documents.delete(document)
            self._audit.record(actor.user_id, "KNOWLEDGE_DRAFT_DELETED", "knowledge_document", document_id)

    # ---------- UC-32 publish ----------
    def publish_document(self, actor, document_id, now=None):
        with self._database.transaction():
            document = self._own_document(actor, document_id)
            document.publish(now or utcnow())
            self._audit.record(actor.user_id, "KNOWLEDGE_PUBLISHED", "knowledge_document", document_id)
        return document

    def unpublish_document(self, actor, document_id):
        with self._database.transaction():
            document = self._own_document(actor, document_id)
            document.unpublish()
            self._audit.record(actor.user_id, "KNOWLEDGE_UNPUBLISHED", "knowledge_document", document_id)
        return document

    # ---------- retrieval used by the assistant ----------
    def find_document(self, document_id):
        return self._documents.find_by_id(document_id)

    def retrieve(self, clinic_id, question, top_k=5, min_score=0.14, now=None):
        """Best chunks of the clinic's retrievable documents: [(score, chunk, document)]."""
        now = now or utcnow()
        documents = {document.document_id: document for document in self._documents.find_published(clinic_id)
                     if document.is_retrievable(now)}
        chunks = self._chunks.find_by_documents(documents.keys())
        scored = self._score_dense(question, chunks, min_score)
        if scored is None:  # hash strategy, mixed vectors or the semantic API is down: lexical scoring
            scored = self._score_lexical(question, chunks, min_score)
        scored = [(score, chunk, documents[chunk.document_id]) for score, chunk in scored]
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[:top_k]

    def _score_dense(self, question, chunks, min_score):
        """Semantic scores when every chunk was embedded by the active semantic strategy, else None."""
        if not self._embedder.semantic or not chunks:
            return None
        if any(strategy_of(chunk.embedding_ref) != self._embedder.name or chunk.embedding is None for chunk in chunks):
            return None
        try:
            query = self._embedder.embed_query(question)
        except LlmUnavailableException:
            return None
        threshold = self._dense_min_score if min_score > 0 else min_score
        scored = []
        for chunk in chunks:
            score = cosine(query, from_storage(chunk.embedding))
            if score >= threshold:
                scored.append((score, chunk))
        return scored

    def _score_lexical(self, question, chunks, min_score):
        query = self._lexical.embed(question)
        titles = {}
        scored = []
        for chunk in chunks:
            if strategy_of(chunk.embedding_ref) == HASH_STRATEGY and chunk.embedding is not None:
                vector = from_storage(chunk.embedding)
            else:  # vector of another strategy: rebuild the lexical one from the text
                if chunk.document_id not in titles:
                    document = self._documents.find_by_id(chunk.document_id)
                    titles[chunk.document_id] = document.title if document else ""
                vector = self._lexical.embed(f"{titles[chunk.document_id]}. {chunk.content}")
            if vector:
                score = cosine(query, vector)
                if score >= min_score:
                    scored.append((score, chunk))
        return scored

    def vocabulary(self, clinic_id, now=None):
        """Normalised words of the clinic's retrievable documents (titles and text), for typo correction."""
        from ..adapters.text_normalizer import normalize

        now = now or utcnow()
        documents = {document.document_id: document for document in self._documents.find_published(clinic_id)
                     if document.is_retrievable(now)}
        words = set()
        for document in documents.values():
            words.update(normalize(document.title).split())
        for chunk in self._chunks.find_by_documents(documents.keys()):
            words.update(normalize(chunk.content).split())
        return {word for word in words if len(word) >= 3 and not word.isdigit()}
