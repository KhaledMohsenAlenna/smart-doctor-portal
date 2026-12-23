"""Optional server-side speech: speech-to-text (STT) and text-to-speech (TTS).

STT_ENGINE / STT_FALLBACK_ENGINE: "groq" (Whisper, reuses GROQ_API_KEY), "openai" (reuses OPENAI_API_KEY),
"browser" or "none". TTS_ENGINE / TTS_FALLBACK_ENGINE: "elevenlabs" (ELEVENLABS_API_KEY), "openai", "browser" or
"none". STT_MODEL is the model of the primary STT engine; a fallback uses its own default model.

When no server engine is usable, or every call fails, the builders return None / the chain raises
SpeechUnavailableException, and the page falls back to the browser's SpeechRecognition / speechSynthesis.
Audio and transcripts are never logged or stored; only the provider name and the error type are logged.
"""
import json
import logging
import time
import urllib.request
import uuid

from ..models.exceptions import SpeechUnavailableException
from . import provider_health
from .llm_client import GROQ_BASE_URL, OPENAI_BASE_URL, accepts_timeout

logger = logging.getLogger(__name__)

STT_ENGINES = ("groq", "openai")
TTS_ENGINES = ("elevenlabs", "openai")
BROWSER_ENGINES = ("browser", "none", "")
DEFAULT_STT_MODELS = {"groq": "whisper-large-v3-turbo", "openai": "whisper-1"}
DEFAULT_ELEVENLABS_VOICE = "21m00Tcm4TlvDq8ikWAM"
DEFAULT_ELEVENLABS_MODEL = "eleven_multilingual_v2"
DEFAULT_OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
DEFAULT_OPENAI_TTS_VOICE = "coral"
ELEVENLABS_BASE_URL = "https://api.elevenlabs.io/v1"
_USER_AGENT = "clinic-portal/1.0"
_KEYS = {"groq": "GROQ_API_KEY", "openai": "OPENAI_API_KEY", "elevenlabs": "ELEVENLABS_API_KEY"}


def _open(request, timeout):
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(), response.headers.get("Content-Type", "")


def _fail(provider, kind, error):
    # status + reason code only (never the body or the key); a 401/403 skips the provider for a while
    provider_health.log_failure(provider, kind, error)
    raise SpeechUnavailableException() from error


def _multipart(fields, file_field, filename, content, mime):
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                 f"Content-Type: {mime}\r\n\r\n".encode())
    parts.append(content)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class WhisperTranscriber:
    """OpenAI-compatible /audio/transcriptions (Groq Whisper or OpenAI)."""

    def __init__(self, provider, api_key, model, timeout_seconds, base_url):
        self.provider = provider
        self.model = model
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._url = base_url.rstrip("/") + "/audio/transcriptions"

    def transcribe(self, audio, filename="speech.webm", mime="audio/webm", language=None, timeout=None):
        fields = {"model": self.model, "response_format": "json", "temperature": "0"}
        if language:
            fields["language"] = language  # ISO-639-1: "ar" or "en"
        body, content_type = _multipart(fields, "file", filename, audio, mime)
        request = urllib.request.Request(self._url, data=body, method="POST", headers={
            "Authorization": f"Bearer {self._api_key}", "Content-Type": content_type,
            "Accept": "application/json", "User-Agent": _USER_AGENT})
        try:
            raw, _ = _open(request, timeout or self._timeout)
            text = json.loads(raw.decode("utf-8")).get("text", "")
        except Exception as error:  # network, timeout, bad key, malformed body
            _fail(self.provider, "stt", error)
        return (text or "").strip()


class ElevenLabsSynthesizer:
    provider = "elevenlabs"

    def __init__(self, api_key, voice_id, model, timeout_seconds, base_url=ELEVENLABS_BASE_URL):
        self._api_key = api_key
        self.model = model
        self._timeout = timeout_seconds
        self._url = f"{base_url.rstrip('/')}/text-to-speech/{voice_id}"

    def synthesize(self, text, language=None, timeout=None):
        payload = {"text": text, "model_id": self.model}
        request = urllib.request.Request(self._url, data=json.dumps(payload).encode("utf-8"), method="POST", headers={
            "xi-api-key": self._api_key, "Content-Type": "application/json", "Accept": "audio/mpeg",
            "User-Agent": _USER_AGENT})
        try:
            audio, mime = _open(request, timeout or self._timeout)
        except Exception as error:
            _fail(self.provider, "tts", error)
        return audio, (mime or "audio/mpeg")


