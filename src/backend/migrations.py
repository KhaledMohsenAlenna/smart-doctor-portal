"""Versioned PostgreSQL schema migrations.

Version 0001 is deployment/schema.sql (idempotent: every statement uses IF NOT EXISTS / OR REPLACE, so it is safe on
a database that docker's initdb or an older seed already created). Later versions are deployment/migrations/NNNN_*.sql
and run once each, in name order, inside one transaction per file together with their schema_migrations row.
A PostgreSQL advisory lock serialises concurrent runners (several app containers starting at once).
SQLite (local dev and fast tests) builds its tables from the models instead.
"""
import logging
from pathlib import Path

from sqlalchemy import text

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BASELINE = PROJECT_ROOT / "deployment" / "schema.sql"
MIGRATIONS_DIR = PROJECT_ROOT / "deployment" / "migrations"
ADVISORY_LOCK_ID = 74_210_903  # any constant unique to this application

logger = logging.getLogger(__name__)


def migration_files():
    files = [("0001_baseline", BASELINE)]
    if MIGRATIONS_DIR.is_dir():
        files += [(path.stem, path) for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))]
    return files


def applied_versions(connection):
    connection.execute(text("CREATE TABLE IF NOT EXISTS schema_migrations ("
                            "version VARCHAR(120) PRIMARY KEY, "
                            "applied_at TIMESTAMP NOT NULL DEFAULT (NOW() AT TIME ZONE 'UTC'))"))
    return set(connection.execute(text("SELECT version FROM schema_migrations")).scalars())


def migrate(database):
    """Applies every pending migration. Returns the versions applied by this call."""
    if database.is_sqlite:
        database.create_tables()
        return []
    applied_now = []
    with database.engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:id)"), {"id": ADVISORY_LOCK_ID})
        try:
            done = applied_versions(connection)
            connection.commit()
            for version, path in migration_files():
                if version in done:
                    continue
                raw = connection.connection  # one DBAPI transaction for the script and its version row
                cursor = raw.cursor()
                try:
                    cursor.execute(path.read_text(encoding="utf-8"))
                    cursor.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
                    raw.commit()
                except Exception:
                    raw.rollback()
                    logger.exception("migration_failed version=%s", version)
                    raise
                finally:
                    cursor.close()
                applied_now.append(version)
                logger.info("migration_applied version=%s", version)
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": ADVISORY_LOCK_ID})
            connection.commit()
    return applied_now
