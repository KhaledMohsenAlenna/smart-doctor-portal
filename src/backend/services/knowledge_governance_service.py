import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from ..adapters.vector_index_adapter import VectorIndexAdapter, build_embedder, split_sentences
from ..daos.knowledge_chunk_dao import KnowledgeChunkDAO
from ..daos.knowledge_document_dao import KnowledgeDocumentDAO
from ..models.base import utcnow
from ..models.enums import PublicationStatus, Role
from ..models.exceptions import ForbiddenException, InvalidStateException, NotFoundException, ValidationException
from ..models.knowledge import KnowledgeDocument
from .audit_service import AuditAction, AuditService, ResourceType

TITLE_MAX_LENGTH = 200
CONTENT_MAX_LENGTH = 100_000
PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
MIN_STANDALONE_CHARS = 60


def parse_utc_datetime(value, field_name):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if len(text) == 10:
            text = f"{text}T23:59:59"
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as error:
            raise ValidationException(f"{field_name} must be an ISO-8601 date.", {field_name: "Invalid date."}) from error
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def format_utc(value):
    return value.replace(microsecond=0).isoformat() + "Z" if value is not None else None


def chunk_text(text, max_chars=500):
    normalized = (text or "").replace("\r\n", "\n").strip()
    if not normalized:
        return []
    pieces = []
    for paragraph in PARAGRAPH_SPLIT.split(normalized):
        paragraph = " ".join(paragraph.split())
        if not paragraph:
            continue
        if len(paragraph) <= max_chars:
            pieces.append(paragraph)
            continue
        current = ""
        for sentence in split_sentences(paragraph):
            while len(sentence) > max_chars:
                cut = sentence.rfind(" ", 0, max_chars)
                cut = cut if cut > max_chars // 2 else max_chars
                if current:
                    pieces.append(current)
                    current = ""
                pieces.append(sentence[:cut].strip())
                sentence = sentence[cut:].strip()
            candidate = f"{current} {sentence}".strip()
            if len(candidate) <= max_chars:
                current = candidate
            else:
                pieces.append(current)
                current = sentence
        if current:
            pieces.append(current)
    merged = []
    carry = ""
    for piece in pieces:
        combined = f"{carry}\n{piece}" if carry else piece
        if len(combined) < MIN_STANDALONE_CHARS:
            carry = combined
            continue
        if len(combined) <= max_chars:
            merged.append(combined)
        else:
            if carry:
                merged.append(carry)
            merged.append(piece)
        carry = ""
    if carry:
        if merged and len(merged[-1]) + len(carry) + 1 <= max_chars:
            merged[-1] = f"{merged[-1]}\n{carry}"
        else:
            merged.append(carry)
    return [chunk for chunk in merged if chunk]


@dataclass(frozen=True)
class KnowledgeDocumentInput:
    title: str
    content: str
    expires_at: Optional[datetime] = None

    @classmethod
    def from_mapping(cls, data):
        if not hasattr(data, "get"):
            raise ValidationException("The request body must be an object.")
        title = data.get("title")
        content = data.get("content")
        errors = {}
        if not isinstance(title, str) or not title.strip():
            errors["title"] = "Title is required."
        elif len(title.strip()) > TITLE_MAX_LENGTH:
            errors["title"] = f"Title must be at most {TITLE_MAX_LENGTH} characters."
        if not isinstance(content, str) or not content.strip():
            errors["content"] = "Content is required."
        elif len(content) > CONTENT_MAX_LENGTH:
            errors["content"] = f"Content must be at most {CONTENT_MAX_LENGTH} characters."
        if errors:
            raise ValidationException("The document is not valid.", errors)
        return cls(" ".join(title.split()), content.strip(), parse_utc_datetime(data.get("expires_at"), "expires_at"))


@dataclass(frozen=True)
class KnowledgeDocumentView:
    document_id: int
    title: str
    version: int
    status: str
    published_at: Optional[datetime]
    expires_at: Optional[datetime]
    chunk_count: int
    is_expired: bool

    @property
    def label(self):
        return f"{self.title} v{self.version}"

    @property
    def is_published(self):
        return self.status == PublicationStatus.PUBLISHED.value

    @property
    def can_publish(self):
        return self.status == PublicationStatus.DRAFT.value and not self.is_expired

    def to_dict(self):
        return {
            "document_id": self.document_id,
            "title": self.title,
            "version": self.version,
            "label": self.label,
            "status": self.status,
            "published_at": format_utc(self.published_at),
            "expires_at": format_utc(self.expires_at),
            "chunk_count": self.chunk_count,
            "is_expired": self.is_expired,
        }


