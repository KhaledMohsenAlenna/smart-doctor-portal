"""Typo-tolerant, noisy-speech-tolerant reading of a question before retrieval and intent routing.

1. normalize: Arabic letter variants (hamza, alef, taa marbuta, alef maqsura), tashkeel, digits, spaces, punctuation
2. correct:   shorthand ("appt", "dr") and fuzzy matching against the clinic's own words (published documents, doctor
              names, specialties) plus the AR/EN concept table. A word with two equally close, different candidates is
              left as typed and reported as ambiguous.
3. intent:    book / cancel / reschedule / find_doctor, used only to SUGGEST a page; nothing is ever written here.

Honesty: callers mark the answer low-confidence when a word was ambiguous, or when only the corrected question found
supporting documents (the answer then rests on our guess of what was meant).
"""
from dataclasses import dataclass, field

from ..adapters.text_normalizer import correct, normalize, tokens
from ..daos.doctor_dao import DoctorDAO
from ..daos.specialty_dao import SpecialtyDAO


@dataclass
class Understanding:
    original: str
    query: str                       # what retrieval uses (corrected, normalised)
    corrections: list = field(default_factory=list)
    ambiguous: list = field(default_factory=list)
    intent: str = None
    doctor_name: str = None

    @property
    def changed(self):
        return bool(self.corrections)

    @property
    def interpreted_as(self):
        return self.query if self.changed else None


def domain_vocabulary(database, clinic_id):
    """Doctor names of the clinic and every specialty name, normalised."""
    words, doctors = set(), {}
    for doctor in DoctorDAO(database).find_by_clinic(clinic_id):
        name = normalize(doctor.full_name)
        doctors[name] = doctor.full_name
        words.update(part for part in name.split() if len(part) >= 3)
    for specialty in SpecialtyDAO(database).find_all():
        words.update(normalize(specialty.name).split())
    return words, doctors


def detect_intent(query):
    concepts = set(tokens(query))
    if "cancel" in concepts:
        return "cancel"
    if "reschedule" in concepts:
        return "reschedule"
    if "book" in concepts:
        return "book"
    return None


def understand(question, vocabulary=(), doctors=None):
    query, corrections, ambiguous = correct(question, vocabulary)
    doctor_name = None
    for name, display in (doctors or {}).items():
        parts = [part for part in name.split() if len(part) >= 4 and part not in ("doctor", "dr", "دكتور", "دكتوره")]
        if parts and any(part in query.split() for part in parts):
            doctor_name = display
            break
    intent = detect_intent(query) or ("find_doctor" if doctor_name else None)
    return Understanding(original=question, query=query, corrections=corrections, ambiguous=ambiguous,
                         intent=intent, doctor_name=doctor_name)


# ---------- admin / write requests ----------
# The assistant never writes. Requests to add, change or remove catalog items are answered with directions to the
# clinic admin pages, where RBAC (clinic admins only) and the two-step confirmation gate apply.
import re as _re

_ADMIN_VERBS_EN = (r"add|adding|create|creating|onboard|hire|remove|removing|delete|deleting|deactivate|deactivating|"
                   r"disable|disabling|activate|reactivate|edit|editing|update|updating|modify|rename|assign|publish|"
                   r"unpublish|set ?up")
_ADMIN_OBJECTS_EN = (r"doctors?|dr|physicians?|specialt(?:y|ies)|departments?|clinics?|branch(?:es)?|shifts?|"
                     r"working hours|slots?|knowledge(?: base)?|documents?|faqs?|polic(?:y|ies)|staff|admins?")
_FILLER_EN = r"(?:a|an|the|new|another|this|that|some|one|more|(?!my\b|our appointment\b)\w+)"
_ADMIN_EN = _re.compile(rf"\b(?:{_ADMIN_VERBS_EN})\b(?:\s+{_FILLER_EN}){{0,2}}?\s+(?:{_ADMIN_OBJECTS_EN})\b")

# normalised Arabic (ة->ه, أ/إ->ا). "سجل" and "غير" are left out: "اسجل عند دكتور" books, "اغير الدكتور" reschedules.
_ADMIN_VERBS_AR = r"ضيف|اضيف|اضف|نضيف|يضيف|اضافه|ازود|زود|امسح|مسح|احذف|حذف|اشيل|شيل|عدل|اعدل|تعديل|انشئ|انشاء|فعل|تفعيل|اوقف|ايقاف|وقف"
_ADMIN_OBJECTS_AR = r"(?:ال)?(?:دكتور|دكتوره|طبيب|اطباء|دكاتره|تخصص|تخصصات|عياده|عيادات|قسم|اقسام|فرع|شيفت|شيفتات|مستند|مستندات|سياسه|موظف|ادمن)"
_ADMIN_AR = _re.compile(rf"(?:^|\s)(?:{_ADMIN_VERBS_AR})(?:\s+\S+)?\s+{_ADMIN_OBJECTS_AR}(?:\s|$)")

ADMIN_REDIRECT = (
    "I can't add, change or remove doctors, specialties, clinics, schedules or clinic documents. A clinic admin does "
    "this in the admin pages: Clinics & doctors to add them, Operations to deactivate them, and Knowledge base for "
    "documents. Every change opens a review page and is saved only after the admin confirms it. If you need this done, "
    "press the Talk to a staff member button.",
    "مقدرش أضيف أو أعدل أو أمسح دكاترة أو تخصصات أو عيادات أو مواعيد عمل أو مستندات العيادة. ده بيعمله مسؤول "
    "العيادة من صفحات الإدارة: «العيادات والأطباء» للإضافة، و«العمليات» لإيقاف التفعيل، و«قاعدة المعرفة» للمستندات. "
    "كل تغيير بيفتح صفحة مراجعة ومبيتحفظش غير بعد ما المسؤول يأكده. لو محتاج ده، اضغط زر «تحدث مع أحد الموظفين» "
    "(Talk to a staff member).",
)


def is_admin_request(*texts):
    """True when a text asks to add / change / remove a catalog, schedule or document item."""
    for text in texts:
        normalised = normalize(text)
        if _ADMIN_EN.search(normalised) or _ADMIN_AR.search(normalised):
            return True
    return False


def admin_redirect_reply(question):
    from ..adapters.text_normalizer import is_arabic

    return ADMIN_REDIRECT[1 if is_arabic(question) else 0]
