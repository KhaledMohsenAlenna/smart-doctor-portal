"""Personal welcome line for the AI workspaces (/dashboard, /doctor/copilot, /admin/copilot).

The name always comes from the signed-in user's own record: the patient's or doctor's full name; clinic admins have
no name column, so the part of their email before "@" is used. Nothing is stored. The page shows the line once per
visit; voice.js keeps a sessionStorage flag per user and role so a refresh or AJAX call does not repeat it.
"""
import re

from ..daos.doctor_dao import DoctorDAO
from ..daos.patient_dao import PatientDAO
from ..daos.user_dao import UserDAO
from ..models import Role

HONORIFICS = {"dr", "dr.", "doctor", "prof", "prof.", "د", "د.", "دكتور", "دكتورة", "الدكتور", "الدكتورة"}
TEMPLATES = {
    ("en", False): "Welcome, {name}. How can I help you today?",
    ("en", True): "Welcome, Dr. {name}. How can I help you today?",
    ("ar", False): "أهلاً يا {name}، أقدر أساعدك إزاي النهاردة؟",
    ("ar", True): "أهلاً يا دكتور {name}، أقدر أساعدك إزاي النهاردة؟",
}
GENERIC = {"en": "Welcome. How can I help you today?", "ar": "أهلاً بيك، أقدر أساعدك إزاي النهاردة؟"}


def first_name(full_name):
    """First word of a full name, without a title such as "Dr."."""
    words = [word for word in (full_name or "").split() if word.lower() not in HONORIFICS]
    return words[0] if words else None


def name_from_email(email):
    local = (email or "").split("@")[0]
    parts = [part for part in re.split(r"[._\-+\d]+", local) if part]
    return parts[0].capitalize() if parts else None


def welcome(database, actor, language="en"):
    """{"text", "name", "key"} for the signed-in actor, or None when nobody is signed in."""
    if actor is None:
        return None
    language = language if language in ("en", "ar") else "en"
    name = None
    if actor.role == Role.PATIENT:
        patient = PatientDAO(database).find_by_user_id(actor.user_id)
        name = first_name(patient.full_name) if patient else None
    elif actor.role == Role.DOCTOR:
        doctor = DoctorDAO(database).find_by_user_id(actor.user_id)
        name = first_name(doctor.full_name) if doctor else None
    if name is None:
        user = UserDAO(database).find_by_id(actor.user_id)
        name = name_from_email(user.email) if user else None
    doctor = actor.role == Role.DOCTOR
    text = TEMPLATES[(language, doctor)].format(name=name) if name else GENERIC[language]
    return {"text": text, "name": name, "key": f"{actor.user_id}:{actor.role.value}"}
