from sqlalchemy import select

from ..models.base import utcnow
from ..models.exceptions import NotFoundException, ValidationException


class BaseDAO:
    model = None

    def __init__(self, database, model=None):
        self._database = database
        if model is not None:
            self.model = model
        if self.model is None:
            raise ValueError("A DAO needs a mapped model.")

    @property
    def session(self):
        return self._database.session

    def _supports_soft_delete(self):
        return hasattr(self.model, "deleted_at")

    def _primary_key_column(self):
        return self.model.__mapper__.primary_key[0]

    def _active_filter(self, statement):
        if self._supports_soft_delete():
            return statement.where(self.model.deleted_at.is_(None))
        return statement

    def save(self, entity):
        self.session.add(entity)
        self.session.flush()
        return entity

    def find_by_id(self, entity_id):
        if entity_id is None:
            return None
        statement = self._active_filter(
            select(self.model).where(self._primary_key_column() == entity_id)
        )
        return self.session.execute(statement).unique().scalar_one_or_none()

    def find_by_id_for_update(self, entity_id):
        statement = self._active_filter(
            select(self.model).where(self._primary_key_column() == entity_id)
        ).with_for_update(of=self.model).execution_options(populate_existing=True)  # never trust a cached copy
        return self.session.execute(statement).unique().scalar_one_or_none()

    def find_one_by(self, **criteria):
        statement = self._active_filter(select(self.model).filter_by(**criteria)).limit(1)
        return self.session.execute(statement).unique().scalar_one_or_none()

    def find_all_by(self, **criteria):
        statement = self._active_filter(select(self.model).filter_by(**criteria))
        return list(self.session.execute(statement).unique().scalars().all())

    def update(self, entity):
        merged = self.session.merge(entity)
        self.session.flush()
        return merged

    def soft_delete(self, entity_id):
        if not self._supports_soft_delete():
            raise ValidationException(f"{self.model.__tablename__} does not support soft delete.")
        entity = self.find_by_id(entity_id)
        if entity is None:
            raise NotFoundException()
        entity.deleted_at = utcnow()
        self.session.flush()
        return entity
