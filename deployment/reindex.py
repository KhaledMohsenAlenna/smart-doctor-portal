"""Rebuilds every stored embedding. Run once after the tokenizer or the embedding model changes:
    python deployment/reindex.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from backend.app import load_config, load_environment  # noqa: E402
from backend.daos.database import Database  # noqa: E402
from backend.services.knowledge_governance_service import KnowledgeGovernanceService  # noqa: E402

if __name__ == "__main__":
    load_environment()
    config = load_config()
    database = Database(config["DATABASE_URL"])
    try:
        print(f"re-embedded {KnowledgeGovernanceService(database, config).reindex_all()} chunks")
    finally:
        database.dispose()
