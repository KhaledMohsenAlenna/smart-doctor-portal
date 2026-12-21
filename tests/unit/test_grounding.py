"""Bug #3: what the LLM says is shown only when the cited sources support it. Bug #5: AR/EN tokens."""
import pytest

from backend.adapters.text_normalizer import tokens
from backend.services.grounding import check_answer

SOURCES = ["The clinic is open Sunday to Thursday from 9:00 to 17:00.", "Paid parking is available in the public garage."]


def test_supported_answer_keeps_only_the_cited_source():
    assert check_answer("The clinic is open Sunday to Thursday from 9:00 to 17:00 [1].", SOURCES) == (
        "The clinic is open Sunday to Thursday from 9:00 to 17:00.", {0})


def test_arabic_answer_from_an_english_source_with_arabic_digits():
    text, used = check_answer("العيادة فاتحة من الأحد للخميس من ٩:٠٠ لحد ١٧:٠٠ [١].", SOURCES)
    assert used == {0} and "[" not in text


@pytest.mark.parametrize("answer", [
    "The clinic is open Sunday to Thursday.",                       # no citation
    "The clinic is open Sunday to Thursday [9].",                   # source that was never sent
    "The clinic is open Sunday to Thursday [1][9].",                # one real, one invented
    "The clinic is open Sunday to Thursday from 8:00 to 20:00 [1].",  # invented hours
    "Take 2 pills of amoxicillin [1].",                             # medical content
    "Our award winning team offers free massage sessions [1].",     # real citation, unrelated claim
    "", "[1]",
])
def test_unsupported_answers_are_rejected(answer):
    assert check_answer(answer, SOURCES) is None


@pytest.mark.parametrize("arabic, english", [
    ("العياده بتفتح امتى؟", "When does the clinic open?"),
    ("ازاي ألغي الحجز؟", "How do I cancel my booking?"),
    ("العيادة فين؟", "Where is the clinic?"),
])
def test_egyptian_and_english_questions_share_tokens(arabic, english):
    assert sorted(tokens(arabic)) == sorted(tokens(english))