class KnowledgeGovernanceService:
    def __init__(self, database, document_dao, chunk_dao, vector_index, audit_service, now=utcnow,
                 chunk_max_chars=500):
        self._database = database
        self._documents = document_dao
        self._chunks = chunk_dao
        self._vector_index = vector_index
        self._audit = audit_service
        self._now = now
        self._chunk_max_chars = chunk_max_chars

    @classmethod
    def build(cls, database, config, request_id_provider):
        chunk_dao = KnowledgeChunkDAO(database)
        vector_index = VectorIndexAdapter(
            chunk_dao,
            build_embedder(
                config["EMBEDDING_BACKEND"],
                config["EMBEDDING_MODEL"],
                api_key=config.get("GEMINI_API_KEY"),
                timeout_seconds=config.get("LLM_TIMEOUT_SECONDS", 20),
            ),
            default_top_k=config["RAG_TOP_K"],
        )
        return cls(
            database,
            KnowledgeDocumentDAO(database),
            chunk_dao,
            vector_index,
            AuditService.build(database, request_id_provider),
            chunk_max_chars=config["RAG_CHUNK_MAX_CHARS"],
        )

    def list_documents(self, admin):
        self._ensure_admin(admin)
        now = self._now()
        documents = self._documents.find_by_clinic(admin.clinic_id)
        counts = self._chunks.count_by_documents([document.document_id for document in documents])
        return [self._to_view(document, counts.get(document.document_id, 0), now) for document in documents]

    def ingest_document(self, admin, dto):
        self._ensure_admin(admin)
        data = dto if isinstance(dto, KnowledgeDocumentInput) else KnowledgeDocumentInput.from_mapping(dto)
        if data.expires_at is not None and data.expires_at <= self._now():
            raise ValidationException("The expiry date must be in the future.", {"expires_at": "Past date."})
        chunks = chunk_text(data.content, self._chunk_max_chars)
        if not chunks:
            raise ValidationException("The document has no usable text.", {"content": "Empty."})
        with self._database.transaction():
            document = KnowledgeDocument(
                clinic_id=admin.clinic_id,
                title=data.title,
                version=self._documents.find_latest_version(admin.clinic_id, data.title) + 1,
                status=PublicationStatus.DRAFT,
                expires_at=data.expires_at,
            )
            self._documents.save(document)
            self._chunks.replace_chunks(document.document_id, chunks)
            self._audit.record(
                admin.user_id, AuditAction.DOCUMENT_INGESTED, ResourceType.KNOWLEDGE_DOCUMENT, document.document_id
            )
        return self._to_view(document, len(chunks), self._now())

    def get_document(self, admin, document_id):
        self._ensure_admin(admin)
        with self._denials_audited(admin, document_id):
            document = self._load_for_admin(admin, document_id, lock=False)
        chunks = self._chunks.find_by_document(document.document_id)
        return self._to_view(document, len(chunks), self._now()), "\n\n".join(chunk.content for chunk in chunks)

    def update_draft(self, admin, document_id, dto):
        self._ensure_admin(admin)
        data = dto if isinstance(dto, KnowledgeDocumentInput) else KnowledgeDocumentInput.from_mapping(dto)
        now = self._now()
        if data.expires_at is not None and data.expires_at <= now:
            raise ValidationException("The expiry date must be in the future.", {"expires_at": "Past date."})
        chunks = chunk_text(data.content, self._chunk_max_chars)
        if not chunks:
            raise ValidationException("The document has no usable text.", {"content": "Empty."})
        with self._denials_audited(admin, document_id), self._database.transaction():
            document = self._load_for_admin(admin, document_id, lock=True)
            if not document.is_draft():
                raise InvalidStateException("Only DRAFT documents can be edited. Unpublish it first.")
            if data.title.lower() != document.title.lower():
                raise ValidationException("The title of an existing version cannot change. Upload a new document.",
                                          {"title": "Title cannot change."})
            document.expires_at = data.expires_at
            self._documents.update(document)
            self._chunks.replace_chunks(document.document_id, chunks)
            self._audit.record(admin.user_id, AuditAction.DOCUMENT_UPDATED, ResourceType.KNOWLEDGE_DOCUMENT,
                               document.document_id)
        return self._to_view(document, len(chunks), now)

    def unpublish(self, admin, document_id):
        self._ensure_admin(admin)
        now = self._now()
        with self._denials_audited(admin, document_id), self._database.transaction():
            document = self._load_for_admin(admin, document_id, lock=True)
            if not document.is_published():
                raise InvalidStateException("Only a PUBLISHED document can be unpublished.")
            self._vector_index.delete_document(document.document_id)
            document.unpublish()
            self._documents.update(document)
            self._audit.record(admin.user_id, AuditAction.DOCUMENT_UNPUBLISHED, ResourceType.KNOWLEDGE_DOCUMENT,
                               document.document_id)
        count = self._chunks.count_by_documents([document.document_id]).get(document.document_id, 0)
        return self._to_view(document, count, now)

    def _load_for_admin(self, admin, document_id, lock):
        document = self._documents.find_for_update(document_id) if lock else self._documents.find_by_id(document_id)
        if document is None:
            raise NotFoundException("Knowledge document not found.")
        if document.clinic_id != admin.clinic_id:
            raise ForbiddenException("This document belongs to another clinic.")
        return document

    def publish_document(self, admin, document_id):
        self._ensure_admin(admin)
        now = self._now()
        with self._denials_audited(admin, document_id), self._database.transaction():
            document = self._load_for_admin(admin, document_id, lock=True)
            if not document.is_draft():
                raise InvalidStateException("Only a DRAFT document can be published.")
            if document.is_expired(now):
                raise InvalidStateException("An expired document cannot be published.")
            chunks = self._chunks.find_by_document(document.document_id)
            if not chunks:
                raise InvalidStateException("The document has no content to publish.")
            for previous in self._documents.find_published_siblings(
                document.clinic_id, document.title, document.document_id
            ):
                self._vector_index.delete_document(previous.document_id)
                previous.unpublish()
                self._documents.update(previous)
                self._audit.record(
                    admin.user_id, AuditAction.DOCUMENT_UNPUBLISHED, ResourceType.KNOWLEDGE_DOCUMENT,
                    previous.document_id,
                )
            self._vector_index.upsert(
                chunks, document.document_id, document.version, title=document.title, clinic_id=document.clinic_id
            )
            document.publish(now)
            self._documents.set_published(document.document_id, now)
            self._audit.record(
                admin.user_id, AuditAction.DOCUMENT_PUBLISHED, ResourceType.KNOWLEDGE_DOCUMENT, document.document_id
            )
        return self._to_view(document, len(chunks), now)

    def reindex_published(self, admin=None, force=False):
        """Re-embed PUBLISHED documents whose chunks do not match the active embedding backend."""
        if admin is not None:
            self._ensure_admin(admin)
        suffix = getattr(self._vector_index, "expected_ref_suffix", None)
        if force or not suffix:
            documents = [d for d in self._documents.find_by_clinic(admin.clinic_id) if d.is_published()] if admin is not None else []
        else:
            documents = self._chunks.find_published_needing_reindex(suffix)
            if admin is not None:
                documents = [document for document in documents if document.clinic_id == admin.clinic_id]
        reindexed = 0
        for document in documents:
            with self._database.transaction():
                chunks = self._chunks.find_by_document(document.document_id)
                if not chunks:
                    continue
                self._vector_index.upsert(
                    chunks, document.document_id, document.version, title=document.title,
                    clinic_id=document.clinic_id,
                )
                if admin is not None:
                    self._audit.record(admin.user_id, AuditAction.DOCUMENT_REINDEXED,
                                       ResourceType.KNOWLEDGE_DOCUMENT, document.document_id)
            reindexed += 1
        return reindexed

    def _ensure_admin(self, actor):
        if actor is None:
            raise ForbiddenException("Only clinic administrators can manage knowledge documents.")
        if actor.role != Role.CLINIC_ADMIN or actor.clinic_id is None:
            self._audit.record_now(actor.user_id, AuditAction.KNOWLEDGE_WRITE_DENIED, ResourceType.KNOWLEDGE_DOCUMENT)
            raise ForbiddenException("Only clinic administrators can manage knowledge documents.")

    @contextmanager
    def _denials_audited(self, actor, document_id):
        try:
            yield
        except ForbiddenException:
            self._audit.record_now(
                actor.user_id, AuditAction.KNOWLEDGE_WRITE_DENIED, ResourceType.KNOWLEDGE_DOCUMENT, document_id
            )
            raise

    @staticmethod
    def _to_view(document, chunk_count, now):
        return KnowledgeDocumentView(
            document_id=document.document_id,
            title=document.title,
            version=document.version,
            status=document.status.value,
            published_at=document.published_at,
            expires_at=document.expires_at,
            chunk_count=chunk_count,
            is_expired=document.is_expired(now),
        )
