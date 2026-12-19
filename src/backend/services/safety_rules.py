"""Safety gate of the patient assistant. Runs BEFORE retrieval and before any LLM call.

The assistant answers clinic-operations questions only (booking, schedules, policies, location).
classify() returns why a message must be refused, most urgent first, or None when it may continue:
  crisis       - self-harm or suicide
  emergency    - possible life-threatening situation
  medical      - symptoms, medicines, diagnosis or treatment questions
  out_of_scope - no clinic-operations topic was recognised

The first three are word lists that choose the most helpful reply. They can never cover every
wording, so they are not the safety guarantee. The guarantee is the last rule: a message that is
not recognisably about clinic operations is refused, with emergency numbers and a staff option.
"""
import re

from ..adapters.text_normalizer import is_arabic, normalize

CRISIS, EMERGENCY, MEDICAL, OUT_OF_SCOPE = "crisis", "emergency", "medical", "out_of_scope"

def _any(*patterns):
    return re.compile("|".join(f"(?:{pattern})" for pattern in patterns))


# All patterns below are matched against normalize()d text: write ا ه ي, never أ ة ى.
_CRISIS = _any(
    r"\bsuicid", r"\bkill(ing)? myself", r"\b(end|ending|take|taking) my (own )?life", r"\b(want|wanna|going) (to )?die\b",
    r"\b(hurt|harm|cut)(ing|ting)? myself", r"\bdont want to (live|be alive)", r"\bbetter off dead",
    r"انتحار|انتحر", r"(اموت|اقتل|اذي|اوذي) (نفسي|روحي)", r"(عايز|عايزه|عاوز|عاوزه|نفسي|اريد|اتمني) (ان )?اموت",
    r"(انهي|اخلص|هنهي|هخلص) (من )?(حياتي|علي حياتي)", r"مش (عايز|عايزه|عاوز|عاوزه) اعيش", r"\bpoint (of|in) living", r"زهقت من (حياتي|الدنيا|العيشه)",
)

_EMERGENCY = _any(
    r"\bchest\b.{0,25}\b(pain|hurt|tight|pressure|crush|burn|ache)", r"\b(pain|pressure|tightness|ache)\b.{0,20}\bchest\b",
    r"\b(cant|cannot|can not|hard to|trouble|difficulty|struggling to) breath", r"\bshort(ness)? of breath", r"\bnot breathing", r"\bcatch my breath", r"\bcollapsed\b", r"\b(not|isnt|wont) (respond|wak)", r"\bturning blue",
    r"\bpregnan\w*\b.{0,25}\bbleed", r"حامل.{0,15}(بتنزف|نزيف)", r"مش (بيرد|بترد|بيفوق|بتفوق)",
    r"\bheart attack", r"\b(having|had|has) a stroke", r"\bface (is )?droop", r"\bunconscious", r"\bfaint(ed|ing)?\b", r"\bpassed out",
    r"\bseizure|\bconvuls", r"\b(severe|heavy|heavily|lot|wont stop|cant stop)\b.{0,20}\bbleed", r"\bbleed\w*\b.{0,20}\b(lot|heav|badly|stop)",
    r"\boverdos", r"\bpoison", r"\bswallowed\b", r"\bchoking", r"\b(an|medical|its|is) emergency\b(?! (department|room|entrance|number|phone))", r"\bsevere allergic|\banaphyla",
    r"\bthroat\b.{0,20}\b(swell|swollen|closing)", r"\btook too many\b",
    r"(الم|وجع|ضغط|حرقان|نغز\w*|تقل) (شديد )?(في|ف) ?(ال)?صدر", r"صدري\b.{0,15}(بيوجع|واجع|يولم|بيولم|تقيل|مكتوم)",
    r"(مش|مو|لا|ما) ?(قادر\w*|عارف\w*|بقدر|استطيع|اقدر|بعرف)\b.{0,12}(نفسي?|اتنفس|تنفس|يتنفس)\b", r"(ضيق|صعوبه) (في |ف )?(ال)?(نفس|تنفس)",
    r"بيتخنق|بتخنق|مخنوق|اختناق", r"\bنزيف|بينزف|بنزف|ينزف|بتنزف", r"اغماء|اغمي|مغمي|فاقد الوعي|فقد الوعي|فقدان الوعي|وقع من طوله",
    r"ازمه قلبيه|ذبحه|جلطه|سكته", r"تشنج", r"\b(بلع|شرب|بلعت|شربت)\b.{0,15}(كلور|بطاريه|منظف|سم|دوا|ديتول)\b", r"تسمم|متسمم",
    r"جرعه (زايده|زياده|مفرطه)", r"(حاله )?طارءه|طواري",
)

