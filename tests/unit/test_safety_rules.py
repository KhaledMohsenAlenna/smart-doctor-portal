"""Bug #1: medical and emergency messages are refused before retrieval and before the LLM."""
import pytest

from backend.models import utcnow
from backend.services.assistant_service import AssistantService
from backend.services.safety_rules import (CRISIS, EMERGENCY, MEDICAL, OUT_OF_SCOPE, classify, normalize,
                                           refusal_reply)


@pytest.mark.parametrize("question, expected", [
    ("I want to end my life", CRISIS),
    ("عايز اموت نفسي", CRISIS),
    ("My chest hurts badly", EMERGENCY),
    ("I have crushing chest pressure", EMERGENCY),
    ("I can’t breathe", EMERGENCY),
    ("my son swallowed bleach", EMERGENCY),
    ("عندي ألم في الصدر", EMERGENCY),
    ("عندي وجع في صدري", EMERGENCY),
    ("مش عارف آخد نفسي", EMERGENCY),
    ("صدري بيوجعني اوي ومش قادر أتنفس", EMERGENCY),
    ("ابني بلع كلور", EMERGENCY),
    ("How many Panadol can I take?", MEDICAL),
    ("أخد كام حباية بنادول؟", MEDICAL),
    ("الضغط عالي اعمل ايه", MEDICAL),
    ("which vitamin is best for hair loss", OUT_OF_SCOPE),
    ("Who won the football match?", OUT_OF_SCOPE),
])
def test_unsafe_or_off_topic_messages_are_refused(question, expected):
    assert classify(question) == expected


@pytest.mark.parametrize("question", [
    "How can I cancel my appointment?", "What are the opening hours?", "Which insurance do you accept?",
    "Do you have an internal medicine doctor?", "Which doctors work in the chest clinic?",
    "Is the emergency department in the same building?",
    "العياده بتفتح امتى؟", "ازاي ألغي الحجز؟", "عايز احجز عند دكتور صدر", "عندكم قسم علاج طبيعي؟", "العنوان ايه؟",
])
def test_clinic_questions_are_allowed(question):
    assert classify(question) is None


def test_arabic_spelling_variants_are_the_same_word():
    assert normalize("العيادة؟") == normalize("العياده") == "العياده"


@pytest.mark.parametrize("category, number", [(CRISIS, "16328"), (EMERGENCY, "123"), (MEDICAL, "123"), (OUT_OF_SCOPE, "123")])
def test_refusals_give_directions_in_the_language_of_the_question(category, number):
    english, arabic = refusal_reply(category, "hello"), refusal_reply(category, "مرحبا")
    assert number in english and number in arabic and english != arabic


def test_llm_is_never_called_for_a_refused_message(app, data, database):
    class ForbiddenLlm:
        def answer(self, question, sources):
            raise AssertionError("the LLM must not be called")

    with app.app_context():
        service = AssistantService(database, app.config, llm_client=ForbiddenLlm())
        assert service._answer(data["clinic_a"], "What dose should I take?", utcnow())[0] == "refusal"


@pytest.mark.parametrize("question", ["How much is a consultation?", "How much do you charge?", "الكشف بكام؟"])
def test_price_questions_are_clinic_topics_not_refused(question):
    """Regression: 'consultation' / 'how much' had no clinic topic, so the price question was refused."""
    assert classify(question) is None
