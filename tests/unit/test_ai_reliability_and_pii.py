"""Provider circuit breaker, chain time budget and PII redaction before any third-party call."""
import time
import urllib.error

import pytest

from backend.adapters import llm_client, provider_health, speech_client
from backend.adapters.llm_client import FallbackLlmClient, OpenAICompatibleClient, build_prompt
from backend.models.exceptions import LlmUnavailableException, SpeechUnavailableException
from backend.services.pii import contains_pii, redact


class _Client:
    def __init__(self, provider, result=None, error=None, delay=0.0):
        self.provider, self._result, self._error, self._delay = provider, result, error, delay
        self.calls, self.timeouts = 0, []
        self._timeout = 8

    def answer(self, question, sources, timeout=None):
        self.calls += 1
        self.timeouts.append(timeout)
        time.sleep(self._delay)
        if self._error:
            provider_health.log_failure(self.provider, "llm", self._error)
            raise LlmUnavailableException()
        return self._result


def _timeout_error():
    return urllib.error.URLError("timed out")


def test_a_timeout_opens_the_circuit_so_the_next_request_skips_the_slow_provider():
    slow = _Client("groq", error=_timeout_error())
    backup = _Client("openai", result="Answer [1]")
    chain = FallbackLlmClient([slow, backup])
    assert chain.answer("q", ["s"]) == "Answer [1]" and chain.last_provider == "openai"
    assert chain.answer("q", ["s"]) == "Answer [1]"
    assert slow.calls == 1 and backup.calls == 2  # second request went straight to the fallback


def test_cooldown_doubles_and_success_closes_the_circuit():
    assert provider_health.transient_cooldown("groq") == 15
    assert provider_health.transient_cooldown("groq") == 30
    assert provider_health.transient_cooldown("groq") == 60
    provider_health.record_success("groq")
    assert provider_health.transient_cooldown("groq") == 15
    for _ in range(10):
        seconds = provider_health.transient_cooldown("openai")
    assert seconds == provider_health.TRANSIENT_MAX_COOLDOWN_SECONDS


@pytest.mark.parametrize("status,suspended", [(500, True), (503, True), (429, True), (400, False), (404, False),
                                              (413, False)])
def test_only_transient_http_errors_open_the_circuit(status, suspended):
    error = urllib.error.HTTPError("https://x", status, "err", {}, None)
    provider_health.log_failure("groq", "llm", error)
    assert provider_health.is_suspended("groq") is suspended


def test_the_chain_respects_one_time_budget():
    first = _Client("groq", error=_timeout_error(), delay=0.3)
    second = _Client("openai", result="Late [1]")
    chain = FallbackLlmClient([first, second], budget_seconds=1.2)
    with pytest.raises(LlmUnavailableException):
        chain.answer("q", ["s"])  # 0.3 s used, 0.9 s left < MIN_ATTEMPT_SECONDS: the second is not tried
    assert second.calls == 0
    assert 1.1 <= first.timeouts[0] <= 1.2  # the first call was capped by the budget, not its own 8 s


def test_each_call_gets_the_remaining_budget_as_timeout():
    first = _Client("groq", error=_timeout_error(), delay=0.1)
    second = _Client("openai", result="ok [1]")
    FallbackLlmClient([first, second], budget_seconds=5).answer("q", ["s"])
    assert second.timeouts[0] < first.timeouts[0] <= 5


def test_speech_chain_uses_the_breaker_and_budget(monkeypatch):
    calls = []

    def fake_open(request, timeout):
        calls.append((request.full_url, timeout))
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(speech_client, "_open", fake_open)
    config = {"STT_ENGINE": "groq", "STT_FALLBACK_ENGINE": "openai", "GROQ_API_KEY": "g" * 30,
              "OPENAI_API_KEY": "o" * 30, "SPEECH_TOTAL_BUDGET_SECONDS": 6, "SPEECH_TIMEOUT_SECONDS": 10}
    with pytest.raises(SpeechUnavailableException):
        speech_client.build_stt(config).transcribe(b"audio")
    assert len(calls) == 2 and all(timeout <= 6 for _, timeout in calls)
    assert speech_client.build_stt(config) is None  # both circuits open: the page uses the browser at once


# ---------- PII ----------
@pytest.mark.parametrize("text,placeholder", [
    ("call me on +20 100 123 4567", "[PHONE]"), ("my number 01012345678", "[PHONE]"),
    ("رقمي ٠١٠١٢٣٤٥٦٧٨", "[PHONE]"), ("national id 29801011234567", "[NATIONAL_ID]"),
    ("mail me at mona.h@example.com", "[EMAIL]"), ("card 4111 1111 1111 1111", "[CARD]")])
def test_identifiers_are_redacted(text, placeholder):
    assert placeholder in redact(text) and contains_pii(text)


@pytest.mark.parametrize("text", ["Is the clinic open on 2026-01-15 at 10:30?", "The visit costs 350 EGP",
                                  "Hours are 9-17 on Sunday", "Room 12345", "cancel appointment 15/01/2026"])
def test_ordinary_clinic_questions_are_left_alone(text):
    assert redact(text) == text and not contains_pii(text)


def test_the_llm_prompt_never_contains_the_patients_identifiers():
    prompt = build_prompt("I am 29801011234567, call 01012345678 about parking", ["Parking is free. Call 0223456789."])
    assert "29801011234567" not in prompt and "01012345678" not in prompt
    assert "0223456789" in prompt  # the clinic's own published number in a source is kept


def test_openai_compatible_client_sends_the_redacted_prompt(monkeypatch):
    sent = {}

    def fake_post(self, payload, timeout=None):
        sent.update(payload)
        return {"choices": [{"message": {"content": "ok [1]"}}]}

    monkeypatch.setattr(OpenAICompatibleClient, "_post", fake_post)
    OpenAICompatibleClient("k" * 30, "m", 5).answer("email me at a@b.com", ["Hours 9-5."])
    assert "a@b.com" not in sent["messages"][1]["content"] and sent["max_tokens"] == 400


def test_build_llm_client_passes_the_budget():
    client = llm_client.build_llm_client({"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "openai",
                                          "GROQ_API_KEY": "g" * 30, "OPENAI_API_KEY": "o" * 30,
                                          "LLM_TOTAL_BUDGET_SECONDS": 9})
    assert isinstance(client, FallbackLlmClient) and client.budget_seconds == 9