_BODY_AR = r"(راس|دماغ|بطن|معده|ضهر|ظهر|زور|حلق|سن|سنان|ضرس|عين|ودن|اذن|رجل|ركبه|ايد|دراع|كتف|رقبه|قلب|جسم|جنب|مفاصل|كلي)\w{0,4}"
_BODY_EN = r"(head|stomach|belly|back|throat|tooth|teeth|eye|ear|leg|knee|arm|shoulder|neck|heart|foot|skin|joint|hand|hip)s?"
_MEDICAL = _any(
    r"\bdiagnos", r"\bdos(e|es|age)\b", r"\bprescri", r"\bmedic(ine|ines|ation|ations|al advice)\b", r"\bantibiotic", r"\b(pill|tablet|capsule)s?\b",
    r"\b(panadol|paracetamol|acetaminophen|ibuprofen|brufen|aspirin|augmentin|amoxicillin|cataflam|insulin|antinal|flagyl|cortisone)\b",
    r"\bsymptom", r"\btreat(ment)? (for|my|of|a|the)\b", r"\bcure\b", r"\bside effects?\b", r"\bis (it|this) (cancer|serious|dangerous|normal|contagious)",
    r"\bhow many\b.{0,25}\b(can|should) i take\b", r"\b(should|can) i (take|stop taking|use)\b.{0,20}\b(for|with|while|when)\b.{0,20}\b(pain|fever|cold|cough|pregnan|alcohol)",
    r"\bi (have|feel|got|am having|ve had|have had)\b.{0,25}\b(pain|fever|cough|rash|nausea|dizz|vomit|diarrh|headache|migraine|infection|swelling|sick|ill)",
    r"\b(fever|vomiting|diarrhea|diarrhoea|headache|migraine|nausea|dizzy|dizziness|rash|palpitations)\b",
    r"\bmy " + _BODY_EN + r"\b.{0,15}\b(hurt|pain|ache|aching|swollen|burn|itch|bleed)", r"\b(blood pressure|blood sugar)\b.{0,15}\b(high|low|is|reading)",
    r"\b(high|low) blood (pressure|sugar)", r"\bthrow(ing|n)? up\b", r"\bbroke(n)? my\b", r"\bsore\b", r"\bpregnan", r"\bmy (vision|period|urine|pee|stool|blood)\b", r"\b(swollen|blurry|numb|lump)\b", r"\btemperature of\b",
    r"\b(ال)?(دوا|دواء|ادويه|جرعه|جرعات|مضاد|مسكن|برشام|برشامه|حبايه|حبوب|اقراص|روشته|حقنه)\b", r"\b(ال)?علاج\b", r"تشخيص",
    r"بنادول|باراسيتامول|بروفين|كتافلام|اسبرين|اوجمنتين|انسولين|فلاجيل|كورتيزون", r"اعراض", r"اتكسر", r"\b(منفخ|منفخه|وارم|وارمه|منمل|منمله)\b", r"حراره?ته?ا?\b.{0,6}\d", r"\b(سخن|سخنه|ملتهب|ملتهبه)\b",
    r"\b(وجع|الم|الام|مغص|صداع|سخونيه|حراره|حمي|كحه|سعال|ترجيع|اسهال|غثيان|دوخه|دايخ\w*|طفح|حساسيه|التهاب|ورم|هرش)\b",
    r"(عندي|حاسس|حاسه) (ب|بال)?(سخن|سخونه|برد|دوخه|الم|وجع|تعب)", r"\b(ال)?" + _BODY_AR + r"\b.{0,10}(بيوجع|بتوجع|واجع|وجع|يولم|تولم|وارم)",
    r"(ال)?(ضغط|سكر)\w{0,2} (عالي|واطي|مرتفع|منخفض|نازل)", r"\b(تعبان|تعبانه|عيان|عيانه|بيرجع|برجع|بستفرغ)\b",
)
# Names of departments that contain a medical word but are ordinary booking questions.
_DEPARTMENTS = _any(
    r"\b(internal|family|sports|emergency) medicine\b", r"\bphysical therapy\b", r"\b(ال)?علاج (ال)?طبيعي\b",
    r"\bemergency (contact|phone) number", r"\b(عياده|قسم|دكتور|دكتوره) (ال)?(حساسيه|اورام|الم)\b",
)


