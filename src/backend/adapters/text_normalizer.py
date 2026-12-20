"""AR/EN text normalisation shared by the safety gate and retrieval.

normalize(): one spelling per word. tokens(): content words mapped to shared AR/EN concepts, so
"العياده بتفتح امتى؟" and "When does the clinic open?" meet on the same tokens without a model.
"""
import re
import unicodedata

_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي", "ـ": "",
                          **{chr(0x660 + digit): str(digit) for digit in range(10)}})
_MARKS = re.compile(r"[\u064b-\u065f\u0670]")  # tashkeel
_LONG_REPEAT = re.compile(r"([^\W\d])\1{2,}")  # "اوووي" -> "اوي", digits untouched
_ARABIC = re.compile(r"[\u0621-\u064a]")
_ARABIC_PREFIX = re.compile(r"^(?:[وفبك]?ال|لل)(?=\w{3})")

STOP_WORDS = set((
    "a an the is are was were be to of and or in on at for by with from it its this that these those i you we my your "
    "our me do does did can could will would should how what when which who please there any have has about if so as into "
    "في من علي عن الي ايه ازاي ازي هل انا انت انتو احنا لو يا عند عندكم عندي ان او و مع ده دي دا هو هي كام كم امتي متي "
    "ممكن عايز عايزه عاوز عاوزه محتاج اريد لما كيف ما ماذا هذا هذه التي الذي يوم اي فيه").split())

# canonical token: every spelling (already normalised, without the article) that means the same for a clinic FAQ
_CONCEPTS = {
    "appointment": "appointments booking bookings موعد معاد ميعاد مواعيد حجز حجزي معادي موعدي كشف",
    "book": "احجز يحجز نحجز حجزت",
    "cancel": "cancels cancelled canceled cancelling canceling cancellation الغي الغاء الغيه يلغي هلغي اكنسل كنسل",
    "reschedule": "rescheduled rescheduling reschedules اجل ااجل تاجيل اغير تغيير",
    "open": "opening opens فاتح فاتحه فاتحين تفتح بتفتح يفتح بيفتح بتفتحوا مفتوح مفتوحه تفتحوا شغال شغاله شغالين",
    "close": "closed closes closing بتقفل تقفل يقفل بيقفل بتقفلوا قافل قافلين مغلق مغلقه",
    "hour": "hours ساعه ساعات",
    "clinic": "clinics عياده عيادات عيادتكم",
    "location": "located address where directions عنوان عنوانكم فين مكان مكانكم موقع اين",
    "insurance": "insured تامين تامينات",
    "accept": "accepts accepted accepting بتقبلوا تقبلوا بتقبل تقبل بيقبل بتاخدوا بتاخد تاخدوا",
    "card": "cards كارت كروت بطاقه بطاقات",
    "price": "prices cost costs fee fees much سعر اسعار تكلفه رسوم بكام",
    "pay": "payment payments paying cash كاش دفع ادفع الدفع",
    "parking": "park ركنه اركن جراج باركينج",
    "phone": "telephone تليفون تليفونكم هاتف رقم",
    "doctor": "doctors دكتور دكتوره دكاتره طبيب اطباء",
    "late": "اتاخرت متاخر تاخير اتاخر",
    "arrive": "arriving arrival اوصل وصول اجي",
    "friday": "جمعه", "saturday": "سبت", "sunday": "احد", "thursday": "خميس", "holiday": "holidays اجازه اجازات عطله",
    "document": "documents ورق اوراق مستندات", "reception": "استقبال", "wheelchair": "wheelchairs كرسي",
    "password": "passwords باسورد الباسورد", "wifi": "واي واىفاي وايفاي", "refund": "refunds استرداد", "language": "languages لغه لغات",
}
_CANONICAL = {variant: concept for concept, variants in _CONCEPTS.items() for variant in variants.split()}


# Present in almost every clinic document, so they prove nothing about the topic.
GENERIC = {"clinic", "appointment", "doctor", "book", "hour"}


def topics(text):
    """(known concepts, other words) that a source must mention to count as evidence."""
    words = set(tokens(text)) - GENERIC
    return words & set(_CONCEPTS), words - set(_CONCEPTS)


def is_arabic(text):
    return bool(_ARABIC.search(text or ""))


