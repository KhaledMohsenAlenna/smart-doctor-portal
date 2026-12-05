"""Generic DAO base (design: save / find_by_id / update / soft_delete).
TEMPORARY: the team's shared BaseDAO is owned by Khaled Mohsen (Day 0). When it
lands, make the DAOs below inherit from it and delete this file; method names
used here are the ones listed in the design doc (Appendix D).
All SQLAlchemy usage in the project lives inside DAO classes (and this module).
"""
from contextlib import contextmanager
from datetime import datetime
from src.backend.extensions import db


@contextmanager
def transaction():
    """Unit of work owned by a Service: commit on success, rollback on error."""
    try:
        yield
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


class BaseDAO:
    model = None

    def save(self, entity):
        db.session.add(entity)
        db.session.flush()
        return entity

    def find_by_id(self, entity_id):
        return db.session.get(self.model, entity_id)

    def update(self, entity):
        db.session.add(entity)
        db.session.flush()
        return entity

    def soft_delete(self, entity_id):
        entity = self.find_by_id(entity_id)
        if entity is not None and hasattr(entity, "deleted_at"):
            entity.deleted_at = datetime.utcnow()
            db.session.flush()
        return entity
