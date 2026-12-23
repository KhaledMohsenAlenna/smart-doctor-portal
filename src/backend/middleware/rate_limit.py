"""Rate limiting: weighted sliding-window log, per IP and/or per signed-in user.

Backends (RATE_LIMIT_BACKEND):
  memory  default; per process. With N gunicorn workers each worker counts separately, so the effective limit is
          up to N times higher. Fine for one container; use redis for several workers/containers.
  redis   REDIS_URL; one atomic Lua script per hit, shared by every worker. If Redis is unreachable the limiter
          fails OPEN (logs a warning) so an outage of the limiter never takes the clinic offline.
Production (FLASK_CONFIG=production) requires redis: the app refuses to start without RATE_LIMIT_BACKEND=redis and a
REDIS_URL that answers PING (gunicorn runs several processes). RATE_LIMIT_ALLOW_MEMORY=true is the escape hatch for a
single-process deployment and logs a warning. memory stays the default for development and tests.

A rule's weight lets one mechanism enforce both request counts and quotas (e.g. text-to-speech characters per day).
"""
import functools
import logging
import math
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass

from flask import current_app, request

from ..models.exceptions import TooManyRequestsException

logger = logging.getLogger(__name__)


class MemoryBackend:
    MAX_KEYS = 50_000

    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()

    def hit(self, key, limit, window, weight=1, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            log = self._hits.setdefault(key, deque())
            while log and log[0][0] <= now - window:
                log.popleft()
            used = sum(item[1] for item in log)
            if used + weight > limit:
                return False, max(1, math.ceil(log[0][0] + window - now)) if log else window
            log.append((now, weight))
            if len(self._hits) > self.MAX_KEYS:
                self._sweep(now)
            return True, 0

    def _sweep(self, now):
        for key in [key for key, log in self._hits.items() if not log or log[-1][0] <= now - 86_400]:
            del self._hits[key]

    def reset(self):
        with self._lock:
            self._hits.clear()


_REDIS_SCRIPT = """
local key = KEYS[1]
local now = tonumber(ARGV[1]); local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3]); local weight = tonumber(ARGV[4])
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local items = redis.call('ZRANGE', key, 0, -1, 'WITHSCORES')
local used = 0
for i = 1, #items, 2 do used = used + (tonumber(string.match(items[i], ':(%d+)$')) or 1) end
if used + weight > limit then
  local oldest = tonumber(items[2]) or now
  return {0, math.ceil(oldest + window - now)}
end
redis.call('ZADD', key, now, ARGV[5] .. ':' .. weight)
redis.call('PEXPIRE', key, math.ceil(window * 1000))
return {1, 0}
"""


class RedisBackend:
    def __init__(self, url, prefix="cliniccare:rl:"):
        import redis  # optional dependency, only needed for this backend

        self._client = redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
        self._script = self._client.register_script(_REDIS_SCRIPT)
        self._prefix = prefix

    def hit(self, key, limit, window, weight=1, now=None):
        now = time.time() if now is None else now
        try:
            allowed, retry = self._script(keys=[self._prefix + key],
                                          args=[now, window, limit, weight, uuid.uuid4().hex])
        except Exception as error:  # fail open: never block patients because the limiter is down
            logger.warning("rate_limit_backend_unavailable reason=%s", type(error).__name__)
            return True, 0
        return bool(allowed), int(retry)

    def ping(self):
        return bool(self._client.ping())

    def reset(self):
        pass


class RateLimitConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Rule:
    name: str
    limit: int
    window: int          # seconds
    by: str = "ip"       # "ip" | "user" | "user_or_ip"


def _must_use_redis(config):
    return config.get("CONFIG_NAME") == "production" and config.get("RATE_LIMIT_ENABLED", True) \
        and not config.get("RATE_LIMIT_ALLOW_MEMORY")


def build_backend(config):
    wants_redis = (config.get("RATE_LIMIT_BACKEND") or "memory").lower() == "redis"
    strict = _must_use_redis(config)
    if strict and not (wants_redis and config.get("REDIS_URL")):
        raise RateLimitConfigError("Production needs a shared rate limiter: set RATE_LIMIT_BACKEND=redis and REDIS_URL "
                                   "(or RATE_LIMIT_ALLOW_MEMORY=true for a single-process deployment).")
    if wants_redis and config.get("REDIS_URL"):
        try:
            backend = RedisBackend(config["REDIS_URL"])
        except ImportError:
            if strict:
                raise RateLimitConfigError("RATE_LIMIT_BACKEND=redis but the 'redis' package is not installed.")
            logger.warning("RATE_LIMIT_BACKEND=redis but the 'redis' package is missing; using memory")
            return MemoryBackend()
        if strict:
            try:
                backend.ping()
            except Exception as error:  # fail fast at start-up, never silently per process
                raise RateLimitConfigError(f"Redis at REDIS_URL did not answer PING ({type(error).__name__}).") \
                    from error
        return backend
    if config.get("CONFIG_NAME") == "production" and config.get("RATE_LIMIT_ENABLED", True):
        logger.warning("rate_limit_backend=memory in production (RATE_LIMIT_ALLOW_MEMORY): limits are per process")
    return MemoryBackend()


def init_app(app):
    app.extensions["rate_limiter"] = build_backend(app.config)


def client_ip():
    return (request.remote_addr or "unknown")[:45]


def _subject(by):
    from .auth import current_actor

    actor = current_actor()
    if by == "ip":
        return f"ip:{client_ip()}"
    if by == "user":
        return f"user:{actor.user_id}" if actor else f"ip:{client_ip()}"
    return f"user:{actor.user_id}" if actor else f"ip:{client_ip()}"


def check(rule, subject=None, weight=1):
    """Counts one hit (of `weight`) against the rule; raises TooManyRequestsException when over the limit."""
    if not current_app.config.get("RATE_LIMIT_ENABLED", True):
        return
    backend = current_app.extensions.get("rate_limiter")
    if backend is None:
        return
    key = f"{rule.name}:{subject or _subject(rule.by)}"
    allowed, retry_after = backend.hit(key, rule.limit, rule.window, weight)
    if not allowed:
        logger.warning("rate_limited rule=%s", rule.name)  # never log the subject (IP / user id is personal data)
        raise TooManyRequestsException(retry_after=retry_after)


def rate_limited(*rules, methods=("POST",)):
    """View decorator: applies the rules to the listed HTTP methods (GET pages stay free)."""
    def decorator(view):
        @functools.wraps(view)
        def wrapper(*args, **kwargs):
            if request.method in methods:
                for rule in rules:
                    check(rule)
            return view(*args, **kwargs)
        return wrapper
    return decorator


# ---------- the rules (limits are per window, in seconds) ----------
LOGIN_IP = Rule("login_ip", 20, 300)
REGISTER_IP = Rule("register_ip", 10, 3600)
PASSWORD_RESET_IP = Rule("password_reset_ip", 10, 3600)
VERIFY_RESEND_USER = Rule("verify_resend", 5, 3600, by="user")
CHAT_USER = Rule("chat", 30, 60, by="user")
CHAT_USER_DAY = Rule("chat_day", 400, 86_400, by="user")
ASSISTANT_QUERY_USER = Rule("assistant_query", 30, 60, by="user")
STT_USER = Rule("stt", 20, 60, by="user")
TTS_USER = Rule("tts", 30, 60, by="user")
TTS_CHARS_DAY = Rule("tts_chars_day", 20_000, 86_400, by="user")
SUPPORT_TICKET_USER = Rule("support_ticket", 10, 3600, by="user")
BOOKING_USER = Rule("booking", 30, 600, by="user")
