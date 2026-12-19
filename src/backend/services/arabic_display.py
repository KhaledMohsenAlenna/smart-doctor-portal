"""Arabic display of the names and dates the assistant shows (the database stores them in English).

person("Dr. Ahmed Fathy")        -> "د. أحمد فتحي"
specialty("Cardiology")          -> "القلب"
clinic("ClinicCare Nasr City")   -> "كلينك كير مدينة نصر"
when("2026-12-21", "10:00")      -> "الاثنين 21 ديسمبر، 10:00 ص"

Display only: rows, ids and stored records stay as they are. A name with a part we do not know is shown
in English as a whole (no half-translated names, no guessed spellings). latin_spellings("احمد") gives the
English spellings, so a patient can type or say a doctor's name in Arabic.
"""
import re
from datetime import date

from ..adapters.text_normalizer import normalize

SPECIALTY_AR = {
    "Internal Medicine": "الباطنة", "Cardiology": "القلب", "Dermatology": "الجلدية", "Pediatrics": "الأطفال",
    "Orthopedics": "العظام", "Dentistry": "الأسنان", "Ophthalmology": "العيون", "ENT": "الأنف والأذن والحنجرة",
    "Obstetrics and Gynecology": "النسا والتوليد", "Neurology": "المخ والأعصاب", "Psychiatry": "الطب النفسي",
    "Urology": "المسالك البولية", "General Practice": "الممارس العام", "Family Medicine": "طب الأسرة",
    "Physiotherapy": "العلاج الطبيعي", "Nutrition": "التغذية", "Radiology": "الأشعة",
}

_NAMES = {
    # given names
    "ahmed": "أحمد", "ahmad": "أحمد", "mohamed": "محمد", "mohammed": "محمد", "muhammad": "محمد", "mahmoud": "محمود",
    "mostafa": "مصطفى", "mustafa": "مصطفى", "ali": "علي", "omar": "عمر", "amr": "عمرو", "hassan": "حسن",
    "hussein": "حسين", "hossam": "حسام", "karim": "كريم", "kareem": "كريم", "khaled": "خالد", "khalid": "خالد",
    "tarek": "طارق", "tareq": "طارق", "tamer": "تامر", "sherif": "شريف", "sameh": "سامح", "samir": "سمير",
    "sami": "سامي", "youssef": "يوسف", "yousef": "يوسف", "ibrahim": "إبراهيم", "ismail": "إسماعيل", "hany": "هاني",
    "hani": "هاني", "wael": "وائل", "walid": "وليد", "waleed": "وليد", "yasser": "ياسر", "ramy": "رامي",
    "rami": "رامي", "magdy": "مجدي", "hamdy": "حمدي", "shady": "شادي", "ehab": "إيهاب", "emad": "عماد",
    "essam": "عصام", "ashraf": "أشرف", "ayman": "أيمن", "osama": "أسامة", "ziad": "زياد", "mazen": "مازن",
    "mina": "مينا", "peter": "بيتر", "george": "جورج", "michael": "مايكل", "beshoy": "بيشوي", "hazem": "حازم",
    "hesham": "هشام", "hisham": "هشام", "maged": "ماجد", "nader": "نادر", "adham": "أدهم", "atef": "عاطف",
    "medhat": "مدحت", "gamal": "جمال", "kamal": "كمال", "salah": "صلاح", "saleh": "صالح", "hamza": "حمزة",
    "abdelrahman": "عبد الرحمن", "abdallah": "عبد الله", "abdullah": "عبد الله", "abdelaziz": "عبد العزيز",
    "sara": "سارة", "sarah": "سارة", "mona": "منى", "mai": "مي", "nour": "نور", "noor": "نور", "nadeen": "نادين",
    "nadine": "نادين", "dina": "دينا", "rana": "رنا", "reem": "ريم", "salma": "سلمى", "yasmin": "ياسمين",
    "yasmine": "ياسمين", "heba": "هبة", "hend": "هند", "hoda": "هدى", "laila": "ليلى", "layla": "ليلى",
    "mariam": "مريم", "maryam": "مريم", "nada": "ندى", "nermeen": "نرمين", "noha": "نهى", "rania": "رانيا",
    "shaimaa": "شيماء", "shereen": "شيرين", "sherine": "شيرين", "aya": "آية", "amal": "أمل", "eman": "إيمان",
    "iman": "إيمان", "asmaa": "أسماء", "fatma": "فاطمة", "fatima": "فاطمة", "marwa": "مروة", "mervat": "ميرفت",
    "radwa": "رضوى", "doaa": "دعاء", "ghada": "غادة", "habiba": "حبيبة", "farida": "فريدة", "malak": "ملك",
    "jana": "جنى", "nabila": "نبيلة", "samia": "سامية", "sanaa": "سناء", "wafaa": "وفاء", "zeinab": "زينب",
    "zainab": "زينب", "mahitab": "ماهيتاب", "nesma": "نسمة", "basma": "بسمة", "lamiaa": "لمياء",
    # family names
    "fathy": "فتحي", "fathi": "فتحي", "nabil": "نبيل", "mansour": "منصور", "adel": "عادل", "fawzy": "فوزي",
    "sayed": "سيد", "elsayed": "السيد", "said": "سعيد", "saeed": "سعيد", "ragab": "رجب", "ramadan": "رمضان",
    "soliman": "سليمان", "suleiman": "سليمان", "zaki": "زكي", "fouad": "فؤاد", "farouk": "فاروق", "galal": "جلال",
    "helmy": "حلمي", "hegazy": "حجازي", "shawky": "شوقي", "naguib": "نجيب", "lotfy": "لطفي", "anwar": "أنور",
    "badr": "بدر", "diab": "دياب", "eid": "عيد", "elmasry": "المصري", "masry": "المصري", "fahmy": "فهمي",
    "gaber": "جابر", "hafez": "حافظ", "hamed": "حامد", "kandil": "قنديل", "morsy": "مرسي", "mousa": "موسى",
    "moussa": "موسى", "nasser": "ناصر", "osman": "عثمان", "othman": "عثمان", "radwan": "رضوان", "refaat": "رفعت",
    "sabry": "صبري", "sadek": "صادق", "shafik": "شفيق", "taha": "طه", "yehia": "يحيى", "yahia": "يحيى",
    "zaghloul": "زغلول", "ezzat": "عزت", "tawfik": "توفيق", "sobhy": "صبحي", "abdelhamid": "عبد الحميد",
    "salem": "سالم", "selim": "سليم", "aly": "علي", "hosny": "حسني", "ghanem": "غانم", "shehata": "شحاتة",
}
_TITLES = {"dr": "د.", "prof": "أ.د."}
_CLINIC_WORDS = [  # longest first
    ("6th of october", "6 أكتوبر"), ("sheikh zayed", "الشيخ زايد"), ("new cairo", "القاهرة الجديدة"),
    ("nasr city", "مدينة نصر"), ("cliniccare", "كلينك كير"), ("downtown", "وسط البلد"), ("heliopolis", "مصر الجديدة"),
    ("maadi", "المعادي"), ("zamalek", "الزمالك"), ("dokki", "الدقي"), ("mohandessin", "المهندسين"),
    ("giza", "الجيزة"), ("cairo", "القاهرة"), ("alexandria", "الإسكندرية"), ("october", "أكتوبر"),
    ("branch", "فرع"), ("clinic", "عيادة"), ("center", "مركز"), ("centre", "مركز"),
]
_STATUS = {"booked": "محجوز", "open": "فاضي", "closed": "مقفول", "cancelled": "ملغي", "completed": "تم",
           "no_show": "ماحضرش", "active": "شغال", "inactive": "موقوف", "rescheduled": "متأجل"}
_WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر",
           "ديسمبر"]

_LATIN = re.compile(r"[A-Za-z]")
# normalized Arabic spelling -> English spellings, for single-word names only ("احمد" -> {"ahmed", "ahmad"})
_SPELLINGS = {}
for _latin, _arabic in _NAMES.items():
    if " " not in _arabic:
        _SPELLINGS.setdefault(normalize(_arabic), set()).add(_latin)


def person(full_name):
    """Arabic spelling of a person's name, or the name unchanged when any part is unknown."""
    if not full_name:
        return full_name
    parts = full_name.replace(".", " ").split()
    out = []
    for index, part in enumerate(parts):
        key = part.lower()
        if index == 0 and key in _TITLES:
            out.append(_TITLES[key])
        elif key in _NAMES:
            out.append(_NAMES[key])
        else:
            return full_name
    return " ".join(out) if any(part not in _TITLES.values() for part in out) else full_name


def latin_spellings(arabic_word):
    return _SPELLINGS.get(normalize(arabic_word), set())


def specialty(name):
    return SPECIALTY_AR.get(name, name) if name else name


def clinic(name):
    if not name:
        return name
    text = name.lower()
    for english, arabic in _CLINIC_WORDS:
        text = re.sub(rf"\b{re.escape(english)}\b", arabic, text)
    return name if _LATIN.search(text) else " ".join(text.split())


def status(value):
    key = getattr(value, "value", value)
    return _STATUS.get(str(key).lower(), str(key))


def day(value):
    """'الاثنين 21 ديسمبر' for a date or an ISO date string."""
    value = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{_WEEKDAYS[value.weekday()]} {value.day} {_MONTHS[value.month - 1]}"


def clock(hhmm):
    """'10:00 ص' / '3:30 م' from 'HH:MM'."""
    hour, minute = int(hhmm[:2]), int(hhmm[3:5])
    suffix = "ص" if hour < 12 else "م"
    return f"{(hour % 12) or 12}:{minute:02d} {suffix}"


def when(date_iso, hhmm):
    return f"{day(date_iso)}، {clock(hhmm)}"
