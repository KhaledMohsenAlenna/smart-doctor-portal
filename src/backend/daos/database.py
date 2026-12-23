from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool

from ..models.exceptions import ConflictException, ServiceUnavailableException

_DEPTH_KEY = "transaction_depth"


class Database:
    def __init__(self, url=None, **engine_options):
        self._engine = None
        self._scoped_session = None
        if url:
            self.configure(url, **engine_options)

    def configure(self, url, **engine_options):
        options = {"pool_pre_ping": True}
        if url.startswith("postgresql"):
            options["connect_args"] = {"options": "-c timezone=UTC"}
        elif url.startswith("sqlite"):
            # Local development and tests only; PostgreSQL stays the project database.
            options["connect_args"] = {"check_same_thread": False}
            if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
                options["poolclass"] = StaticPool
        options.update(engine_options)
        self._engine = create_engine(url, **options)
        self._scoped_session = scoped_session(
            sessionmaker(bind=self._engine, expire_on_commit=False, autoflush=True)
        )
        return self

    def init_app(self, app):
        self.configure(app.config["DATABASE_URL"])
        app.teardown_appcontext(lambda exception=None: self.remove())
        app.extensions["database"] = self
        return self

    @property
    def engine(self):
        return self._engine

    @property
    def session(self):
        if self._scoped_session is None:
            raise RuntimeError("Database is not configured.")
        return self._scoped_session()

    @contextmanager
    def transaction(self):
        session = self.session
        depth = session.info.get(_DEPTH_KEY, 0)
        session.info[_DEPTH_KEY] = depth + 1
        outermost = depth == 0
        try:
            yield
            if outermost:
                session.commit()
        except IntegrityError as error:
            if outermost:
                session.rollback()
            raise ConflictException("The change conflicts with existing data.") from error
        except DBAPIError as error:
            if outermost:
                session.rollback()
            if error.connection_invalidated:
                raise ServiceUnavailableException("The database is temporarily unavailable.") from error
            raise
        except BaseException:
            if outermost:
                session.rollback()
            raise
        finally:
            session.info[_DEPTH_KEY] = depth

    def apply_sql_script(self, sql_text):
        raw_connection = self._engine.raw_connection()
        try:
            cursor = raw_connection.cursor()
            cursor.execute(sql_text)
            cursor.close()
            raw_connection.commit()
        except Exception:
            raw_connection.rollback()
            raise
        finally:
            raw_connection.close()

    def create_tables(self):
        """Creates the tables from the models. Used for SQLite; PostgreSQL uses deployment/schema.sql."""
        from ..models import Base

        Base.metadata.create_all(self._engine)
        self._add_missing_sqlite_columns(Base.metadata)

    def _add_missing_sqlite_columns(self, metadata):
        """A dev SQLite file made by an older version lacks newer columns (create_all never alters a table).
        Adds them in place: nullable, or with a constant default. PostgreSQL uses the versioned migrations."""
        if not self.is_sqlite:
            return
        from datetime import datetime

        with self._engine.begin() as connection:
            for table in metadata.sorted_tables:
                present = {row[1] for row in connection.exec_driver_sql(f'PRAGMA table_info("{table.name}")')}
                for column in table.columns:
                    if column.name in present:
                        continue
                    kind = column.type.compile(dialect=self._engine.dialect)
                    default = column.default.arg if column.default is not None and column.default.is_scalar else None
                    if default is None and column.default is not None and not column.nullable:
                        default = datetime(1970, 1, 1) if "DATETIME" in kind.upper() else None
                    clause = ""
                    if default is not None:
                        value = getattr(default, "value", default)
                        clause = f" NOT NULL DEFAULT '{value}'" if not column.nullable else f" DEFAULT '{value}'"
                    connection.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {kind}{clause}')

    @property
    def is_sqlite(self):
        return self._engine is not None and self._engine.dialect.name == "sqlite"

    def ping(self):
        with self._engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True

    def remove(self):
        if self._scoped_session is not None:
            self._scoped_session.remove()

    def dispose(self):
        self.remove()
        if self._engine is not None:
            self._engine.dispose()
