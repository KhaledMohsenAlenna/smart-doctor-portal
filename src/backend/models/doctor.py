from src.backend.extensions import db


class Doctor(db.Model):
    __tablename__ = "doctors"

    doctor_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.user_id"),
                        unique=True, nullable=False)
    specialty_id = db.Column(db.Integer, db.ForeignKey("specialties.specialty_id"),
                             nullable=False)
    clinic_id = db.Column(db.Integer, db.ForeignKey("clinics.clinic_id"),
                          nullable=False)
    full_name = db.Column(db.String(120), nullable=False)
    bio = db.Column(db.Text, nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    def is_discoverable(self) -> bool:
        return bool(self.is_active)
