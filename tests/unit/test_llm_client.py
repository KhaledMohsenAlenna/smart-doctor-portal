"""LLM provider selection, Groq request handling (network mocked) and the extractive fallback."""
import io
import json
import urllib.error

import pytest

from backend.adapters import llm_client
from backend.adapters.llm_client import (DEFAULT_GROQ_MODEL, FallbackLlmClient, GroqClient, build_llm_client)
from backend.models.exceptions import LlmUnavailableException
from backend.services.assistant_service import AssistantService

SOURCES = ["The clinic is open Sunday to Thursday from 9:00 to 17:00."]


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def groq_reply(text):
    return FakeResponse(json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]}).encode())


# ---------- selection ----------
def test_no_key_means_no_client():
    assert build_llm_client({}) is None
    assert build_llm_client({"LLM_PROVIDER": "groq"}) is None


def test_provider_none_disables_llm_even_with_keys():
    assert build_llm_client({"LLM_PROVIDER": "none", "GROQ_API_KEY": "k", "GEMINI_API_KEY": "k"}) is None


def test_unknown_provider_falls_back_to_extractive():
    assert build_llm_client({"LLM_PROVIDER": "other", "GROQ_API_KEY": "k"}) is None


def test_groq_key_selects_groq_with_default_model():
    client = build_llm_client({"GROQ_API_KEY": "test-key"})
    assert isinstance(client, GroqClient)
    assert client.model == DEFAULT_GROQ_MODEL


def test_llm_model_overrides_the_groq_model():
    client = build_llm_client({"LLM_PROVIDER": "groq", "GROQ_API_KEY": "k", "LLM_MODEL": "openai/gpt-oss-120b"})
    assert client.model == "openai/gpt-oss-120b"


def test_fallback_provider_builds_a_chain(monkeypatch):
    class FakeGemini:
        provider = "gemini"

        def __init__(self, api_key, model, timeout):
            self.model = model

    monkeypatch.setattr(llm_client, "GeminiClient", FakeGemini)
    client = build_llm_client({"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "gemini", "GROQ_API_KEY": "k",
                               "GEMINI_API_KEY": "k", "LLM_MODEL": "openai/gpt-oss-120b",
                               "GEMINI_MODEL": "gemini-model"})
    assert isinstance(client, FallbackLlmClient)
    assert [c.provider for c in client.clients] == ["groq", "gemini"]
    assert client.clients[1].model == "gemini-model"  # LLM_MODEL belongs to the primary only


def test_testing_config_never_enables_an_llm(app):
    assert build_llm_client(app.config) is None


# ---------- Groq HTTP call (mocked) ----------
def test_groq_sends_openai_compatible_request(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"], seen["timeout"] = request.full_url, timeout
        seen["auth"] = request.get_header("Authorization")
        seen["body"] = json.loads(request.data)
        return groq_reply("The clinic opens at 9:00 [1].")

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", fake_urlopen)
    answer = GroqClient("test-key", "llama-3.3-70b-versatile", 7).answer("When do you open?", SOURCES)
    assert answer == "The clinic opens at 9:00 [1]."
    assert seen["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert seen["auth"] == "Bearer test-key" and seen["timeout"] == 7
    assert seen["body"]["model"] == "llama-3.3-70b-versatile"
    assert seen["body"]["messages"][0]["role"] == "system"
    assert "[1] The clinic is open" in seen["body"]["messages"][1]["content"]


@pytest.mark.parametrize("error", [urllib.error.HTTPError("u", 401, "bad key", {}, None), TimeoutError(),
                                   KeyError("choices")])
def test_groq_failures_raise_llm_unavailable(monkeypatch, error):
    def fake_urlopen(request, timeout):
        raise error

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LlmUnavailableException):
        GroqClient("k", "m", 5).answer("q", SOURCES)


def test_fallback_chain_uses_second_provider_when_first_fails():
    class Down:
        provider = "groq"

        def answer(self, question, sources):
            raise LlmUnavailableException()

    class Up:
        provider = "gemini"

        def answer(self, question, sources):
            return "ok [1]"

    assert FallbackLlmClient([Down(), Up()]).answer("q", SOURCES) == "ok [1]"
    with pytest.raises(LlmUnavailableException):
        FallbackLlmClient([Down(), Down()]).answer("q", SOURCES)


# ---------- assistant end to end ----------
@pytest.fixture
def evidence():
    class Chunk:
        content = SOURCES[0]

    class Document:
        document_id = 1
        title = "Opening hours"

        @staticmethod
        def citation_label():
            return "Opening hours v1"

    return [(0.9, Chunk(), Document())]


def test_assistant_uses_extractive_answer_without_a_key(app, database, evidence):
    service = AssistantService(database, app.config)  # testing config: no key, no provider
    kind, text, documents = service._compose("When is the clinic open?", evidence)
    assert kind == "answer" and text == SOURCES[0]
    assert [d.citation_label() for d in documents] == ["Opening hours v1"]


def test_assistant_uses_groq_answer_when_configured(app, database, evidence, monkeypatch):
    monkeypatch.setattr(llm_client.urllib.request, "urlopen",
                        lambda request, timeout: groq_reply("We are open Sunday to Thursday, 9:00 to 17:00 [1]."))
    config = dict(app.config, LLM_PROVIDER="groq", GROQ_API_KEY="test-key")
    service = AssistantService(database, config)
    kind, text, _ = service._compose("When is the clinic open?", evidence)
    assert kind == "answer"
    assert text == "We are open Sunday to Thursday, 9:00 to 17:00."  # the LLM wording, citation marker removed


def test_assistant_falls_back_to_extractive_when_groq_fails(app, database, evidence, monkeypatch):
    def down(request, timeout):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", down)
    service = AssistantService(database, dict(app.config, LLM_PROVIDER="groq", GROQ_API_KEY="test-key"))
    kind, text, _ = service._compose("When is the clinic open?", evidence)
    assert kind == "answer" and text == SOURCES[0]