def normalize(text):
    """One spelling per word: أ/إ/آ=ا, ة=ه, ى=ي, western digits, no tashkeel, no punctuation."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = _MARKS.sub("", text).translate(_LETTERS)
    text = re.sub(r"['’‘`]", "", text)  # can't -> cant
    text = re.sub(r"[^\w\s]|_", " ", text)
    return " ".join(_LONG_REPEAT.sub(r"\1", text).split())


def _stem(word):
    if _ARABIC.search(word):
        return _ARABIC_PREFIX.sub("", word)
    for suffix in ("ations", "ation", "ing", "led", "ed", "es", "s"):
        if len(word) > len(suffix) + 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


# Phrases whose meaning is not the sum of their words (matched on normalize()d text, article already kept).
# "مواعيد العيادة" asks for opening hours, not for appointments.
_PHRASES = (
    (re.compile(r"\b(ال)?(مواعيد|ميعاد|معاد) (ال)?(عياده|عيادات|شغل|عمل|فتح)\w*"), "opening hours"),
    (re.compile(r"\bhow much\b"), "price"),
)


def tokens(text):
    words = []
    text = normalize(text)
    for pattern, meaning in _PHRASES:
        text = pattern.sub(meaning, text)
    for word in text.split():
        if word in _CANONICAL:
            words.append(_CANONICAL[word])
            continue
        if word in STOP_WORDS or len(word) < 2:
            continue
        stem = _stem(word)
        if stem not in STOP_WORDS:
            words.append(_CANONICAL.get(stem, stem))
    return words


# ---------- typo-tolerant / noisy-speech understanding ----------
# Shorthand and frequent speech-to-text slips, written after normalize() (so Arabic letter variants are already one).
SHORTHAND = {
    "dr": "doctor", "doc": "doctor", "appt": "appointment", "appts": "appointments", "apt": "appointment",
    "resched": "reschedule", "info": "information", "pls": "please", "plz": "please", "tmrw": "tomorrow",
    "tomoro": "tomorrow", "wanna": "want", "gonna": "going", "ad": "add",
    "د": "دكتور", "دكتوراه": "دكتوره", "الدكتوراه": "دكتوره", "معادي": "موعدي",
}
FUZZY_CUTOFF = 0.8      # difflib ratio a word needs to be corrected
AMBIGUITY_MARGIN = 0.03  # two candidates this close to each other -> ambiguous, leave the word unchanged
MIN_FUZZY_LENGTH = 4


# Words of admin / write requests, so their typos are fixed before the admin-intent check.
ADMIN_TERMS = set((
    "add create remove delete deactivate activate reactivate disable edit update modify rename assign publish unpublish "
    "doctor doctors specialty specialties department departments clinic clinics shift shifts document documents policy").split())


def base_vocabulary():
    """Every spelling the concept table knows, the concept names themselves, and admin-request words."""
    return set(_CANONICAL) | set(_CONCEPTS) | ADMIN_TERMS


def _meaning(word):
    """Two spellings that map to the same concept are not ambiguous."""
    stem = _stem(word)
    return _CANONICAL.get(word) or _CANONICAL.get(stem) or stem


def correct(text, vocabulary=None):
    """Fix typos and speech-to-text slips word by word, against `vocabulary` (normalised words).

    Returns (corrected_text, corrections, ambiguous):
      corrections: [(heard, used)] for every word that was changed
      ambiguous:   words with two equally good, different candidates; they are left unchanged
    Numbers, stop words, short words and words already in the vocabulary are never changed.
    """
    from difflib import SequenceMatcher, get_close_matches

    vocabulary = set(vocabulary or ()) | base_vocabulary()
    pool = [word for word in vocabulary if len(word) >= MIN_FUZZY_LENGTH - 1]
    output, corrections, ambiguous = [], [], []
    for word in normalize(text).split():
        if word in SHORTHAND:
            output.append(SHORTHAND[word])
            corrections.append((word, SHORTHAND[word]))
            continue
        if (word in vocabulary or word in STOP_WORDS or len(word) < MIN_FUZZY_LENGTH or any(ch.isdigit() for ch in word)
                or _stem(word) in vocabulary):
            output.append(word)
            continue
        candidates = get_close_matches(word, pool, n=3, cutoff=FUZZY_CUTOFF)
        if not candidates:
            output.append(word)
            continue
        best = candidates[0]
        best_ratio = SequenceMatcher(None, word, best).ratio()
        rivals = [other for other in candidates[1:]
                  if best_ratio - SequenceMatcher(None, word, other).ratio() < AMBIGUITY_MARGIN
                  and _meaning(other) != _meaning(best)]
        if rivals:
            ambiguous.append(word)
            output.append(word)
            continue
        if word.isascii() and _CANONICAL.get(best):
            best = _CANONICAL[best]  # "cancle" -> "cancel", not the variant "canceled"
        output.append(best)
        corrections.append((word, best))
    return " ".join(output), corrections, ambiguous
