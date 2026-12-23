"""AssistantTools: role-scoped database reads and action proposals for the clinic assistant.

route(actor, question) returns a tool result, or None when the question is not about the database (then the
assistant answers from the approved documents with citations, as before). Arabic (ar-EG) and English, typo-tolerant.

  Patient  reads: doctors by specialty or name (Arabic synonyms such as «بطنه», «جلديه», «قلب»), real free slots,
                  own upcoming appointments.  proposals: book, reschedule, cancel.
  Doctor   reads: own day schedule, own upcoming patients.  proposals: close/reopen own slot, reschedule request.
  Admin    reads: clinic KPIs, open support tickets, doctors and specialties.  proposals: add specialty, add doctor,
                  change a doctor's specialty, deactivate a doctor (with appointment warnings), reply to a ticket.

Nothing here writes. A proposal is a button that POSTs to a confirmation endpoint (assistant_actions_controller or
an existing Phase 5 page). That endpoint re-checks the role (403 otherwise) and the record scope, shows the exact
summary (doctor, date, time, patient), and writes and audits only after the user confirms (ConfirmationGate).
A write asked for by the wrong role gets a refusal naming the role that can do it.

Result: {"tool", "intent", "text", "rows", "actions": [{"label", "url", "fields", "danger", "method"}], "write"}.
An action with "method": "get" is a plain link to a page; every other action is a POST to the confirmation gate.
Paths are plain strings so the router also works outside a request (tests, services).
"""
import difflib
import re
from datetime import date, time, timedelta

from ..adapters.text_normalizer import SHORTHAND, is_arabic, normalize
from ..daos.appointment_dao import AppointmentDAO
from ..daos.doctor_dao import DoctorDAO
from ..daos.slot_dao import SlotDAO
from ..daos.specialty_dao import SpecialtyDAO
from ..models import AppointmentStatus, Role, utcnow
from ..models.base import to_local
from ..models.exceptions import DomainException
from . import arabic_display as ar
from .booking_service import BookingService
from .query_understanding import is_admin_request

MAX_ROWS = 6
MAX_ACTIONS = 6
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

# canonical English specialty -> spellings patients use (normalized: ة->ه, أ->ا, no "ال")
SPECIALTY_SYNONYMS = {
    "Internal Medicine": "internal internist internists باطنه باطنيه بطنه بطن باطني",
    "Cardiology": "cardiology cardiologist cardiologists cardio heart قلب قلبيه",
    "Dermatology": "dermatology dermatologist dermatologists derma skin جلديه جلد جلدي",
    "Pediatrics": "pediatrics paediatrics pediatrician pediatricians paediatrician children kids اطفال طفل",
    "Orthopedics": "orthopedics orthopaedics orthopedic orthopedist bones bone عظام",
    "Dentistry": "dentistry dentist dentists dental teeth اسنان سنان",
    "Ophthalmology": "ophthalmology ophthalmologist eyes eye عيون رمد",
    "ENT": "ent otolaryngology otolaryngologist انف اذن",
    "Obstetrics and Gynecology": "gynecology gynaecology gynecologist obgyn obstetrics نسا نساء توليد",
    "Neurology": "neurology neurologist neuro اعصاب مخ",
    "Psychiatry": "psychiatry psychiatrist نفسي نفسيه",
    "Urology": "urology urologist مسالك",
}
_SYNONYM_TO_SPECIALTY = {word: name for name, words in SPECIALTY_SYNONYMS.items() for word in words.split()}
_ENGLISH_SYNONYMS = [word for word in _SYNONYM_TO_SPECIALTY if word.isascii() and len(word) >= 5]
# everyday words that name a specialty only next to "doctor" / "book" ("parking for kids" is not a search)
_WEAK_SYNONYMS = set("heart skin eye eyes bone bones children kids teeth dental internal neuro derma cardio ent "
                     "قلب جلد بطن طفل مخ عيون سنان نفسي انف اذن".split())
_GENERIC_NAME_PARTS = {"doctor", "doktor", "dr", "drs", "prof"}

# keywords that typos are corrected towards (English only; Arabic goes through normalize())
_KEYWORDS = ("appointment appointments booking bookings book reserve cancel reschedule postpone schedule doctor doctors "
             "specialist available slots slot tomorrow today close reopen patients tickets support specialty "
             "specialties deactivate statistics overview occupancy catalog").split()

_WEEKDAYS_EN = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
_WEEKDAYS_AR = {"اتنين": 0, "اثنين": 0, "تلات": 1, "ثلاثا": 1, "ثلاثاء": 1, "اربع": 2, "اربعا": 2, "اربعاء": 2,
                "خميس": 3, "جمعه": 4, "سبت": 5, "احد": 6, "الحد": 6}

_FAQ = re.compile(r"^(how|can i|could i|is it|do you|does|what|when|why|are there|may i)\b|\b(policy|rules?|allowed|"
                  r"possible|deadline|fee|fees)\b|ازاي|ازي|هل|ينفع|سياسه|شروط|ممكن اعرف")
_WANT = re.compile(r"\b(i want|i wanna|i need|i would like|i'd like|please|pls|want to|need to)\b|عايز|عاوز|محتاج|اريد|"
                   r"عايزه|عاوزه|لو سمحت|من فضلك")

# patient intents (on the corrected, normalized text)
_MY_APPOINTMENTS = re.compile(r"\bmy (upcoming |next )?(appointments?|bookings?|visits?|reservations?)\b|"
                              r"\b(show|list|see|view) (my )?(appointments?|bookings?)\b|مواعيدي|حجوزاتي|حجزي|ميعادي|"
                              r"موعدي|مواعيد ي")
_CANCEL = re.compile(r"\b(cancel|cancell?ing|cancle|cancelation|cancellation|call off)\b|الغي|الغاء|الغي|كنسل|"
                     r"(امسح|شيل) (ال)?(حجز|ميعاد)")
_RESCHEDULE = re.compile(r"\b(reschedule|rescheduling|resched|postpone|move|change the time|change my appointment|"
                         r"another time|different time|other time)\b|اجل|ااجل|تاجيل|(اغير|غير|تغيير|انقل) "
                         r"(ال)?(ميعاد|معاد|موعد|حجز)|ميعاد تاني|ميعاد اخر")
_BOOK = re.compile(r"\b(book|booking|reserve|make an appointment|schedule an appointment|get an appointment|"
                   r"appointment with)\b|احجز|حجز|(عايز|عاوز|محتاج) (ميعاد|معاد|موعد|كشف)")
_FIND = re.compile(r"\b(doctors?|dr|drs|physicians?|specialists?|free times?|free slots?|slots?|openings)\b|"
                   r"دكتور|دكتوره|دكاتره|طبيب|اطباء|مواعيد فاضيه|اخصائي")