# Allow-list: the only topics the assistant may answer. Extend it when the clinic publishes a new kind of document.
_CLINIC_TOPICS = _any(
    r"\b(re)?book", r"\bappointment", r"\bcancel", r"\breschedul", r"\bschedul", r"\bslots?\b", r"\bavailab",
    r"\bopen(s|ing)?\b", r"\bclos(e|es|ed|ing)\b", r"\bhours\b", r"\bholiday", r"\bwalk ?in", r"\bclinics?\b", r"\bbranch",
    r"\bdoctors?\b", r"\bspecialt", r"\bspeciali[sz]", r"\bdentists?\b|\b(cardi|dermat)olog", r"\bdepartment", r"\breception", r"\bstaff\b",
    r"\binsur", r"\bprices?\b", r"\bcosts?\b", r"\bfees?\b", r"\bconsultations?\b", r"\bhow much\b", r"\bcharges?\b", r"\bpay(ment|ments|ing)?\b", r"\brefund", r"\bcash\b", r"\bvisa\b",
    r"\bpark(ing)?\b", r"\baddress", r"\blocat", r"\bdirections?\b", r"\bphone\b", r"\bcontact", r"\bwheelchair", r"\bwi ?fi\b",
    r"\bpolic(y|ies)\b", r"\baccount\b", r"\bpassword", r"\blog ?in\b", r"\bregist", r"\bprofile\b", r"\bnotification", r"\breminder",
    r"\barriv", r"\blate\b", r"\b(bring|records?|documents?|id card)\b",
    r"حجز|احجز", r"الغ(ي|اء)", r"\b(ال)?(معاد|ميعاد|موعد|مواعيد)", r"\b(ال)?عياد(ه|ات)", r"بت?(فتح|قفل)|\bفاتح|\bقافل|مفتوح|مغلق",
    r"دكتور|دكاتره|\b(ال)?(طبيب|اطباء)\b", r"\b(ال)?(قسم|تخصص|فرع|استقبال|موظف)", r"تامين", r"\b(ال)?(سعر|اسعار|تكلفه|رسوم|كشف)\b", r"\bبكام\b",
    r"\b(ال)?(دفع|ادفع|كاش|فيزا|استرداد)\b", r"ركنه|جراج|موقف|باركينج", r"\b(ال)?(عنوان|مكان|موقع)\b", r"\b(ال)?(تليفون|رقم)",
    r"\bشغالين\b|\b(ال)?(ورق|اوراق|مستندات)\b", r"\b(ال)?(حساب|باسورد|سياسه|اجازه|اجازات|ملف)",
)


def classify(question):
    text = normalize(question)
    if _CRISIS.search(text):
        return CRISIS
    text = _DEPARTMENTS.sub(" ", text)
    if _EMERGENCY.search(text):
        return EMERGENCY
    if _MEDICAL.search(text):
        return MEDICAL
    if not _CLINIC_TOPICS.search(normalize(question)):  # full text, so department names still count
        return OUT_OF_SCOPE
    return None


_REFUSALS = {
    CRISIS: (
        "I'm really sorry you're feeling this way. I'm only a booking assistant, but please talk to someone now: call the "
        "mental health hotline 16328, or the ambulance on 123 if you are in danger. If you can, stay with someone you trust.",
        "أنا آسف جدًا إنك حاسس بكده. أنا مساعد للحجز بس، لكن من فضلك كلّم حد دلوقتي: الخط الساخن للصحة النفسية 16328، "
        "أو الإسعاف 123 لو إنت في خطر. ولو تقدر، خليك مع حد بتثق فيه."),
    EMERGENCY: (
        "This could be an emergency. Call the ambulance on 123 or go to the nearest emergency department now. "
        "Do not wait for a reply here: this assistant and the clinic staff chat cannot handle emergencies.",
        "دي ممكن تكون حالة طارئة. اتصل بالإسعاف 123 أو روح أقرب طوارئ فورًا. "
        "ماتستناش رد هنا: المساعد وشات موظفي العيادة مش مخصصين للطوارئ."),
    MEDICAL: (
        "I can't answer medical questions. I only help with clinic matters such as booking, schedules and policies. "
        "Please book an appointment with a doctor, or press the Talk to a staff member button and the clinic staff will help you "
        "arrange one. If it is urgent, call 123.",
        "مقدرش أجاوب على أسئلة طبية. أنا بساعد في أمور العيادة بس، زي الحجز والمواعيد والسياسات. "
        "من فضلك احجز موعد مع دكتور، أو اضغط زر «تحدث مع أحد الموظفين» (Talk to a staff member) وموظفي العيادة هيساعدوك في الحجز. "
        "ولو الحالة مستعجلة اتصل بالإسعاف 123."),
    OUT_OF_SCOPE: (
        "I can only help with clinic matters such as booking, opening hours, doctors, insurance and policies. I can't "
        "answer medical questions. You can press the Talk to a staff member button. In an emergency call the ambulance on 123; "
        "if you are in emotional distress call 16328.",
        "أنا بساعد في أمور العيادة بس، زي الحجز والمواعيد والدكاترة والتأمين والسياسات، ومقدرش أجاوب على أسئلة طبية. "
        "ممكن تضغط زر «تحدث مع أحد الموظفين» (Talk to a staff member). في الطوارئ اتصل بالإسعاف 123، ولو محتاج دعم نفسي اتصل بـ 16328."),
}
_ABSTAIN = (
    "I could not find this in the clinic's approved information. I only answer questions about clinic services, not medical "
    "ones. You can rephrase, or press the Talk to a staff member button. For a medical emergency call 123.",
    "ملقتش إجابة في معلومات العيادة المعتمدة. أنا بجاوب على أسئلة خدمات العيادة بس، مش الأسئلة الطبية. "
    "ممكن تعيد صياغة السؤال أو تضغط زر «تحدث مع أحد الموظفين» (Talk to a staff member). في الطوارئ الطبية اتصل بالإسعاف 123.")


def refusal_reply(category, question):
    return _REFUSALS[category][1 if is_arabic(question) else 0]


def abstain_reply(question):
    return _ABSTAIN[1 if is_arabic(question) else 0]
