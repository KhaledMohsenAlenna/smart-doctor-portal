"""Bonus 1D: notification channels as strategies (EMAIL -> SMTP / outbox, SMS -> HTTP gateway / outbox)."""
import json
from urllib import error as urlerror

import pytest

from backend.adapters.messaging import (ChannelRouter, DeliveryError, MessageSender, OutboxSender, SmsGatewaySender,
                                        SmtpSender, build_sender, dev_outbox)
from backend.models import Channel


class _Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Recorder(MessageSender):
    def __init__(self):
        self.sent = []

    def send(self, channel, to, subject, body):
        self.sent.append((getattr(channel, "value", channel), to))
        return {"to": to}


def test_router_picks_the_strategy_of_the_channel():
    email, sms = _Recorder(), _Recorder()
    router = ChannelRouter({"EMAIL": email, "SMS": sms})
    router.send(Channel.EMAIL, "pat@example.test", "Booked", "text")
    router.send("SMS", "+201001112223", "Booked", "text")
    assert email.sent == [("EMAIL", "pat@example.test")] and sms.sent == [("SMS", "+201001112223")]
    assert router.strategy_for(Channel.SMS) is sms


def test_router_without_a_strategy_for_the_channel_is_a_delivery_error():
    with pytest.raises(DeliveryError):
        ChannelRouter({"EMAIL": _Recorder()}).send(Channel.SMS, "+20100", "s", "b")


def test_sms_gateway_posts_json_with_bearer_token():
    seen = {}

    def opener(request, timeout):
        seen["url"], seen["timeout"] = request.full_url, timeout
        seen["auth"] = request.get_header("Authorization")
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _Response(202)

    sender = SmsGatewaySender("https://sms.example.test/send", "token-1", "ClinicCare", timeout=5, opener=opener)
    result = sender.send(Channel.SMS, "+201001112223", "ClinicCare: Reminder", "x" * 600)
    assert result["channel"] == "SMS"
    assert seen["url"] == "https://sms.example.test/send" and seen["timeout"] == 5
    assert seen["auth"] == "Bearer token-1"
    assert seen["body"]["to"] == "+201001112223" and seen["body"]["from"] == "ClinicCare"
    assert seen["body"]["text"].startswith("ClinicCare: Reminder: ")
    assert len(seen["body"]["text"]) == SmsGatewaySender.MAX_TEXT


@pytest.mark.parametrize("outcome", [urlerror.URLError("down"), OSError("reset"), 503])
def test_sms_gateway_failures_become_delivery_errors(outcome):
    def opener(request, timeout):
        if isinstance(outcome, int):
            return _Response(outcome)
        raise outcome

    with pytest.raises(DeliveryError):
        SmsGatewaySender("https://sms.example.test/send", opener=opener).send("SMS", "+20100", "s", "b")


def test_sms_without_phone_number_is_a_delivery_error():
    with pytest.raises(DeliveryError):
        SmsGatewaySender("https://sms.example.test/send", opener=lambda *a, **k: _Response(200)).send("SMS", None,
                                                                                                         "s", "b")


def test_build_sender_chooses_a_strategy_per_channel():
    assert build_sender({}) is dev_outbox()
    smtp_only = build_sender({"SMTP_HOST": "smtp.example.test"})
    assert isinstance(smtp_only.strategy_for("EMAIL"), SmtpSender)
    assert smtp_only.strategy_for("SMS") is dev_outbox()
    sms_only = build_sender({"SMS_GATEWAY_URL": "https://sms.example.test/send", "SMS_GATEWAY_TOKEN": "t"})
    assert isinstance(sms_only.strategy_for("SMS"), SmsGatewaySender)
    assert sms_only.strategy_for("EMAIL") is dev_outbox()
    both = build_sender({"SMTP_HOST": "smtp.example.test", "SMS_GATEWAY_URL": "https://sms.example.test/send"})
    assert isinstance(both, ChannelRouter) and isinstance(both, MessageSender)
    assert not isinstance(dev_outbox(), ChannelRouter) and isinstance(dev_outbox(), OutboxSender)
