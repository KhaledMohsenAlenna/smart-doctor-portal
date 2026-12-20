"""Typo-tolerant and noisy-speech reading of questions (no database needed)."""
from backend.adapters.text_normalizer import correct, normalize, tokens
from backend.services.query_understanding import detect_intent, understand


def test_arabic_letter_variants_and_spaces_normalise_to_one_spelling():
    assert normalize("  العيادة   مفتوحة؟ ") == normalize("العياده مفتوحه")
    assert normalize("أحجز إلغاء آخر") == "احجز الغاء اخر"
    assert normalize("مُوعِد") == "موعد"  # tashkeel removed


def test_common_english_typos_are_corrected():
    text, corrections, ambiguous = correct("how do i cancle my apointment", {"policy"})
    assert "cancel" in text.split() and "appointment" in text.split()
    assert ("cancle", "cancel") in corrections and not ambiguous


def test_shorthand_and_stt_slips():
    text, corrections, _ = correct("dr appt tmrw")
    assert text == "doctor appointment tomorrow" and len(corrections) == 3


def test_clinic_vocabulary_fixes_domain_words():
    text, _, _ = correct("is there parkin near the clinc", {"parking", "garage"})
    assert "parking" in text.split() and "clinic" in text.split()


def test_known_words_numbers_and_stop_words_are_left_alone():
    text, corrections, ambiguous = correct("What are the hours on 12 May", {"hours"})
    assert corrections == [] and ambiguous == [] and text == "what are the hours on 12 may"


def test_ambiguous_word_is_not_guessed():
    # "parcing" is as close to "parking" as to "pricing": two different meanings, so nothing is changed
    text, corrections, ambiguous = correct("what about parcing", {"pricing"})
    assert "parcing" in text.split() and ambiguous == ["parcing"] and corrections == []


def test_arabic_typo_meets_the_same_concept():
    text, _, _ = correct("العيادة بتفتح امتي", set())
    assert set(tokens(text)) >= {"clinic", "open"}


def test_intent_and_doctor_detection():
    assert detect_intent("I want to cancel my booking") == "cancel"
    assert detect_intent("ممكن اغير ميعاد الحجز") == "reschedule"
    assert detect_intent("احجز مع دكتور") == "book"
    reading = understand("is dr yousef free", {"yousef", "hassan"}, {"yousef hassan": "Yousef Hassan"})
    assert reading.doctor_name == "Yousef Hassan" and reading.intent == "find_doctor"


def test_understanding_reports_what_changed():
    reading = understand("cancle my apointment")
    assert reading.changed and reading.interpreted_as == "cancel my appointment"
    assert understand("cancel my appointment").interpreted_as is None


def test_phrases_map_to_their_clinic_meaning():
    # "مواعيد العيادة" asks for opening hours, "how much" asks for a price
    assert "open" in tokens("مواعيد العيادة ايه؟") and "appointment" not in tokens("مواعيد العيادة ايه؟")
    assert "price" in tokens("How much is a consultation?")
    assert tokens("عايز احجز معاد مع دكتور") == ["book", "appointment", "doctor"]