_INSURANCE = re.compile(r"\b(insurance|insurer|insured|insurances|coverage|covered)\b|تامين|تأمين|التامين|التأمين")
# "Dr Ahmd" / "دكتور احمد": a name is being asked for, so a near miss deserves "did you mean"
_NAME_CUE = re.compile(r"\b(dr|doctor)\.?\s+[a-z]{3,}|دكتور[ه]?\s+\S{3,}")
# narrow "write" phrases used to refuse the wrong role (so "show bookings" is still a read)
_BOOK_ACTION = re.compile(r"\bbook (an |a |the |me )?(appointment|slot|visit)\b|\bbook (for|with)\b|احجز")
_CANCEL_ACTION = re.compile(r"\bcancel (an |the |this |my |a |his |her )?(appointment|booking|visit)\b|"
                            r"الغي (ال)?(حجز|ميعاد)")

# doctor intents
_CLOSE_SLOT = re.compile(r"\b(close|block|cancel)\b.*\b(slots?|time|hour)\b|\bblock\b|اقفل|قفل|اغلق|اسكر")
_OPEN_SLOT = re.compile(r"\b(reopen|re open|unblock|open)\b.*\b(slots?|time|hour)\b|افتح|فتح")
_DOC_RESCHEDULE = re.compile(r"\b(reschedule|postpone|move)\b|اجل|ااجل|تاجيل|انقل")
_SCHEDULE = re.compile(r"\b(schedule|agenda|today|tomorrow|calendar|appointments?|day)\b|جدول|النهارده|اليوم|بكره|"
                       r"مواعيد|حجوزات")
_PATIENTS = re.compile(r"\bpatients?\b|\bpatient list\b|مرضى|مرضي|المرضى|العيانين")

# admin intents
_ADD = r"(add|create|new|onboard|hire|register)"
_ADD_SPECIALTY = re.compile(rf"\b{_ADD}\b(?:\s+\w+){{0,2}}?\s+(specialt(?:y|ies)|department)\b|"
                            r"(ضيف|اضيف|اضف|اضافه|زود) (ال)?(تخصص|قسم)")
_ADD_DOCTOR = re.compile(rf"\b{_ADD}\b(?:\s+\w+){{0,2}}?\s+(doctor|dr|physician)\b|"
                         r"(ضيف|اضيف|اضف|اضافه|زود) (ال)?(دكتور|دكتوره|طبيب)")
_DEACTIVATE = re.compile(r"\b(deactivate|disable|suspend|remove|delete|archive)\b|(اوقف|وقف|ايقاف|عطل|امسح|احذف|شيل)")
_CHANGE_SPECIALTY = re.compile(r"\b(change|update|move|set|switch)\b.*\b(specialty|speciality|department|to)\b|"
                               r"(غير|عدل|انقل) .*(تخصص|ل)")
_TICKETS = re.compile(r"\b(tickets?|support|queue|requests?|escalations?|handoffs?|complaints?)\b|تذاكر|تذكره|"
                      r"طلبات|الدعم|شكاوي|شكوي")
_REPLY_TICKET = re.compile(r"\b(reply|answer|respond|triage)\b.*?#?(\d+)|(رد|ارد) .*?(\d+)")
_KPIS = re.compile(r"\b(kpis?|stats|statistics|overview|occupancy|cancel rate|cancellation rate|no ?shows?|"
                   r"dashboard|metrics|numbers|performance)\b|احصائيات|احصائيه|مؤشرات|نسبه|ارقام")
_CATALOG = re.compile(r"\b(list|show|which|what|all)\b.*\b(doctors?|specialt(?:y|ies)|catalog)\b|\bcatalog\b|"
                      r"الدكاتره|الاطباء|التخصصات|تخصصات")


def _say(arabic, english, ar_text):
    return ar_text if arabic else english


# the reply follows the language of the question: Arabic names, specialties, clinics and dates for Arabic questions
def _dn(arabic, name):
    return ar.person(name) if arabic else name


def _sp(arabic, name):
    return ar.specialty(name) if arabic else name


def _cl(arabic, name):
    return ar.clinic(name) if arabic else name


def _slot_when(arabic, slot):
    return ar.when(slot["date"], slot["time"]) if arabic else slot["label"]


def _day_text(arabic, value, fmt="%a %d %b"):
    return ar.day(value) if arabic else format(value, fmt)


def _lang_field(arabic):
    """Sent with a patient's review button so the confirmation page speaks the language of the chat."""
    return {"lang": "ar"} if arabic else {}


def _strip_al(word):
    return word[2:] if word.startswith("ال") and len(word) > 4 else word


