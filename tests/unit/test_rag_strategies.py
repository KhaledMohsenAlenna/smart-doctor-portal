"""RAG pieces added in Phase 5: embedding Strategy selection, Gemini REST adapter, LLM auto-fallback chain and
retrieval that never compares vectors made by two different strategies (network always mocked)."""
import io
import json

import pytest

from backend.adapters import embedding, llm_client
from backend.adapters.embedding import (HASH_STRATEGY, GeminiEmbedder, HashEmbedder, OpenAIEmbedder, build_embedder,
                                        strategy_of, tag)
from backend.adapters.llm_client import FallbackLlmClient, GeminiClient, GroqClient, build_llm_client
from backend.models import Actor
from backend.models.exceptions import LlmUnavailableException
from backend.services.knowledge_governance_service import KnowledgeGovernanceService

SOURCES = ["The clinic is open Sunday to Thursday from 9:00 to 17:00."]


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def reply(body):
    return FakeResponse(json.dumps(body).encode())


# ---------- Strategy selection ----------
def test_default_strategy_is_the_offline_hash_embedder():
    assert isinstance(build_embedder({}), HashEmbedder)
    assert build_embedder({}).name == HASH_STRATEGY


def test_semantic_strategy_without_a_usable_key_falls_back_to_hash():
    assert isinstance(build_embedder({"EMBEDDING_BACKEND": "gemini"}), HashEmbedder)
    assert isinstance(build_embedder({"EMBEDDING_BACKEND": "openai", "OPENAI_API_KEY": "replace_with_key"}),
                      HashEmbedder)


def test_semantic_strategies_are_selected_by_config():
    gemini = build_embedder({"EMBEDDING_BACKEND": "gemini", "GEMINI_API_KEY": "k",
                             "EMBEDDING_MODEL": "sentence-transformers/all-MiniLM-L6-v2"})
    assert isinstance(gemini, GeminiEmbedder) and gemini.model == "gemini-embedding-001" and gemini.semantic
    openai = build_embedder({"EMBEDDING_BACKEND": "openai", "OPENAI_API_KEY": "k"})
    assert isinstance(openai, OpenAIEmbedder) and openai.name == "openai:text-embedding-3-small:384"


def test_embedding_ref_remembers_the_strategy():
    assert strategy_of(tag("doc:1:v1:chunk:0", "gemini:gemini-embedding-001:384")) == "gemini:gemini-embedding-001:384"
    assert strategy_of("doc:1:v1:chunk:0") == HASH_STRATEGY  # rows written before Phase 5


def test_gemini_embedder_sends_384_dimension_request(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"], seen["body"] = request.full_url, json.loads(request.data)
        seen["key"] = request.get_header("X-goog-api-key")
        return reply({"embedding": {"values": [3.0, 4.0] + [0.0] * 382}})

    monkeypatch.setattr(embedding.urllib.request, "urlopen", fake_urlopen)
    vector = GeminiEmbedder("test-key", "gemini-embedding-001").embed_query("When do you open?")
    assert seen["url"].endswith("/models/gemini-embedding-001:embedContent")
    assert seen["body"]["outputDimensionality"] == 384 and seen["body"]["taskType"] == "RETRIEVAL_QUERY"
    assert seen["key"] == "test-key"
    assert vector[:2] == [0.6, 0.8]  # L2-normalised


def test_remote_embedder_failure_raises_unavailable(monkeypatch):
    monkeypatch.setattr(embedding.urllib.request, "urlopen", lambda request, timeout: reply({"data": []}))
    with pytest.raises(LlmUnavailableException):
        OpenAIEmbedder("k", "text-embedding-3-small").embed("hello")


# ---------- Gemini REST adapter + chain ----------
def test_gemini_client_uses_rest_generate_content(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"], seen["body"] = request.full_url, json.loads(request.data)
        return reply({"candidates": [{"content": {"parts": [{"text": "Open 9:00 to 17:00 [1]."}]}}]})

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", fake_urlopen)
    answer = GeminiClient("k", "gemini-2.5-flash", 5).answer("When?", SOURCES)
    assert answer == "Open 9:00 to 17:00 [1]."
    assert seen["url"].endswith("/models/gemini-2.5-flash:generateContent")
    assert "NOT_IN_SOURCES" in seen["body"]["systemInstruction"]["parts"][0]["text"]


def test_gemini_403_billing_error_raises_unavailable(monkeypatch):
    import urllib.error

    def fail(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 403, "free tier not available", {}, None)

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", fail)
    with pytest.raises(LlmUnavailableException):
        GeminiClient("k", "gemini-2.5-flash", 5).answer("q", SOURCES)


def test_placeholder_primary_key_falls_through_to_a_working_provider():
    """The bug found in review: LLM_PROVIDER=groq with a template key used to disable the LLM entirely."""
    client = build_llm_client({"LLM_PROVIDER": "groq", "GROQ_API_KEY": "gsk_replace_with_your_key",
                               "LLM_FALLBACK_PROVIDER": "openai", "OPENAI_API_KEY": "replace_me",
                               "GEMINI_API_KEY": "real-looking-key"})
    assert isinstance(client, GeminiClient)


def test_auto_fallback_appends_remaining_providers_and_can_be_disabled():
    config = {"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k", "GEMINI_API_KEY": "k2"}
    chain = build_llm_client(config)
    assert isinstance(chain, FallbackLlmClient) and [c.provider for c in chain.clients] == ["groq", "gemini"]
    assert isinstance(build_llm_client({**config, "LLM_AUTO_FALLBACK": False}), GroqClient)


# ---------- retrieval never mixes strategies ----------
class FakeSemantic(HashEmbedder):
    """A 'semantic' strategy for tests: same vectors as hash, different name."""
    semantic = True
    name = "fake:semantic:384"
    model = "fake"
    fail = False

    def embed_query(self, text):
        if self.fail:
            raise LlmUnavailableException()
        return self.embed(text)


def _publish(service, admin_actor, title, content):
    document = service.ingest_document(admin_actor, {"title": title, "content": content})
    return service.publish_document(admin_actor, document.document_id)


def test_semantic_strategy_is_used_when_every_chunk_matches(app, database, data):
    with app.app_context():
        service = KnowledgeGovernanceService(database, app.config)
        service._embedder = FakeSemantic()
        _publish(service, Actor.of(*data["admin"]), "Opening hours", "The clinic is open from 9:00 to 17:00.")
        results = service.retrieve(data["clinic_a"], "When is the clinic open?", min_score=0.0)
        assert results and strategy_of(results[0][1].embedding_ref) == "fake:semantic:384"


def test_semantic_api_down_at_question_time_uses_lexical_scoring(app, database, data):
    with app.app_context():
        service = KnowledgeGovernanceService(database, app.config)
        service._embedder = FakeSemantic()
        _publish(service, Actor.of(*data["admin"]), "Opening hours", "The clinic is open from 9:00 to 17:00.")
        service._embedder.fail = True
        results = service.retrieve(data["clinic_a"], "When is the clinic open?", min_score=0.1)
        assert results and "9:00" in results[0][1].content
