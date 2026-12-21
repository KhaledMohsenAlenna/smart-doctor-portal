"""Rate limits (Design Document: middleware "authentication, roles, rate limits, request ids, CSRF"; 429).

A fixed-window counter per (rule, client). Two rules cover the endpoints that can be abused:

  auth       sign-in, registration, password reset, e-mail verification and password change, counted per IP
             address: slows down password guessing on top of the per-account lockout (5 failures -> 15 min).
  assistant  questions to the AI assistant, voice, copilot and support tickets, counted per signed-in user
             (or per IP address): each call can cost a paid LLM / speech request.

Only POST requests are counted. A blocked request gets 429 with the common error body and a Retry-After header.
The counters live in memory, per process: enough for one Gunicorn container; several instances behind a load
balancer would need a shared store such as Redis.
"""
import threading
import time

from flask import request

from ..models.exceptions import TooManyRequestsException
from .auth import current_actor

AUTH_ENDPOINTS = frozenset({
    "auth.login", "auth.register", "auth_api.api_login", "auth_api.api_register",
    "auth_extra_api.api_forgot_password", "auth_extra_api.api_reset_password", "auth_extra_api.api_verify_email",
    "account.forgot_password", "account.reset_password", "account.resend_verification",
    "account.change_password", "account_api.api_change_password",
})
ASSISTANT_ENDPOINTS = frozenset({
    "chat.ask", "chat_api.api_ask", "assistant_api.api_query", "staff_assistant.staff_ask",
    "voice_api.speak", "voice_api.transcribe", "support.contact_submit", "support_api.api_create_ticket",
})


def parse_rule(text):
    """"20/60" -> (20 requests, 60 seconds)."""
    count, _, seconds = str(text).partition("/")
    count, seconds = int(count), int(seconds or 60)
    if count < 1 or seconds < 1:
        raise ValueError(f"Invalid rate limit '{text}'.")
    return count, seconds


class FixedWindowRateLimiter:
    MAX_KEYS = 10000

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._windows = {}
        self._lock = threading.Lock()

    def hit(self, key, limit, window_seconds):
        """Count one request. Returns (allowed, seconds until the window resets)."""
        now = self._clock()
        with self._lock:
            started, count = self._windows.get(key, (now, 0))
            if now - started >= window_seconds:
                started, count = now, 0
            count += 1
            self._windows[key] = (started, count)
            if len(self._windows) > self.MAX_KEYS:
                self._forget_old(now, window_seconds)
        retry_after = window_seconds - (now - started)
        return count <= limit, retry_after

    def _forget_old(self, now, window_seconds):
        for key in [k for k, (started, _) in self._windows.items() if now - started >= window_seconds]:
            del self._windows[key]

    def reset(self):
        with self._lock:
            self._windows.clear()


def _client_key(per_user):
    if per_user:
        actor = current_actor()
        if actor is not None:
            return f"user:{actor.user_id}"
    return f"ip:{request.remote_addr or 'unknown'}"


def check_rate_limit(app):
    """before_request hook: raises TooManyRequestsException when the caller is over its limit."""
    if request.method != "POST" or not app.config.get("RATE_LIMIT_ENABLED", True):
        return
    endpoint = request.endpoint or ""
    if endpoint in AUTH_ENDPOINTS:
        name, per_user = "auth", False
    elif endpoint in ASSISTANT_ENDPOINTS:
        name, per_user = "assistant", True
    else:
        return
    limit, window = parse_rule(app.config[f"RATE_LIMIT_{name.upper()}"])
    allowed, retry_after = app.extensions["rate_limiter"].hit(f"{name}:{_client_key(per_user)}", limit, window)
    if not allowed:
        raise TooManyRequestsException(retry_after)