class OpenAISynthesizer:
    provider = "openai"

    def __init__(self, api_key, model, voice, timeout_seconds, base_url=OPENAI_BASE_URL):
        self._api_key = api_key
        self.model = model
        self.voice = voice
        self._timeout = timeout_seconds
        self._url = base_url.rstrip("/") + "/audio/speech"

    def synthesize(self, text, language=None, timeout=None):
        payload = {"model": self.model, "input": text, "voice": self.voice, "response_format": "mp3"}
        request = urllib.request.Request(self._url, data=json.dumps(payload).encode("utf-8"), method="POST", headers={
            "Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json", "Accept": "audio/mpeg",
            "User-Agent": _USER_AGENT})
        try:
            audio, mime = _open(request, timeout or self._timeout)
        except Exception as error:
            _fail(self.provider, "tts", error)
        return audio, (mime or "audio/mpeg")


class SpeechChain:
    """Tries each engine in order; raises SpeechUnavailableException only when all fail.
    last_provider names the engine that produced the last result."""

    MIN_ATTEMPT_SECONDS = 1.0

    def __init__(self, engines, budget_seconds=None):
        self.engines = list(engines)
        self.providers = [engine.provider for engine in self.engines]
        self.last_provider = None
        self.budget_seconds = budget_seconds

    def _run(self, method, *args, **kwargs):
        self.last_provider = None
        deadline = time.monotonic() + self.budget_seconds if self.budget_seconds else None
        for engine in self.engines:
            if provider_health.is_suspended(engine.provider):
                logger.info("speech_provider_skipped provider=%s reason=circuit_open", engine.provider)
                continue
            call = getattr(engine, method)
            extra = {}
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < self.MIN_ATTEMPT_SECONDS:
                    logger.warning("speech_budget_exhausted provider=%s", engine.provider)
                    break
                if accepts_timeout(call):
                    extra["timeout"] = min(remaining, getattr(engine, "_timeout", remaining))
            try:
                result = call(*args, **kwargs, **extra)
                self.last_provider = engine.provider
                provider_health.record_success(engine.provider)
                return result
            except SpeechUnavailableException:
                logger.warning("speech_provider_unavailable provider=%s", engine.provider)
        raise SpeechUnavailableException()

    def transcribe(self, audio, filename="speech.webm", mime="audio/webm", language=None):
        return self._run("transcribe", audio, filename=filename, mime=mime, language=language)

    def synthesize(self, text, language=None):
        return self._run("synthesize", text, language=language)


def _engine_names(config, primary_key, fallback_key, known):
    names = []
    for key in (primary_key, fallback_key):
        name = (config.get(key) or "").strip().lower()
        if name in BROWSER_ENGINES:
            continue
        if name not in known:
            logger.warning("unknown %s %r; ignored", key, name)
            continue
        if name not in names:
            names.append(name)
    return names


def _timeout(config):
    return config.get("SPEECH_TIMEOUT_SECONDS", 20)


def _build_stt(name, config, primary):
    api_key = provider_health.usable_key(config.get(_KEYS[name]))  # empty, template or malformed keys are skipped
    if not api_key or provider_health.is_suspended(name):
        return None
    model = (config.get("STT_MODEL") if primary else None) or DEFAULT_STT_MODELS[name]
    base_url = GROQ_BASE_URL if name == "groq" else OPENAI_BASE_URL
    return WhisperTranscriber(name, api_key, model, _timeout(config), base_url)


def _build_tts(name, config):
    api_key = provider_health.usable_key(config.get(_KEYS[name]))  # empty, template or malformed keys are skipped
    if not api_key or provider_health.is_suspended(name):
        return None
    if name == "elevenlabs":
        return ElevenLabsSynthesizer(api_key, config.get("ELEVENLABS_VOICE_ID") or DEFAULT_ELEVENLABS_VOICE,
                                     config.get("ELEVENLABS_MODEL") or DEFAULT_ELEVENLABS_MODEL, _timeout(config))
    return OpenAISynthesizer(api_key, config.get("OPENAI_TTS_MODEL") or DEFAULT_OPENAI_TTS_MODEL,
                             config.get("OPENAI_TTS_VOICE") or DEFAULT_OPENAI_TTS_VOICE, _timeout(config))


def build_stt(config):
    """SpeechChain of the usable STT engines, or None (the page uses the browser's SpeechRecognition)."""
    names = _engine_names(config, "STT_ENGINE", "STT_FALLBACK_ENGINE", STT_ENGINES)
    engines = [engine for index, name in enumerate(names) if (engine := _build_stt(name, config, index == 0))]
    return SpeechChain(engines, config.get("SPEECH_TOTAL_BUDGET_SECONDS")) if engines else None


def build_tts(config):
    """SpeechChain of the usable TTS engines, or None (the page uses the browser's speechSynthesis)."""
    names = _engine_names(config, "TTS_ENGINE", "TTS_FALLBACK_ENGINE", TTS_ENGINES)
    engines = [engine for name in names if (engine := _build_tts(name, config))]
    return SpeechChain(engines, config.get("SPEECH_TOTAL_BUDGET_SECONDS")) if engines else None
