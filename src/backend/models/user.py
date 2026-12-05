from datetime import datetime
from src.backend.extensions import db

ROLES = ("PATIENT", "DOCTOR", "CLINIC_ADMIN", "SUPPORT")
STATUSES = ("ACTIVE", "SUSPENDED", "DISABLED")


class User(db.Model):
    __tablename__ = "users"

    user_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.Enum(*ROLES, name="user_role"), nullable=False)
    status = db.Column(db.Enum(*STATUSES, name="account_status"),
                       nullable=False, default="ACTIVE")
    failed_logins = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)
    email_verified_at = db.Column(db.DateTime, nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)

    # --- simple invariants (design: Appendix C) ---
    def is_locked(self, now: datetime) -> bool:
        return self.locked_until is not None and self.locked_until > now

    def is_active(self) -> bool:
        return self.status == "ACTIVE" and self.deleted_at is None

    def is_email_verified(self) -> bool:
        return self.email_verified_at is not None
