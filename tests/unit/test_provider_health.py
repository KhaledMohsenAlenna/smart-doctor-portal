"""Provider health: template keys are skipped, failures log status + reason (never secrets), 401 suspends."""
import io
import logging
import urllib.error

import pytest

from backend.adapters import llm_client, provider_health, speech_client
from backend.adapters.llm_client import GroqClient, build_llm_client
from backend.adapters.speech_client import build_stt, build_tts
from backend.models.exceptions import LlmUnavailableException, SpeechUnavailableException

SECRET = "gsk_live_SECRET_value_1234567890abcdef"


@pytest.fixture(autouse=True)
def _clean():
    provider_health.reset()
    yield
    provider_health.reset()


def _http_error(status, body=b""):
    return urllib.error.HTTPError("https://example.invalid", status, "x", {}, io.BytesIO(body))


@pytest.mark.parametrize("value,problem", [
    (None, "empty"), ("", "empty"), ("   ", "empty"),
    ("gsk_replace_with_your_groq_key", "placeholder"), ("sk-your-openai-key", "placeholder"),
    ("<ELEVENLABS_KEY>", "placeholder"), ("sk-proj-xxxxxxxxxxxx", "placeholder"),
    (" gsk_abcdefghijklmnopqrstuvwxyz", "malformed"), ('"gsk_abcdefghijklmnopqrstuvwxyz"', "malformed"),
    ("gsk_abc def", "malformed"), ("gsk_abcdefghijklmnopqrstuvwxyz0123456789", None), ("test-key", None),
])
def test_key_problem(value, problem):
    assert provider_health.key_problem(value) == problem


def test_template_keys_mean_no_server_provider_so_fallbacks_are_used():
    config = {"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "openai",
              "GROQ_API_KEY": "gsk_replace_with_your_key", "OPENAI_API_KEY": "sk-replace-me",
              "STT_ENGINE": "groq", "STT_FALLBACK_ENGINE": "openai",
              "TTS_ENGINE": "elevenlabs", "TTS_FALLBACK_ENGINE": "openai", "ELEVENLABS_API_KEY": "sk_replace_me"}
    assert build_llm_client(config) is None      # extractive answers
    assert build_stt(config) is None             # browser SpeechRecognition
    assert build_tts(config) is None             # browser speechSynthesis
    assert provider_health.key_report(config) == {"GROQ_API_KEY": "placeholder", "OPENAI_API_KEY": "placeholder",
                                                  "ELEVENLABS_API_KEY": "placeholder"}


def test_http_failure_logs_status_reason_and_env_name_but_no_secret(monkeypatch, caplog):
    body = b'{"error": {"message": "Invalid API Key gsk_live_SECRET", "code": "invalid_api_key"}}'

    def fail(*args, **kwargs):
        raise _http_error(401, body)

    monkeypatch.setattr(llm_client.urllib.request, "urlopen", fail)
    with caplog.at_level(logging.WARNING), pytest.raises(LlmUnavailableException):
        GroqClient(SECRET, "m", 5).answer("q", ["s"])
    assert "groq_llm_failed status=401 reason=invalid_api_key" in caplog.text
    assert "check=GROQ_API_KEY" in caplog.text
    assert "SECRET" not in caplog.text and "Invalid API Key" not in caplog.text


def test_provider_message_text_is_never_used_as_the_reason():
    reason = provider_health.failure_reason(_http_error(400, b'{"error": {"code": "Incorrect key sk-abc"}}'))
    assert reason == (400, "bad_request")
    assert provider_health.failure_reason(_http_error(429)) == (429, "rate_limited_or_quota")
    assert provider_health.failure_reason(_http_error(503)) == (503, "provider_error")
    assert provider_health.failure_reason(urllib.error.URLError("no route")) == (None, "network_unreachable")


def test_auth_failure_suspends_the_provider_for_stt_and_llm(monkeypatch):
    calls = []

    def fail(request, timeout):
        calls.append(request.full_url)
        raise _http_error(401)

    monkeypatch.setattr(speech_client, "_open", fail)
    config = {"STT_ENGINE": "groq", "STT_FALLBACK_ENGINE": "openai", "GROQ_API_KEY": "g" * 30,
              "OPENAI_API_KEY": "o" * 30}
    with pytest.raises(SpeechUnavailableException):
        build_stt(config).transcribe(b"audio")
    assert len(calls) == 2
    assert provider_health.is_suspended("groq") and provider_health.is_suspended("openai")
    assert build_stt(config) is None  # the page now goes straight to the browser recogniser
    assert build_llm_client({"LLM_PROVIDER": "groq", "GROQ_API_KEY": "g" * 30}) is None  # same key: extractive


def test_suspended_llm_provider_is_skipped_without_a_network_call(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_client.urllib.request, "urlopen", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(_http_error(401)))
    client = build_llm_client({"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "openai",
                               "GROQ_API_KEY": "g" * 30, "OPENAI_API_KEY": "o" * 30})
    with pytest.raises(LlmUnavailableException):
        client.answer("q", ["s"])
    assert len(calls) == 2
    with pytest.raises(LlmUnavailableException):
        client.answer("q", ["s"])
    assert len(calls) == 2  # both skipped: no waiting on calls that cannot succeed


def test_rate_limit_does_not_suspend(monkeypatch):
    monkeypatch.setattr(speech_client, "_open", lambda request, timeout: (_ for _ in ()).throw(_http_error(429)))
    with pytest.raises(SpeechUnavailableException):
        build_stt({"STT_ENGINE": "groq", "GROQ_API_KEY": "g" * 30}).transcribe(b"audio")
    assert not provider_health.is_suspended("groq")


def test_provider_health_registry_is_a_singleton():
    from backend.adapters.provider_health import ProviderHealthRegistry

    first, second = ProviderHealthRegistry.instance(), ProviderHealthRegistry.instance()
    assert first is second
    with pytest.raises(RuntimeError):
        ProviderHealthRegistry()  # a second instance would split the circuit-breaker state
    provider_health.suspend("groq", seconds=60)
    assert second.is_suspended("groq") and provider_health.suspended_providers() == ["groq"]
