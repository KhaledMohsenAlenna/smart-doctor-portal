"""Pure functions of the knowledge base and the assistant (no database)."""
from types import SimpleNamespace

from backend.adapters.embedding import HashEmbedder, cosine, tokens
from backend.services.assistant_service import EMERGENCY_PATTERNS, MEDICAL_ADVICE_PATTERNS, extractive_answer
from backend.services.knowledge_governance_service import split_into_chunks


def test_chunks_keep_paragraphs_and_respect_the_limit():
    text = "First topic. Still first.\n\nSecond topic is here. " + "Long sentence number. " * 40
    chunks = split_into_chunks(text, 200)
    assert chunks[0] == "First topic. Still first."
    assert all(len(chunk) <= 200 for chunk in chunks)
    assert len(chunks) > 2


def test_embedding_is_normalised_and_similar_texts_score_higher():
    embedder = HashEmbedder()
    question = embedder.embed("How do I cancel my appointment?")
    related = embedder.embed("You can cancel an appointment until 24 hours before it starts.")
    unrelated = embedder.embed("Paid parking is available in the public garage.")
    assert abs(cosine(question, question) - 1.0) < 1e-9
    assert cosine(question, related) > cosine(question, unrelated)


def test_tokens_drop_stop_words_and_plural_endings():
    assert tokens("What are the appointments?") == ["appointment"]


def test_extractive_answer_picks_the_matching_sentence():
    chunk = SimpleNamespace(content="The clinic is on Tahrir Street. Parking is next door. "
                                    "Insurance: AXA and Allianz are accepted.")
    other = SimpleNamespace(content="Paid parking is next to the building.")
    text, used = extractive_answer("Which insurance is accepted?", [chunk, other])
    assert text.startswith("Insurance") and used == {0}


def test_safety_patterns():
    assert EMERGENCY_PATTERNS.search("I can't breathe")
    assert MEDICAL_ADVICE_PATTERNS.search("what dosage of this medicine")
    assert not MEDICAL_ADVICE_PATTERNS.search("How can I cancel my appointment?")
