"""PostgreSQL test mode: set TEST_POSTGRES_URL (e.g. inside docker compose) and the whole suite runs on real
PostgreSQL + pgvector instead of in-memory SQLite. The schema is rebuilt from the migrations once per session and
every test starts from empty tables."""
import os

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

PG_URL = os.environ.get("TEST_POSTGRES_URL") or None
_engine = None


def _admin_engine(url):
    admin_url = make_url(url).set(database="postgres")
    return create_engine(admin_url, isolation_level="AUTOCOMMIT")


def ensure_database(url):
    name = make_url(url).database
    engine = _admin_engine(url)
    try:
        with engine.connect() as connection:
            exists = connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).scalar()
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        engine.dispose()


def engine():
    global _engine
    if _engine is None:
        _engine = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    return _engine


def rebuild_schema():
    from backend.daos.database import Database
    from backend.migrations import migrate

    ensure_database(PG_URL)
    with engine().connect() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    database = Database(PG_URL)
    try:
        migrate(database)
    finally:
        database.dispose()


def truncate_all():
    with engine().connect() as connection:
        tables = connection.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'schema_migrations'"
        )).scalars().all()
        # DELETE, not TRUNCATE: TRUNCATE fsyncs every relation (~10 s per test on Docker Desktop volumes).
        # Replica mode skips triggers for this session only: the append-only audit trigger and the FK checks.
        connection.execute(text("SET session_replication_role = replica"))
        for name in tables:
            connection.execute(text(f'DELETE FROM "{name}"'))
        connection.execute(text("SET session_replication_role = DEFAULT"))
        # ids restart at 1 like a fresh database (setval is cheap; ALTER SEQUENCE RESTART rewrites the relation)
        # pg_sequences, not information_schema.sequences: the latter hides the sequences of identity columns
        for (sequence,) in connection.execute(text(
                "SELECT quote_ident(schemaname) || '.' || quote_ident(sequencename) "
                "FROM pg_sequences WHERE schemaname = 'public'")):
            connection.execute(text("SELECT setval(:s, 1, false)"), {"s": sequence})
