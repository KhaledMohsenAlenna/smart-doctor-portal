"""Speech engines (network mocked): selection, request format, provider fallback, graceful failure."""
import io
import json
import logging
import urllib.error

import pytest

from backend.adapters import speech_client
from backend.adapters.llm_client import FallbackLlmClient, OpenAIClient, build_llm_client
from backend.adapters.speech_client import (ElevenLabsSynthesizer, OpenAISynthesizer, SpeechChain, WhisperTranscriber,
                                            build_stt, build_tts)
from backend.models.exceptions import SpeechUnavailableException

FULL = {"STT_ENGINE": "groq", "STT_FALLBACK_ENGINE": "openai", "STT_MODEL": "whisper-large-v3-turbo",
        "TTS_ENGINE": "elevenlabs", "TTS_FALLBACK_ENGINE": "openai",
        "GROQ_API_KEY": "groq-test-key", "OPENAI_API_KEY": "openai-test-key", "ELEVENLABS_API_KEY": "eleven-test-key"}


class FakeResponse(io.BytesIO):
    def __init__(self, body, content_type="application/json"):
        super().__init__(body)
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---------- selection ----------
def test_no_keys_means_browser_fallback():
    assert build_stt({"STT_ENGINE": "groq", "STT_FALLBACK_ENGINE": "openai"}) is None
    assert build_tts({"TTS_ENGINE": "elevenlabs", "TTS_FALLBACK_ENGINE": "openai"}) is None


@pytest.mark.parametrize("engine", ["browser", "none", "", "gemini", "edge-tts"])
def test_browser_none_and_unknown_engines_build_nothing(engine):
    config = dict(FULL, STT_ENGINE=engine, STT_FALLBACK_ENGINE=engine, TTS_ENGINE=engine, TTS_FALLBACK_ENGINE=engine)
    assert build_stt(config) is None and build_tts(config) is None


def test_full_chains_in_configured_order():
    stt, tts = build_stt(FULL), build_tts(FULL)
    assert stt.providers == ["groq", "openai"] and tts.providers == ["elevenlabs", "openai"]
    assert stt.engines[0].model == "whisper-large-v3-turbo"
    assert stt.engines[1].model == "whisper-1"  # STT_MODEL applies to the primary engine only


def test_missing_primary_key_skips_to_fallback():
    stt = build_stt(dict(FULL, GROQ_API_KEY=None))
    assert stt.providers == ["openai"] and stt.engines[0].model == "whisper-1"
    assert build_tts(dict(FULL, ELEVENLABS_API_KEY=None)).providers == ["openai"]


def test_testing_config_has_no_server_speech(app):
    assert build_stt(app.config) is None and build_tts(app.config) is None


# ---------- request format ----------
def test_groq_whisper_sends_multipart_with_model_and_language(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen.update(url=request.full_url, auth=request.get_header("Authorization"),
                    type=request.get_header("Content-type"), body=request.data)
        return FakeResponse(json.dumps({"text": " When do you open? "}).encode())

    monkeypatch.setattr(speech_client.urllib.request, "urlopen", fake_urlopen)
    text = build_stt(FULL).transcribe(b"RIFF-audio", filename="a.webm", mime="audio/webm", language="en")
    assert text == "When do you open?"
    assert seen["url"] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer groq-test-key" and seen["type"].startswith("multipart/form-data; boundary=")
    assert b'name="model"\r\n\r\nwhisper-large-v3-turbo' in seen["body"]
    assert b'name="language"\r\n\r\nen' in seen["body"] and b"RIFF-audio" in seen["body"]


def test_elevenlabs_request_and_audio(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen.update(url=request.full_url, key=request.get_header("Xi-api-key"), body=json.loads(request.data))
        return FakeResponse(b"ID3-mp3", "audio/mpeg")

    monkeypatch.setattr(speech_client.urllib.request, "urlopen", fake_urlopen)
    chain = build_tts(FULL)
    audio, mime = chain.synthesize("Hello", language="en")
    assert (audio, mime, chain.last_provider) == (b"ID3-mp3", "audio/mpeg", "elevenlabs")
    assert seen["url"].startswith("https://api.elevenlabs.io/v1/text-to-speech/") and seen["key"] == "eleven-test-key"
    assert seen["body"] == {"text": "Hello", "model_id": "eleven_multilingual_v2"}


# ---------- fallback and failure ----------
def test_stt_falls_back_to_openai_when_groq_fails(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request.full_url)
        if "groq" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 401, "bad key", {}, None)
        return FakeResponse(json.dumps({"text": "hello"}).encode())

    monkeypatch.setattr(speech_client.urllib.request, "urlopen", fake_urlopen)
    chain = build_stt(FULL)
    assert chain.transcribe(b"x") == "hello" and chain.last_provider == "openai"
    assert calls[1] == "https://api.openai.com/v1/audio/transcriptions"


def test_tts_falls_back_to_openai_when_elevenlabs_fails(monkeypatch):
    def fake_urlopen(request, timeout):
        if "elevenlabs" in request.full_url:
            raise TimeoutError()
        assert json.loads(request.data)["model"] == "gpt-4o-mini-tts"
        return FakeResponse(b"mp3", "audio/mpeg")

    monkeypatch.setattr(speech_client.urllib.request, "urlopen", fake_urlopen)
    chain = build_tts(FULL)
    assert chain.synthesize("Hi")[0] == b"mp3" and chain.last_provider == "openai"


def test_all_engines_down_raises_speech_unavailable_and_logs_no_secret(monkeypatch, caplog):
    def down(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 500, "groq-test-key echoed", {}, None)

    monkeypatch.setattr(speech_client.urllib.request, "urlopen", down)
    with caplog.at_level(logging.WARNING), pytest.raises(SpeechUnavailableException):
        build_stt(FULL).transcribe(b"x")
    with pytest.raises(SpeechUnavailableException):
        build_tts(FULL).synthesize("Hi")
    assert "test-key" not in caplog.text and "groq_stt_failed status=500" in caplog.text


# ---------- LLM chain: groq -> openai -> extractive ----------
def test_llm_chain_groq_then_openai():
    client = build_llm_client({"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "openai", "LLM_MODEL": "openai/gpt-oss-120b",
                               "GROQ_API_KEY": "g", "OPENAI_API_KEY": "o"})
    assert isinstance(client, FallbackLlmClient) and [c.provider for c in client.clients] == ["groq", "openai"]
    assert client.clients[0].model == "openai/gpt-oss-120b" and client.clients[1].model == "gpt-4o-mini"


def test_openai_alone_and_last_provider():
    client = build_llm_client({"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "o", "OPENAI_MODEL": "gpt-x"})
    assert isinstance(client, OpenAIClient) and client.model == "gpt-x"

    class Down:
        provider = "groq"

        def answer(self, question, sources):
            from backend.models.exceptions import LlmUnavailableException
            raise LlmUnavailableException()

    class Up:
        provider = "openai"

        def answer(self, question, sources):
            return "ok"

    chain = FallbackLlmClient([Down(), Up()])
    assert chain.answer("q", []) == "ok" and chain.last_provider == "openai"
