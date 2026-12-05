from datetime import datetime
from src.backend.extensions import db

TOKEN_TYPES = ("VERIFY_EMAIL", "RESET_PASSWORD")


class AuthToken(db.Model):
    """Table `auth_tokens`: one-time tokens (SHA-256 hash only, never plain text)."""
    __tablename__ = "auth_tokens"

    token_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id"), nullable=False)
    type = db.Column(db.Enum(*TOKEN_TYPES, name="token_type"), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at <= now

    def mark_used(self, now: datetime) -> None:
        self.used_at = now
