"""Provider health shared by the LLM and speech adapters. Never logs or returns key values.

usable_key(value)       None for an empty, template ("replace_with_..."), or malformed key, so the provider is skipped
                        and the chain goes straight to its fallback (next provider, extractive answer, browser voice).
failure_reason(error)   a short reason code for an HTTP/network failure: the status maps to a code, and the
                        provider's own error code (e.g. "invalid_api_key") is used only when it is a plain identifier,
                        because error messages can echo part of the key.
ProviderHealthRegistry  Singleton holding the suspension state shared by every adapter and thread.
suspend / is_suspended  after a 401/403 the provider is skipped for AUTH_COOLDOWN_SECONDS, so each request does not
                        wait for a call that cannot succeed. A restart (after fixing .env) clears it.
"""
import json
import logging
import re
import threading
import time
import urllib.error

logger = logging.getLogger(__name__)

AUTH_COOLDOWN_SECONDS = 600
KEY_NAMES = {"groq": "GROQ_API_KEY", "openai": "OPENAI_API_KEY", "elevenlabs": "ELEVENLABS_API_KEY",
             "gemini": "GEMINI_API_KEY"}
_PLACEHOLDER = re.compile(r"replace|your[_-]|changeme|placeholder|example|dummy|xxxx|<|>|\.\.\.|…", re.I)
_REASONS = {400: "bad_request", 401: "invalid_api_key", 403: "forbidden", 404: "model_or_voice_not_found",
            408: "timeout", 413: "payload_too_large", 415: "unsupported_audio", 422: "unprocessable",
            429: "rate_limited_or_quota"}
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]{2,40}$")


def key_problem(value):
    """None when the key looks usable, else "empty" | "placeholder" | "malformed"."""
    if value is None or not str(value).strip():
        return "empty"
    value = str(value)
    if _PLACEHOLDER.search(value):
        return "placeholder"
    if value != value.strip() or re.search(r"\s", value) or value[:1] in "'\"":
        return "malformed"
    return None


def usable_key(value):
    return None if key_problem(value) else str(value)


def key_report(config):
    """{KEY_NAME: problem} for the provider keys that will be skipped. Names only."""
    return {name: problem for name in KEY_NAMES.values()
            if (problem := key_problem(config.get(name))) and problem != "empty"}


def _provider_code(error):
    try:
        body = json.loads(error.read(4096).decode("utf-8", "replace"))
    except Exception:
        return None
    detail = body.get("error") if isinstance(body, dict) else None
    if not isinstance(detail, dict):
        detail = body.get("detail") if isinstance(body, dict) else None  # ElevenLabs: {"detail": {"status": ...}}
    if not isinstance(detail, dict):
        return None
    for field in ("code", "status", "type"):
        value = detail.get(field)
        if isinstance(value, str) and _IDENTIFIER.match(value):
            return value
    return None


def failure_reason(error):
    if isinstance(error, urllib.error.HTTPError):
        code = _provider_code(error)
        reason = code or _REASONS.get(error.code) or ("provider_error" if error.code >= 500 else "http_error")
        return error.code, reason
    if isinstance(error, TimeoutError) or "timed out" in str(getattr(error, "reason", "")).lower():
        return None, "timeout"
    if isinstance(error, urllib.error.URLError):
        return None, "network_unreachable"
    return None, type(error).__name__


class ProviderHealthRegistry:
    """Singleton: the one place that remembers which AI providers are suspended (circuit breaker).

    Every request thread, every LLM / speech / embedding adapter and the background jobs must see the same state:
    if each one kept its own copy, a revoked key would be retried on every request. The instance is created once
    (thread-safe double-checked locking) and instance() always returns it.
    """
    _instance = None
    _instance_lock = threading.Lock()

    def __init__(self):
        if ProviderHealthRegistry._instance is not None:
            raise RuntimeError("ProviderHealthRegistry is a singleton; use ProviderHealthRegistry.instance().")
        self._suspended = {}
        self._lock = threading.Lock()

    @classmethod
    def instance(cls):
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def suspend(self, provider, seconds=AUTH_COOLDOWN_SECONDS):
        with self._lock:
            self._suspended[provider] = time.monotonic() + seconds

    def is_suspended(self, provider):
        with self._lock:
            until = self._suspended.get(provider)
            if until is None:
                return False
            if until <= time.monotonic():
                del self._suspended[provider]
                return False
            return True

    def suspended_providers(self):
        with self._lock:
            names = list(self._suspended)
        return sorted(name for name in names if self.is_suspended(name))

    def reset(self):
        with self._lock:
            self._suspended.clear()


# Module-level functions kept for the existing callers; they all use the single registry.
def suspend(provider, seconds=AUTH_COOLDOWN_SECONDS):
    ProviderHealthRegistry.instance().suspend(provider, seconds)


def is_suspended(provider):
    return ProviderHealthRegistry.instance().is_suspended(provider)


def suspended_providers():
    return ProviderHealthRegistry.instance().suspended_providers()


def reset():
    ProviderHealthRegistry.instance().reset()


def log_failure(provider, kind, error):
    """One warning line: provider, kind, HTTP status, reason code, the env var to check, and any suspension."""
    status, reason = failure_reason(error)
    action = ""
    if status in (401, 403):
        suspend(provider)
        action = f" action=skipped_for_{AUTH_COOLDOWN_SECONDS}s check={KEY_NAMES.get(provider, '?')}"
    logger.warning("%s_%s_failed status=%s reason=%s%s", provider, kind, status if status else "-", reason, action)
