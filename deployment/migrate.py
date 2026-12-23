"""Applies pending schema migrations to DATABASE_URL:
    python deployment/migrate.py
"""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from backend.app import load_config, load_environment  # noqa: E402
from backend.daos.database import Database  # noqa: E402
from backend.migrations import migrate  # noqa: E402

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    load_environment()
    database = Database(load_config()["DATABASE_URL"])
    try:
        applied = migrate(database)
        print(f"migrations applied: {', '.join(applied) if applied else 'none (up to date)'}")
    finally:
        database.dispose()
