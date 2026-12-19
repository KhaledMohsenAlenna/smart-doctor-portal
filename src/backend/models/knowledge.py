from datetime import datetime
from typing import Optional

from sqlalchemy import ForeignKey, Integer, String, Text

try:
    from pgvector.sqlalchemy import Vector
except ImportError:  # local SQLite run without pgvector installed: store the vector as text
    Vector = None
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, enum_column_type
from .enums import PublicationStatus
from .exceptions import InvalidStateException

EMBEDDING_DIMENSIONS = 384
# PostgreSQL stores a pgvector value, SQLite stores JSON text (see adapters/embedding.to_storage). The choice follows
# the database in use, not whether the pgvector package happens to be installed.
EMBEDDING_TYPE = Vector(EMBEDDING_DIMENSIONS).with_variant(Text(), "sqlite") if Vector else Text()


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"

    document_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    clinic_id: Mapped[int] = mapped_column(ForeignKey("clinics.clinic_id"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[PublicationStatus] = mapped_column(
        enum_column_type(PublicationStatus), nullable=False, default=PublicationStatus.DRAFT
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)

    def is_draft(self):
        return self.status == PublicationStatus.DRAFT

    def is_published(self):
        return self.status == PublicationStatus.PUBLISHED

    def is_expired(self, now):
        return self.expires_at is not None and self.expires_at <= now

    def is_retrievable(self, now):
        return self.is_published() and not self.is_expired(now)

    def publish(self, now):
        if not self.is_draft():
            raise InvalidStateException("Only a DRAFT document can be published.")
        if self.is_expired(now):
            raise InvalidStateException("An expired document cannot be published.")
        self.status = PublicationStatus.PUBLISHED
        self.published_at = now

    def unpublish(self):
        if not self.is_published():
            raise InvalidStateException("Only a PUBLISHED document can be unpublished.")
        self.status = PublicationStatus.DRAFT
        self.published_at = None

    def citation_label(self):
        return f"{self.title} v{self.version}"


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    chunk_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("knowledge_documents.document_id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding_ref: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    embedding = mapped_column(EMBEDDING_TYPE, nullable=True)

    @staticmethod
    def build_embedding_ref(document_id, version, chunk_index):
        return f"doc:{document_id}:v{version}:chunk:{chunk_index}"

    def is_indexed(self):
        return self.embedding_ref is not None
