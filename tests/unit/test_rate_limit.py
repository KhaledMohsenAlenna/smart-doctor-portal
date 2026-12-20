"""Rate limit rules (middleware/rate_limit.py): fixed window per client, reset after the window."""
import pytest

from backend.middleware.rate_limit import ASSISTANT_ENDPOINTS, AUTH_ENDPOINTS, FixedWindowRateLimiter, parse_rule
from backend.models.exceptions import TooManyRequestsException


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_requests_over_the_limit_are_refused_until_the_window_ends():
    clock = Clock()
    limiter = FixedWindowRateLimiter(clock)
    assert [limiter.hit("ip:1", 3, 60)[0] for _ in range(4)] == [True, True, True, False]
    clock.now += 30
    allowed, retry_after = limiter.hit("ip:1", 3, 60)
    assert not allowed and retry_after == pytest.approx(30)
    clock.now += 31
    assert limiter.hit("ip:1", 3, 60)[0]  # new window


def test_each_client_has_its_own_counter():
    limiter = FixedWindowRateLimiter(Clock())
    assert not [limiter.hit("ip:1", 1, 60)[0] for _ in range(2)][-1]
    assert limiter.hit("ip:2", 1, 60)[0]
    limiter.reset()
    assert limiter.hit("ip:1", 1, 60)[0]


def test_old_windows_are_forgotten_when_many_clients_were_seen(monkeypatch):
    clock = Clock()
    limiter = FixedWindowRateLimiter(clock)
    monkeypatch.setattr(FixedWindowRateLimiter, "MAX_KEYS", 3)
    for client in range(3):
        limiter.hit(f"ip:{client}", 5, 60)
    clock.now += 61
    limiter.hit("ip:new", 5, 60)
    assert set(limiter._windows) == {"ip:new"}


@pytest.mark.parametrize("text, expected", [("20/60", (20, 60)), ("5", (5, 60)), ("1/1", (1, 1))])
def test_parse_rule(text, expected):
    assert parse_rule(text) == expected


@pytest.mark.parametrize("text", ["0/60", "5/0", "x/60"])
def test_parse_rule_rejects_bad_values(text):
    with pytest.raises(ValueError):
        parse_rule(text)


def test_429_exception_carries_retry_after():
    error = TooManyRequestsException(12.4)
    assert error.status_code == 429 and error.error_code == "RATE_LIMITED"
    assert error.retry_after == 12 and error.details == {"retry_after_seconds": 12}
    assert TooManyRequestsException(0).retry_after == 1


def test_sign_in_and_assistant_endpoints_are_covered():
    assert {"auth.login", "auth_api.api_login", "auth_extra_api.api_forgot_password"} <= AUTH_ENDPOINTS
    assert {"chat_api.api_ask", "voice_api.transcribe", "support_api.api_create_ticket"} <= ASSISTANT_ENDPOINTS
    assert not AUTH_ENDPOINTS & ASSISTANT_ENDPOINTS
