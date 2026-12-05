from src.backend.extensions import db

SLOT_STATUSES = ("OPEN", "BOOKED", "BLOCKED")


class AvailabilitySlot(db.Model):
    __tablename__ = "availability_slots"
    __table_args__ = (db.UniqueConstraint("doctor_id", "starts_at",
                                          name="uq_slot_doctor_start"),)

    slot_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    doctor_id = db.Column(db.Integer, db.ForeignKey("doctors.doctor_id"), nullable=False)
    starts_at = db.Column(db.DateTime, nullable=False)   # UTC
    ends_at = db.Column(db.DateTime, nullable=False)     # UTC
    status = db.Column(db.Enum(*SLOT_STATUSES, name="slot_status"), nullable=False)
    version = db.Column(db.Integer, nullable=False, default=0)

    def is_open(self) -> bool:
        return self.status == "OPEN"