class AssistantTools:
    def __init__(self, database, config):
        self._database = database
        self._config = config
        self._booking = BookingService(database, config)
        self._doctors = DoctorDAO(database)
        self._specialties = SpecialtyDAO(database)
        self._slots = SlotDAO(database)
        self._appointments = AppointmentDAO(database)

    # ---------- text ----------
    @staticmethod
    def _corrected(text):
        """normalize() plus fuzzy correction of English keywords ("cardiologst", "appoitment", "resheduel")."""
        words = []
        for word in normalize(text).split():
            word = SHORTHAND.get(word, word)  # "ad" -> "add", "appt" -> "appointment", "dr" stays a title
            if word.isascii() and word.isalpha() and len(word) >= 4 and word not in _KEYWORDS \
                    and word not in _SYNONYM_TO_SPECIALTY:
                match = difflib.get_close_matches(word, _KEYWORDS + _ENGLISH_SYNONYMS, n=1, cutoff=0.8)
                word = match[0] if match else word
            words.append(word)
        return " ".join(words)

    # ---------- entities ----------
    def _all_specialties(self):
        return self._specialties.find_all()

    def _specialty_in(self, text, allow_weak=True):
        """(canonical name asked for, Specialty row or None). Arabic synonyms, English variants, DB names, typos."""
        words = [_strip_al(word) for word in text.split()]
        specialties = self._all_specialties()
        by_name = {specialty.name.lower(): specialty for specialty in specialties}
        for specialty in specialties:  # names stored in the database (also ones added by an admin)
            name = normalize(specialty.name)
            if f" {name} " in f" {text} ":
                return specialty.name, specialty
        canonical = None
        for word in words:
            if word in _WEAK_SYNONYMS and not allow_weak:
                continue
            canonical = _SYNONYM_TO_SPECIALTY.get(word)
            if canonical is None and word.isascii() and len(word) >= 5:
                match = difflib.get_close_matches(word, _ENGLISH_SYNONYMS, n=1, cutoff=0.8)
                canonical = _SYNONYM_TO_SPECIALTY[match[0]] if match else None
            if canonical:
                break
        if canonical is None:
            return None, None
        if canonical.lower() in by_name:
            return canonical, by_name[canonical.lower()]
        close = difflib.get_close_matches(canonical.lower(), list(by_name), n=1, cutoff=0.85)
        return canonical, (by_name[close[0]] if close else None)

    @staticmethod
    def _name_parts(doctor):
        return [part for part in normalize(re.sub(r"^\s*dr\.?\s+", "", doctor.full_name, flags=re.I)).split()
                if len(part) >= 4 and part not in _GENERIC_NAME_PARTS]

    def _close_doctor(self, text, doctors, cutoff=0.7):
        """The doctor whose name is closest to a word of the text when no exact or 0.85 match exists, or None."""
        words = [word for word in text.split() if len(word) >= 4]
        words += [latin for word in text.split() if not word.isascii() for latin in ar.latin_spellings(word)
                  if len(latin) >= 4]
        best, best_score = None, cutoff
        for doctor in doctors:
            for part in self._name_parts(doctor):
                for word in words:
                    score = difflib.SequenceMatcher(None, part, word).ratio()
                    if score >= best_score and score < 1.0:
                        best, best_score = doctor, score
        return best

    def _did_you_mean(self, arabic, doctor):
        return self._result("did_you_mean", "clarify_doctor", _say(
            arabic, f"I could not find that name. Did you mean {doctor.full_name} ({doctor.specialty.name})?",
            f"مش لاقي الاسم ده. قصدك {ar.person(doctor.full_name)}؟"),
            actions=[{"label": _say(arabic, f"Yes, show {doctor.full_name}", f"أيوه، افتح {ar.person(doctor.full_name)}"),
                      "url": f"/doctors/{doctor.doctor_id}", "method": "get"}])

    def _patient_insurance(self, raw, arabic, doctors, doctor):
        from .insurance_service import InsuranceService

        insurance = InsuranceService(self._database)
        insurer = insurance.find_by_name(raw)
        if insurer is not None and doctor is not None:
            yes = insurance.accepts(doctor, insurer.insurer_id)
            name = insurer.label("ar" if arabic else "en")
            text = (_say(arabic, f"Yes: {doctor.full_name} accepts {name}.", f"أيوه، {ar.person(doctor.full_name)} بيقبل {name}.")
                    if yes else
                    _say(arabic, f"No: {doctor.full_name} does not accept {name}. Ask reception about paying "
                                 "yourself or another doctor.",
                         f"لأ، {ar.person(doctor.full_name)} مش بيقبل {name}. اسأل الاستقبال عن الدفع كاش أو دكتور تاني."))
            return self._result("insurance", "insurance_check", text,
                                actions=[{"label": _say(arabic, "Open the doctor's page", "افتح صفحة الدكتور"),
                                          "url": f"/doctors/{doctor.doctor_id}", "method": "get"}])
        if insurer is not None:
            accepting = [item for item in doctors if insurance.accepts(item, insurer.insurer_id)]
            name = insurer.label("ar" if arabic else "en")
            if not accepting:
                return self._result("insurance", "insurance_doctors", _say(
                    arabic, f"No doctor here accepts {name} at the moment.", f"مفيش دكتور هنا بيقبل {name} دلوقتي."))
            rows = [{"doctor": item.full_name, "specialty": item.specialty.name if item.specialty else ""}
                    for item in accepting]
            text = _say(arabic, f"Doctors who accept {name}: ", f"الدكاترة اللي بيقبلوا {name}: ") + ", ".join(
                (ar.person(item.full_name) if arabic else item.full_name) for item in accepting[:MAX_ROWS])
            return self._result("insurance", "insurance_doctors", text, rows=rows,
                                actions=[{"label": _say(arabic, "Search with this insurance", "دوّر بالتأمين ده"),
                                          "url": f"/doctors?insurer_id={insurer.insurer_id}", "method": "get"}])
        if doctor is not None:
            names = [item.label("ar" if arabic else "en") for item in insurance.accepted_by_doctor(doctor)]
            text = (_say(arabic, f"{doctor.full_name} accepts: {', '.join(names)}.",
                         f"{ar.person(doctor.full_name)} بيقبل: {'، '.join(names)}.") if names else
                    _say(arabic, f"{doctor.full_name} does not list any insurer. Ask reception.",
                         f"{ar.person(doctor.full_name)} مش مسجّل له أي تأمين. اسأل الاستقبال."))
            return self._result("insurance", "insurance_doctor", text)
        names = sorted({item.label("ar" if arabic else "en") for d in doctors for item in insurance.accepted_by_doctor(d)})
        if not names:
            return None  # nothing in the catalog: the approved documents may still answer
        return self._result("insurance", "insurance_list", _say(
            arabic, f"Insurers accepted here: {', '.join(names)}. Name one to see which doctors take it.",
            f"شركات التأمين المقبولة: {'، '.join(names)}. قول اسم الشركة وأقولك مين الدكاترة اللي بيقبلوها."),
            actions=[{"label": _say(arabic, "Find a doctor", "دوّر على دكتور"), "url": "/doctors", "method": "get"}])

    def _doctor_in(self, text, doctors):
        words = [word for word in text.split() if len(word) >= 4]
        words += [latin for word in text.split() if not word.isascii() for latin in ar.latin_spellings(word)
                  if len(latin) >= 4]
        best = None
        for doctor in doctors:
            for part in self._name_parts(doctor):
                if part in words or difflib.get_close_matches(part, words, n=1, cutoff=0.85):
                    best = best or doctor
        return best

    @staticmethod
    def _day(raw, today):
        text = normalize(raw)
        if re.search(r"\b(day after tomorrow|after tomorrow)\b|بعد بكره", text):
            return today + timedelta(days=2)
        if re.search(r"\b(tomorrow|tmrw|tmr|tomorow)\b|بكره|غدا", text):
            return today + timedelta(days=1)
        if re.search(r"\b(today|tonight)\b|النهارده|النهاردا|اليوم", text):
            return today
        iso = re.search(r"\b(20\d\d)-(\d{1,2})-(\d{1,2})\b", raw)
        if iso:
            try:
                return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
            except ValueError:
                return None
        slash = re.search(r"\b(\d{1,2})/(\d{1,2})\b", raw.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")))
        if slash:
            try:
                candidate = date(today.year, int(slash.group(2)), int(slash.group(1)))
                return candidate if candidate >= today else date(today.year + 1, candidate.month, candidate.day)
            except ValueError:
                return None
        for word in text.split():
            weekday = _WEEKDAYS_EN.get(word, _WEEKDAYS_AR.get(_strip_al(word)))
            if weekday is not None:
                return today + timedelta(days=(weekday - today.weekday()) % 7)
        return None

    @staticmethod
    def _time(raw):
        text = raw.lower().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        found = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?", text) or \
            re.search(r"(?:\bat\b|الساعه|الساعة|@)\s*(\d{1,2})(?:[.:](\d{2}))?\s*(am|pm|ص|م)?", text) or \
            re.search(r"\b(\d{1,2})\s*(?:[.:](\d{2}))?\s*(am|pm)\b", text)
        if not found:
            return None
        hour, minute = int(found.group(1)), int(found.group(2) or 0)
        suffix = found.group(3)
        if suffix in ("pm", "م") and hour < 12:
            hour += 12
        elif suffix in ("am", "ص") and hour == 12:
            hour = 0
        elif suffix is None and 1 <= hour <= 7:
            hour += 12  # "at 3" in a clinic means the afternoon
        if hour > 23 or minute > 59:
            return None
        return time(hour, minute)

    def _local_today(self, zone, now):
        return to_local(now, zone).date()

    # ---------- routing ----------
    def route(self, actor, question, now=None):
        if actor is None:
            return None
        now = now or utcnow()
        text = self._corrected(question)
        arabic = is_arabic(question)
        try:
            if actor.role == Role.PATIENT:
                return self._patient(actor, question, text, arabic, now)
            if actor.role == Role.DOCTOR:
                return self._doctor(actor, question, text, arabic, now)
            if actor.role == Role.CLINIC_ADMIN:
                return self._admin(actor, question, text, arabic, now)
        except DomainException as error:  # e.g. no patient profile: say so instead of failing the chat
            return self._result("error", None, error.message)
        return None

    @staticmethod
    def _result(tool, intent, text, rows=None, actions=None, write=False):
        return {"tool": tool, "intent": intent, "text": text, "rows": (rows or [])[:MAX_ROWS],
                "actions": (actions or [])[:MAX_ACTIONS], "write": write}

    @staticmethod
    def _refusal(arabic, english, ar_text):
        return AssistantTools._result("refusal", "not_allowed", _say(arabic, english, ar_text))

    # ================= patient =================
    def _patient(self, actor, raw, text, arabic, now):
        if is_admin_request(raw, text):
            return None  # catalog changes: the assistant's admin-only reply explains who does them
        faq = bool(_FAQ.search(text)) and not _WANT.search(text)
        if _CLOSE_SLOT.search(text) and "slot" in text:
            return self._refusal(arabic, "Only doctors can open or close their own slots.",
                                 "فتح وقفل المواعيد للدكتور نفسه بس.")
        doctors = self._doctors.search_discoverable()
        doctor = self._doctor_in(text, doctors)
        wants_doctor = bool(_FIND.search(text) or _BOOK.search(text))
        canonical, specialty = self._specialty_in(text, allow_weak=wants_doctor)
        zone = doctors[0].clinic.timezone if doctors else "UTC"
        when_day, when_time = self._day(raw, self._local_today(zone, now)), self._time(raw)
        entity = bool(doctor or canonical or when_day or when_time)
        if _INSURANCE.search(text) or _INSURANCE.search(raw):
            answer = self._patient_insurance(raw, arabic, doctors, doctor)
            if answer is not None:
                return answer
        if doctor is None and not canonical and (_NAME_CUE.search(text) or _NAME_CUE.search(raw)):
            near = self._close_doctor(text, doctors)
            if near is not None:
                return self._did_you_mean(arabic, near)

        # "How can I cancel?" / "Can I reschedule?" are policy questions: answered from the documents with citations
        for pattern, handler in ((_CANCEL, lambda: self._patient_cancel(actor, arabic, now, when_day)),
                                 (_RESCHEDULE, lambda: self._patient_reschedule(actor, arabic, now, when_day,
                                                                                when_time))):
            if pattern.search(text):
                return None if faq and not entity else handler()
        if _MY_APPOINTMENTS.search(text) and not _BOOK.search(text):
            return self._patient_appointments(actor, arabic, now)
        if _BOOK.search(text):
            if faq and not entity:
                return None
            return self._patient_book(actor, arabic, now, doctors, doctor, canonical, specialty, when_day, when_time)
        if doctor or canonical or (_FIND.search(text) and not faq):
            return self._patient_find(arabic, now, doctors, doctor, canonical, specialty, when_day)
        return None

    def _upcoming(self, actor, now):
        return self._booking.my_appointments(actor, now)["upcoming"]

    @staticmethod
    def _appointment_line(view, arabic=False):
        if arabic:
            return (f"#{view['appointment_id']} · {ar.person(view['doctor'])} ({ar.specialty(view['specialty'])}) · "
                    f"{ar.when(view['date'], view['time'])}")
        return f"#{view['appointment_id']} · {view['doctor']} ({view['specialty']}) · {view['label']}"

    def _patient_appointments(self, actor, arabic, now):
        upcoming = self._upcoming(actor, now)
        if not upcoming:
            return self._result("my_appointments", "my_appointments", _say(
                arabic, "You have no upcoming appointments. Ask me for a doctor or a specialty to book one.",
                "ماعندكش مواعيد جاية. قولي اسم دكتور أو تخصص وأنا أدورلك."),
                actions=[{"label": _say(arabic, "Find a doctor", "دوّر على دكتور"), "url": "/doctors", "method": "get"}])
        lines = [self._appointment_line(view, arabic) for view in upcoming[:MAX_ROWS]]
        head = _say(arabic, f"Your upcoming appointments ({len(upcoming)}):", f"مواعيدك الجاية ({len(upcoming)}):")
        return self._result("my_appointments", "my_appointments", "\n".join([head] + lines), rows=upcoming,
                            actions=[{"label": _say(arabic, "Open my appointments", "افتح مواعيدي"), "url": "/appointments"}])

    def _pick_appointment(self, upcoming, when_day):
        if when_day:
            same = [view for view in upcoming if view["date"] == when_day.isoformat()]
            if same:
                return same
        return upcoming

    def _patient_cancel(self, actor, arabic, now, when_day):
        candidates = [view for view in self._pick_appointment(self._upcoming(actor, now), when_day)]
        if not candidates:
            return self._result("cancel", "cancel", _say(arabic, "You have no upcoming appointment to cancel.",
                                                         "ماعندكش مواعيد جاية تتلغي."))
        actions, lines = [], []
        for view in candidates[:MAX_ACTIONS]:
            lines.append(self._appointment_line(view, arabic) + ("" if view["can_cancel"] else _say(
                arabic, f" (too late to cancel online: less than {view['cancel_window_hours']} h)",
                f" (فات ميعاد الإلغاء أونلاين: أقل من {view['cancel_window_hours']} ساعة)")))
            if view["can_cancel"]:
                actions.append({"label": _say(arabic, f"Review cancel #{view['appointment_id']}",
                                              f"راجع إلغاء الحجز #{view['appointment_id']}"), "danger": True,
                                "url": f"/assistant/actions/cancel/{view['appointment_id']}",
                                "fields": _lang_field(arabic)})
        head = _say(arabic, "Which appointment should be cancelled? Nothing changes until you confirm on the next page.",
                    "أي ميعاد تحب تلغيه؟ مفيش حاجة هتتغير غير لما تأكد في الصفحة الجاية.")
        return self._result("cancel", "cancel", "\n".join([head] + lines), rows=candidates, actions=actions,
                            write=True)

    def _patient_reschedule(self, actor, arabic, now, when_day, when_time):
        upcoming = self._upcoming(actor, now)
        movable = [view for view in upcoming if view["can_reschedule"]]
        if not movable:
            return self._result("reschedule", "reschedule", _say(
                arabic, "None of your upcoming appointments can be rescheduled online (none booked, too close to "
                        "the start, or the reschedule limit was reached).",
                "مفيش ميعاد ينفع يتأجل أونلاين (مفيش حجز، أو قربنا من الميعاد، أو وصلت لحد التأجيل)."))
        target = movable[0]
        slots = self._free_slots(target["doctor_id"], now, when_day, when_time)
        if not slots:
            return self._result("reschedule", "reschedule", _say(
                arabic, f"{target['doctor']} has no other free time" + (f" on {when_day:%a %d %b}" if when_day else "")
                + ". Try another day.", f"مفيش مواعيد فاضية تانية عند {ar.person(target['doctor'])}"
                + (f" يوم {ar.day(when_day)}" if when_day else "") + ". جرّب يوم تاني."))
        actions = [{"label": _say(arabic, f"Review move to {slot['label']}", f"انقل الميعاد لـ {_slot_when(True, slot)}"),
                    "url": f"/assistant/actions/reschedule/{target['appointment_id']}",
                    "fields": {"slot_id": slot["slot_id"], **_lang_field(arabic)}} for slot in slots[:MAX_ACTIONS]]
        head = _say(arabic, f"Free times to move {self._appointment_line(target)}. Pick one; you confirm on the next page.",
                    f"مواعيد فاضية لتأجيل {self._appointment_line(target, True)}. اختار واحد وأكّد في الصفحة الجاية.")
        return self._result("reschedule", "reschedule", "\n".join(
            [head] + [_slot_when(arabic, slot) for slot in slots[:MAX_ROWS]]),
                            rows=slots, actions=actions, write=True)

    def _free_slots(self, doctor_id, now, when_day=None, when_time=None):
        """Real open slots of one doctor (booking horizon applied), filtered by day and closest to the time asked."""
        days = self._booking.available_slots(doctor_id, now)["days"]
        slots = [slot for day in days for slot in day["slots"]]
        if when_day:
            slots = [slot for slot in slots if slot["date"] == when_day.isoformat()]
        if when_time:
            wanted = when_time.hour * 60 + when_time.minute
            minutes = lambda slot: int(slot["time"][:2]) * 60 + int(slot["time"][3:])  # noqa: E731
            exact = [slot for slot in slots if minutes(slot) == wanted]
            slots = exact or sorted(slots, key=lambda slot: (abs(minutes(slot) - wanted), slot["starts_at_utc"]))
        return slots

    def _doctor_candidates(self, doctors, doctor, specialty):
        if doctor:
            return [doctor]
        if specialty:
            return [item for item in doctors if item.specialty_id == specialty.specialty_id]
        return doctors

    def _not_offered(self, arabic, canonical):
        names = [specialty.name for specialty in self._all_specialties()]
        offered = ", ".join(names) or "-"
        wanted = ar.specialty(canonical) if canonical != "matching" else ""
        return self._result("search_doctors", "find_doctor", _say(
            arabic, f"The clinic has no {canonical} doctor right now. Specialties available: {offered}.",
            f"مفيش دكتور {wanted} في العيادة حاليًا. التخصصات المتاحة: "
            f"{'، '.join(ar.specialty(name) for name in names) or '-'}."),
            actions=[{"label": _say(arabic, "Find a doctor", "دوّر على دكتور"), "url": "/doctors", "method": "get"}])

    def _patient_find(self, arabic, now, doctors, doctor, canonical, specialty, when_day):
        if canonical and not specialty and not doctor:
            return self._not_offered(arabic, canonical)
        candidates = self._doctor_candidates(doctors, doctor, specialty)
        if not candidates:
            return self._not_offered(arabic, canonical or "matching")
        rows, lines, actions = [], [], []
        for item in candidates[:MAX_ROWS]:
            slots = self._free_slots(item.doctor_id, now, when_day)
            row = {"doctor_id": item.doctor_id, "doctor": item.full_name,
                   "specialty": item.specialty.name if item.specialty else None,
                   "clinic": item.clinic.name if item.clinic else None,
                   "free_slots": [slot["label"] for slot in slots[:3]]}
            rows.append(row)
            sep = "، " if arabic else ", "
            nxt = sep.join(_slot_when(arabic, slot) for slot in slots[:3]) or _say(
                arabic, "no free times" + (" that day" if when_day else ""),
                "مفيش مواعيد فاضية" + (" اليوم ده" if when_day else ""))
            lines.append(f"• {_dn(arabic, item.full_name)} ({_sp(arabic, row['specialty'])}{sep}"
                         f"{_cl(arabic, row['clinic'])}): {nxt}")
            for slot in slots[:2]:
                actions.append({"label": _say(arabic, f"Book {item.full_name} · {slot['label']}",
                                              f"احجز {ar.person(item.full_name)} · {_slot_when(True, slot)}"),
                                "url": f"/assistant/actions/book/{slot['slot_id']}", "fields": _lang_field(arabic)})
        head = _say(arabic, f"Doctors{' for ' + canonical if canonical else ''} with their next free times "
                            "(live from the clinic schedule):",
                    f"دكاترة{' ' + ar.specialty(canonical) if canonical else ''} وأقرب مواعيدهم الفاضية "
                    "(من جدول العيادة):")
        return self._result("search_doctors", "find_doctor", "\n".join([head] + lines), rows=rows,
                            actions=actions, write=bool(actions))

    def _patient_book(self, actor, arabic, now, doctors, doctor, canonical, specialty, when_day, when_time):
        if canonical and not specialty and not doctor:
            return self._not_offered(arabic, canonical)
        candidates = self._doctor_candidates(doctors, doctor, specialty)
        if not doctor and not specialty:
            return self._result("book", "book", _say(
                arabic, "Which doctor or specialty would you like? For example: book a cardiologist tomorrow at 10.",
                "تحب تحجز عند أي دكتور أو تخصص؟ مثلًا: احجز دكتور قلب بكرة الساعة 10."),
                actions=[{"label": _say(arabic, "Find a doctor", "دوّر على دكتور"), "url": "/doctors", "method": "get"}])
        offers = []
        for item in candidates:
            for slot in self._free_slots(item.doctor_id, now, when_day, when_time)[:3]:
                offers.append((item, slot))
        if when_time:  # closest to the time asked first, across doctors
            wanted = when_time.hour * 60 + when_time.minute
            offers.sort(key=lambda pair: (abs(int(pair[1]["time"][:2]) * 60 + int(pair[1]["time"][3:]) - wanted),
                                          pair[1]["starts_at_utc"]))
        else:
            offers.sort(key=lambda pair: pair[1]["starts_at_utc"])
        if not offers:
            return self._result("book", "book", _say(
                arabic, "No free time matches that" + (f" on {when_day:%a %d %b}" if when_day else "")
                + ". Try another day or doctor.", "مفيش ميعاد فاضي مناسب" + (f" يوم {ar.day(when_day)}" if when_day
                                                                             else "") + ". جرّب يوم أو دكتور تاني."),
                actions=[{"label": _say(arabic, "Find a doctor", "دوّر على دكتور"), "url": "/doctors", "method": "get"}])
        exact = when_time and offers[0][1]["time"] == when_time.strftime("%H:%M")
        lines, actions = [], []
        for item, slot in offers[:MAX_ACTIONS]:
            lines.append(f"• {_dn(arabic, item.full_name)} ({_sp(arabic, item.specialty.name if item.specialty else '')})"
                         f" · {_slot_when(arabic, slot)}")
            actions.append({"label": _say(arabic, f"Review booking: {item.full_name} · {slot['label']}",
                                          f"راجع الحجز: {ar.person(item.full_name)} · {_slot_when(True, slot)}"),
                            "url": f"/assistant/actions/book/{slot['slot_id']}", "fields": _lang_field(arabic)})
        if when_time and not exact:
            head = _say(arabic, f"{when_time:%H:%M} is not free. Closest free times:",
                        f"الساعة {ar.clock(when_time.strftime('%H:%M'))} مش فاضية. أقرب مواعيد فاضية:")
        else:
            head = _say(arabic, "I found these free times. Pick one: the next page shows doctor, date, time and patient, "
                                "and nothing is booked until you confirm.",
                        "لقيت المواعيد دي. اختار ميعاد: الصفحة الجاية فيها الدكتور والتاريخ والساعة واسم المريض، "
                        "ومفيش حجز غير لما تأكد.")
        return self._result("book", "book", "\n".join([head] + lines), rows=[slot for _, slot in offers],
                            actions=actions, write=True)

    # ================= doctor =================
    def _doctor(self, actor, raw, text, arabic, now):
        from .doctor_copilot_service import DoctorCopilotService  # local: avoids an import cycle

        if is_admin_request(raw, text) or _ADD_DOCTOR.search(text) or _ADD_SPECIALTY.search(text):
            return self._refusal(arabic, "Only a clinic admin can change doctors or specialties.",
                                 "تعديل الدكاترة والتخصصات للمسؤول بس.")
        if (_BOOK_ACTION.search(text) or _CANCEL_ACTION.search(text)) and "slot" not in text:
            return self._refusal(arabic, "Patients book and cancel their own appointments. You can close your slots "
                                         "or ask a patient to reschedule.",
                                 "الحجز والإلغاء بيعملهم المريض. تقدر تقفل مواعيدك أو تطلب من المريض يأجل.")
        copilot = DoctorCopilotService(self._database, self._config)
        doctor = copilot.doctor_for(actor)  # 403 for anyone without a doctor profile
        zone = doctor.clinic.timezone
        day = self._day(raw, self._local_today(zone, now)) or self._local_today(zone, now)
        when_time = self._time(raw)
        if _OPEN_SLOT.search(text) or _CLOSE_SLOT.search(text):
            action = "reopen" if _OPEN_SLOT.search(text) and not re.search(r"\b(close|block)\b|اقفل|قفل", text) \
                else "close"
            slots = [slot for slot in copilot.slots(actor, day.isoformat(), now)
                     if slot["can_close" if action == "close" else "can_reopen"]]
            if when_time:
                slots = [slot for slot in slots if slot["start"] == when_time.strftime("%H:%M")] or slots
            if not slots:
                return self._result("slot_action", action, _say(
                    arabic, f"No slot you can {action} on {day:%a %d %b}.",
                    f"مفيش مواعيد ينفع {'تتقفل' if action == 'close' else 'تتفتح'} يوم {ar.day(day)}."))
            verb_ar = "قفل" if action == "close" else "فتح"
            actions = [{"label": _say(arabic, f"Review {action} {slot['start']}–{slot['end']}",
                                      f"راجع {verb_ar} {ar.clock(slot['start'])}–{ar.clock(slot['end'])}"),
                        "danger": action == "close",
                        "url": f"/doctor/copilot/slots/{slot['slot_id']}/{action}"} for slot in slots[:MAX_ACTIONS]]
            head = _say(arabic, f"Your slots you can {action} on {day:%a %d %b} (confirm on the next page):",
                        f"مواعيدك اللي ينفع {'تتقفل' if action == 'close' else 'تتفتح'} يوم {ar.day(day)} "
                        "(أكّد في الصفحة الجاية):")
            return self._result("slot_action", action, "\n".join(
                [head] + [(f"{ar.clock(slot['start'])}–{ar.clock(slot['end'])} · {ar.status(slot['status'])}" if arabic
                           else f"{slot['start']}–{slot['end']} · {slot['status']}") for slot in slots[:MAX_ROWS]]),
                rows=slots, actions=actions, write=True)
        schedule = copilot.schedule(actor, day.isoformat(), None, now)
        rows = schedule["appointments"]
        if _DOC_RESCHEDULE.search(text):
            movable = [row for row in rows if row.get("can_request_reschedule")]
            if when_time:
                movable = [row for row in movable if row["start"] == when_time.strftime("%H:%M")] or movable
            if not movable:
                return self._result("reschedule_request", "reschedule", _say(
                    arabic, f"No upcoming booked appointment on {day:%a %d %b} to reschedule.",
                    f"مفيش حجز جاي يوم {ar.day(day)} ينفع يتأجل."))
            actions = [{"label": _say(arabic, f"Review reschedule request · {row['start']} {row['patient_name']}",
                                      f"راجع طلب التأجيل · {ar.clock(row['start'])} {ar.person(row['patient_name'])}"),
                        "url": f"/doctor/copilot/appointments/{row['appointment_id']}/reschedule-request"}
                       for row in movable[:MAX_ACTIONS]]
            return self._result("reschedule_request", "reschedule", _say(
                arabic, "Pick the appointment. The patient is asked to choose a new time; nothing moves until you "
                        "confirm and they pick.", "اختار الحجز. المريض هيختار ميعاد جديد؛ مفيش حاجة هتتغير غير بعد التأكيد."),
                rows=movable, actions=actions, write=True)
        if _PATIENTS.search(text):
            start = now
            items = [item for item in self._appointments.find_for_doctor_between(doctor.doctor_id, start,
                                                                                 start + timedelta(days=7))
                     if item.status == AppointmentStatus.BOOKED]
            rows = [{"appointment_id": item.appointment_id, "patient_name": item.patient.full_name,
                     "when": f"{to_local(item.slot.starts_at, zone):%a %d %b %H:%M}",
                     "_local": to_local(item.slot.starts_at, zone)} for item in items]
            for row in rows:
                local = row.pop("_local")
                row["when_ar"] = ar.when(local.date().isoformat(), local.strftime("%H:%M"))
            head = _say(arabic, f"Your booked patients in the next 7 days ({len(rows)}):",
                        f"المرضى المحجوزين خلال 7 أيام ({len(rows)}):")
            return self._result("my_patients", "my_patients", "\n".join(
                [head] + [f"• {row['when_ar'] if arabic else row['when']} · {_dn(arabic, row['patient_name'])}"
                          for row in rows[:MAX_ROWS]]
                or [head, _say(arabic, "None.", "مفيش.")]), rows=rows)
        if _SCHEDULE.search(text):
            head = _say(arabic, f"Your schedule for {day:%a %d %b %Y} ({len(rows)} appointments, {zone}):",
                        f"جدولك يوم {ar.day(day)} ({len(rows)} حجز):")
            lines = [(f"• {ar.clock(row['start'])}–{ar.clock(row['end'])} · {ar.person(row['patient_name'])} · "
                      f"{ar.status(row['status'])}") if arabic else
                     f"• {row['start']}–{row['end']} · {row['patient_name']} · {row['status']}" for row in rows[:MAX_ROWS]]
            return self._result("day_schedule", "schedule", "\n".join([head] + (lines or [_say(arabic, "No appointments.",
                                                                                            "مفيش حجوزات.")])),
                                rows=rows, actions=[{"label": _say(arabic, "Open the full schedule", "افتح الجدول كامل"),
                                                     "url": f"/doctor/copilot?date={day.isoformat()}"}])
        return None

    # ================= admin =================
    def _admin(self, actor, raw, text, arabic, now):
        from .admin_copilot_service import AdminCopilotService
        from .admin_ops_service import AdminOpsService
        from .doctor_directory_service import DoctorDirectoryService

        directory = DoctorDirectoryService(self._database)
        clinic_id = directory.admin_profile(actor).clinic_id  # 403 for anyone without an admin profile
        clinic_doctors = self._doctors.find_by_clinic(clinic_id)
        if _BOOK_ACTION.search(text):
            return self._refusal(arabic, "Patients book their own appointments; admins cannot book for them here.",
                                 "المريض بيحجز بنفسه؛ المسؤول مايقدرش يحجز بداله هنا.")
        reply = _REPLY_TICKET.search(text)
        if reply:
            ticket_id = int(reply.group(2) or reply.group(4))
            return self._result("ticket_reply", "ticket_reply", _say(
                arabic, f"Review a reply to ticket #{ticket_id}: the next page shows the request and an AI draft; "
                        "it is sent only after you approve it.",
                f"راجع الرد على التذكرة #{ticket_id}: الصفحة الجاية فيها الطلب ومسودة، ومش هيتبعت غير بعد موافقتك."),
                actions=[{"label": _say(arabic, f"Review reply to #{ticket_id}", f"راجع الرد على #{ticket_id}"),
                          "url": f"/admin/copilot/handoffs/{ticket_id}/reply"}], write=True)
        if _ADD_SPECIALTY.search(text):
            return self._admin_add_specialty(raw, text, arabic)
        if _ADD_DOCTOR.search(text):
            return self._admin_add_doctor(raw, text, arabic)
        doctor = self._doctor_in(text, clinic_doctors)
        if _DEACTIVATE.search(text):
            if re.search(r"specialt|تخصص", text):
                canonical, specialty = self._specialty_in(text)
                if specialty is None:
                    return self._result("specialty_precheck", "deactivate", _say(
                        arabic, "Which specialty? Name one that exists.", "أي تخصص؟"))
                check = AdminOpsService(self._database, self._config).specialty_precheck(actor, specialty.specialty_id,
                                                                                         now)
                lines = [check["warning"] or _say(arabic, "No upcoming appointments depend on it.",
                                                  "مفيش حجوزات جاية معتمدة عليه."), check["gap"]]
                return self._result("specialty_precheck", "deactivate", "\n".join(
                    [_say(arabic, f"Pre-check for {specialty.name}:", f"فحص مبدئي لتخصص {ar.specialty(specialty.name)}:")]
                    + lines), rows=check["doctors"], actions=[{"label": _say(arabic, "Open the pre-check", "افتح الفحص"),
                                                     "url": f"/admin/ops?specialty_id={specialty.specialty_id}"}])
            targets = [doctor] if doctor else [item for item in clinic_doctors if item.is_active]
            actions = []
            lines = []
            for item in targets[:MAX_ACTIONS]:
                future = len(self._appointments.find_booked_for_doctor_after(item.doctor_id, now))
                lines.append(f"• {_dn(arabic, item.full_name)} ({_sp(arabic, item.specialty.name)}) · "
                             + _say(arabic, f"{future} upcoming booked appointment(s)", f"{future} حجز جاي"))
                if item.is_active:
                    actions.append({"label": _say(arabic, f"Review deactivation: {item.full_name}",
                                                  f"راجع إيقاف {ar.person(item.full_name)}"), "danger": True,
                                    "url": f"/admin/ops/doctors/{item.doctor_id}/deactivate"})
            head = _say(arabic, "Deactivation pre-check (the next page lists the warnings; nothing changes until you "
                                "confirm):", "فحص قبل الإيقاف (الصفحة الجاية فيها التحذيرات، ومفيش تغيير غير بعد التأكيد):")
            return self._result("deactivate_doctor", "deactivate", "\n".join([head] + lines), actions=actions,
                                write=True)
        if _CHANGE_SPECIALTY.search(text) and doctor:
            canonical, specialty = self._specialty_in(text)
            if specialty is None:
                return self._result("update_doctor", "update_doctor", _say(
                    arabic, f"Which existing specialty should {doctor.full_name} move to?" +
                    (f" {canonical} does not exist yet: add it first." if canonical else ""),
                    f"ينقل {ar.person(doctor.full_name)} لأي تخصص موجود؟"
                    + (f" تخصص {ar.specialty(canonical)} مش موجود لسه: ضيفه الأول." if canonical else "")))
            future = len(self._appointments.find_booked_for_doctor_after(doctor.doctor_id, now))
            return self._result("update_doctor", "update_doctor", _say(
                arabic, f"Change {doctor.full_name}: {doctor.specialty.name} → {specialty.name}. "
                        f"{future} upcoming booked appointment(s) keep their time. Confirm on the next page.",
                f"تغيير تخصص {ar.person(doctor.full_name)} من {ar.specialty(doctor.specialty.name)} إلى "
                f"{ar.specialty(specialty.name)}. {future} حجز جاي هيفضل في ميعاده. أكّد في الصفحة الجاية."),
                actions=[{"label": _say(arabic, f"Review specialty change: {doctor.full_name}",
                                        f"راجع تغيير تخصص {ar.person(doctor.full_name)}"),
                          "url": f"/assistant/actions/doctor/{doctor.doctor_id}/specialty",
                          "fields": {"specialty_id": specialty.specialty_id}}], write=True)
        if _TICKETS.search(text):
            queue = AdminCopilotService(self._database, self._config).queue_summary(actor)
            lines = [f"• #{row['handoff_id']} · {row['source_label']} · {row['from_role'] or '?'} · {row['triage']}"
                     f"{' · ESCALATE' if row['escalate'] else ''}: {row['question'][:90]}" for row in queue[:MAX_ROWS]]
            head = _say(arabic, f"Open support tickets ({len(queue)}):", f"تذاكر الدعم المفتوحة ({len(queue)}):")
            actions = [{"label": _say(arabic, f"Review reply to #{row['handoff_id']}", f"راجع الرد على #{row['handoff_id']}"),
                        "url": f"/admin/copilot/handoffs/{row['handoff_id']}/reply"} for row in queue[:MAX_ACTIONS]]
            return self._result("support_tickets", "tickets", "\n".join([head] + (lines or [_say(arabic, "None.",
                                                                                              "مفيش.")])),
                                rows=queue, actions=actions, write=bool(actions))
        if _CATALOG.search(text) or (doctor is None and re.search(r"\bdoctors\b|specialties|الدكاتره|التخصصات", text)):
            specialties = self._all_specialties()
            lines = [f"• {_dn(arabic, item.full_name)} · {_sp(arabic, item.specialty.name)} · "
                     f"{_say(arabic, 'active' if item.is_active else 'inactive', ar.status('active' if item.is_active else 'inactive'))}"
                     for item in clinic_doctors[:MAX_ROWS]]
            head = _say(arabic, f"Your clinic's doctors ({len(clinic_doctors)}):", f"دكاترة العيادة ({len(clinic_doctors)}):")
            tail = _say(arabic, "Specialties: ", "التخصصات: ") + ("، " if arabic else ", ").join(
                _sp(arabic, item.name) for item in specialties)
            return self._result("catalog", "catalog", "\n".join([head] + lines + [tail]),
                                rows=[{"doctor_id": item.doctor_id, "doctor": item.full_name,
                                       "specialty": item.specialty.name, "active": item.is_active}
                                      for item in clinic_doctors],
                                actions=[{"label": _say(arabic, "Open Clinics & doctors", "افتح العيادات والدكاترة"),
                                          "url": "/admin/clinics"}])
        if _KPIS.search(text):
            row = AdminOpsService(self._database, self._config).overview(actor, now)[0]
            if arabic:
                lines = [f"{ar.clinic(row['name'])}: {row['doctors']} دكتور، {row['appointments']} حجز (في فترة السجل)",
                         f"نسبة الإلغاء {row['cancel_rate']} · نسبة عدم الحضور {row['no_show_rate']} · "
                         f"الإشغال {row['occupancy']} ({row['booked_slots']} محجوز / {row['open_slots']} فاضي)"]
            else:
                lines = [f"{row['name']}: {row['doctors']} doctors, {row['appointments']} appointments (history window)",
                         f"Cancel rate {row['cancel_rate']} · No-show rate {row['no_show_rate']} · "
                         f"Occupancy {row['occupancy']} ({row['booked_slots']} booked / {row['open_slots']} open slots)"]
            return self._result("kpis", "kpis", "\n".join(
                [_say(arabic, "Clinic KPIs (live):", "مؤشرات العيادة (مباشر):")] + lines), rows=[row],
                actions=[{"label": _say(arabic, "Open Operations", "افتح العمليات"), "url": "/admin/ops", "method": "get"}])
        if is_admin_request(raw, text) or _CHANGE_SPECIALTY.search(text):
            # a catalog change the tools could not pin down: say what is missing instead of a generic reply
            names = ", ".join(item.full_name for item in clinic_doctors) or "-"
            names_ar = "، ".join(ar.person(item.full_name) for item in clinic_doctors) or "-"
            return self._result("catalog_help", "admin_action", _say(
                arabic, "I could not match that to a doctor of your clinic or an existing specialty. Your doctors: "
                        f"{names}. Try: add doctor <name>, <specialty>, <e-mail> · add specialty <name> · "
                        "move Dr <name> to <specialty> · deactivate Dr <name>.",
                f"مالقيتش دكتور في عيادتك أو تخصص بالاسم ده. دكاترة العيادة: {names_ar}. جرّب: ضيف دكتور <الاسم>، "
                "<التخصص>، <الإيميل> · ضيف تخصص <الاسم> · انقل دكتور <الاسم> لتخصص <التخصص> · وقف دكتور <الاسم>."),
                actions=[{"label": _say(arabic, "Open Clinics & doctors", "افتح العيادات والدكاترة"), "url": "/admin/clinics"},
                         {"label": _say(arabic, "Open Operations", "افتح العمليات"), "url": "/admin/ops", "method": "get"}])
        return None

    def _admin_add_specialty(self, raw, text, arabic):
        canonical, existing = self._specialty_in(text)
        name = canonical
        if not name:
            match = re.search(r"(?:specialt(?:y|ies)|department|تخصص|قسم)\s+(?:called |named |اسمه )?(.+)$", raw,
                              flags=re.I)
            name = match.group(1).strip(" .،,\"'«»").title() if match else ""
        if not name:
            return self._result("add_specialty", "add_specialty", _say(
                arabic, "What is the new specialty called? For example: add specialty Neurology.",
                "اسم التخصص الجديد إيه؟ مثلًا: ضيف تخصص أعصاب."))
        if existing is not None:
            return self._result("add_specialty", "add_specialty", _say(
                arabic, f"{existing.name} already exists.", f"تخصص {ar.specialty(existing.name)} موجود بالفعل."))
        return self._result("add_specialty", "add_specialty", _say(
            arabic, f"Add the specialty {name}? Confirm on the next page.",
            f"إضافة تخصص {ar.specialty(name)} ({name})؟ أكّد في الصفحة الجاية."),
            actions=[{"label": _say(arabic, f"Review new specialty: {name}", f"راجع التخصص الجديد: {ar.specialty(name)}"),
                      "url": "/assistant/actions/specialty",
                      "fields": {"name": name}}], write=True)

    def _admin_add_doctor(self, raw, text, arabic):
        canonical, specialty = self._specialty_in(text)
        email = EMAIL.search(raw)
        name_match = re.search(r"(?:doctor|dr\.?|physician|دكتور|دكتوره|طبيب)\s+(.+)", raw, flags=re.I)
        name = ""
        if name_match:
            stop = re.compile(r"\s*(?:,|،|\bin\b|\bas\b|\bfor\b|\bwith\b|\bemail\b|\bspecialty\b|\bتخصص\b|\bفي\b|"
                              r"[\w.+-]+@)", re.I)
            name = stop.split(name_match.group(1), maxsplit=1)[0].strip()
            if specialty is not None:
                name = re.sub(re.escape(specialty.name), "", name, flags=re.I).strip()
            for word in name.split():
                if _SYNONYM_TO_SPECIALTY.get(normalize(word)) or normalize(word) in _ENGLISH_SYNONYMS:
                    name = name.replace(word, "").strip()
        missing = []
        if not name:
            missing.append(_say(arabic, "the doctor's full name", "اسم الدكتور"))
        if specialty is None:
            missing.append(_say(arabic, "an existing specialty", "تخصص موجود")
                           + (_say(arabic, f" ({canonical} does not exist yet)", f" ({ar.specialty(canonical)} مش موجود لسه)")
                              if canonical else ""))
        if not email:
            missing.append(_say(arabic, "their sign-in e-mail", "الإيميل"))
        if missing:
            return self._result("add_doctor", "add_doctor", _say(
                arabic, "To add a doctor I need " + ", ".join(missing) +
                ". For example: add doctor Mona Adel, Cardiology, mona.adel@clinic.example",
                "عشان أضيف دكتور محتاج " + "، ".join(missing) + ". مثلًا: ضيف دكتور Mona Adel، قلب، "
                "mona.adel@clinic.example"),
                actions=[{"label": _say(arabic, "Open Clinics & doctors", "افتح العيادات والدكاترة"),
                          "url": "/admin/clinics"}])
        name = re.sub(r"^\s*dr\.?\s+", "", name, flags=re.I)
        full_name = name if name.lower().startswith("dr") else f"Dr. {name}"
        return self._result("add_doctor", "add_doctor", _say(
            arabic, f"Add {full_name} ({specialty.name}, {email.group(0)}) to your clinic? On the next page you set a "
                    "temporary password, then confirm.",
            f"إضافة {ar.person(full_name)} ({ar.specialty(specialty.name)}، {email.group(0)}) للعيادة؟ "
            "في الصفحة الجاية تحط باسورد مؤقت وتأكّد."),
            actions=[{"label": _say(arabic, f"Review new doctor: {full_name}", f"راجع الدكتور الجديد: {ar.person(full_name)}"),
                      "url": "/assistant/actions/doctor",
                      "fields": {"full_name": full_name, "specialty_id": specialty.specialty_id,
                                 "email": email.group(0)}}], write=True)

