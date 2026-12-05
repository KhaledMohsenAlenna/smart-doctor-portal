from src.backend.extensions import db


class Specialty(db.Model):
    __tablename__ = "specialties"

    specialty_id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
