from sqlalchemy import delete, select

from ..models import KnowledgeChunk, KnowledgeDocument, PublicationStatus
from .base_dao import BaseDAO


class KnowledgeDocumentDAO(BaseDAO):
    model = KnowledgeDocument

    def __init__(self, database):
        super().__init__(database)

    def find_by_clinic(self, clinic_id):
        statement = (select(KnowledgeDocument).where(KnowledgeDocument.clinic_id == clinic_id)
                     .order_by(KnowledgeDocument.title))
        return list(self.session.execute(statement).scalars().all())

    def find_published(self, clinic_id):
        statement = select(KnowledgeDocument).where(KnowledgeDocument.clinic_id == clinic_id,
                                                    KnowledgeDocument.status == PublicationStatus.PUBLISHED)
        return list(self.session.execute(statement).scalars().all())

    def delete(self, document):
        self.session.delete(document)
        self.session.flush()

    def find_expired_published(self, now):
        statement = select(KnowledgeDocument).where(KnowledgeDocument.status == PublicationStatus.PUBLISHED,
                                                    KnowledgeDocument.expires_at.is_not(None),
                                                    KnowledgeDocument.expires_at <= now)
        return list(self.session.execute(statement).scalars().all())


class KnowledgeChunkDAO(BaseDAO):
    model = KnowledgeChunk

    def __init__(self, database):
        super().__init__(database)

    def find_by_document(self, document_id):
        statement = (select(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id)
                     .order_by(KnowledgeChunk.chunk_index))
        return list(self.session.execute(statement).scalars().all())

    def find_by_documents(self, document_ids):
        if not document_ids:
            return []
        statement = select(KnowledgeChunk).where(KnowledgeChunk.document_id.in_(list(document_ids)))
        return list(self.session.execute(statement).scalars().all())

    def delete_by_document(self, document_id):
        self.session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id))
        self.session.flush()

