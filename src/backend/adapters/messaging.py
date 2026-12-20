"""Outgoing e-mail / SMS (Adapter + Strategy patterns).

MessageSender is the interface the services use: send(channel, to, subject, body). Adapters implement it:

  OutboxSender      default. Writes every message to the log and keeps the newest ones in memory (the "dev outbox"),
                    so verification and reset links can be shown in development and asserted in tests.
  SmtpSender        wraps Python's smtplib when SMTP_HOST is set (e-mail).
  SmsGatewaySender  posts JSON to an HTTP SMS gateway when SMS_GATEWAY_URL is set (SMS).

ChannelRouter is the Strategy context: it holds one sending strategy per channel (EMAIL, SMS) and picks it from the
notification's channel, so a channel's provider changes in build_sender() without touching the callers.
The notification dispatch job and the account service never know which one is active.
"""
import json
import logging
import smtplib
import threading
from collections import deque
from email.message import EmailMessage
from urllib import error as urlerror
from urllib import request as urlrequest

logger = logging.getLogger(__name__)


class DeliveryError(Exception):
    """The provider refused or could not take the message; the caller schedules a retry."""


class MessageSender:
    name = "abstract"

    def send(self, channel, to, subject, body):
        raise NotImplementedError


class OutboxSender(MessageSender):
    name = "outbox"
    MAX_KEPT = 200

    def __init__(self):
        self._messages = deque(maxlen=self.MAX_KEPT)
        self._lock = threading.Lock()

    def send(self, channel, to, subject, body):
        if not to:
            raise DeliveryError("no recipient address")
        message = {"channel": getattr(channel, "value", channel), "to": to, "subject": subject, "body": body}
        with self._lock:
            self._messages.append(message)
        logger.info("message_sent sender=outbox channel=%s subject=%s", message["channel"], subject)
        return message

    def messages(self, to=None):
        with self._lock:
            return [m for m in self._messages if to is None or m["to"] == to]

    def clear(self):
        with self._lock:
            self._messages.clear()


class SmtpSender(MessageSender):
    name = "smtp"

    def __init__(self, host, port, username=None, password=None, sender="no-reply@cliniccare.test", use_tls=True,
                 timeout=15, fallback=None):
        self._host, self._port = host, int(port)
        self._username, self._password = username, password
        self._from, self._use_tls, self._timeout = sender, use_tls, timeout
        self._fallback = fallback or OutboxSender()

    def send(self, channel, to, subject, body):
        if getattr(channel, "value", channel) != "EMAIL":
            return self._fallback.send(channel, to, subject, body)  # no SMS gateway configured
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = self._from, to, subject
        message.set_content(body)
        try:
            with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as client:
                if self._use_tls:
                    client.starttls()
                if self._username:
                    client.login(self._username, self._password or "")
                client.send_message(message)
        except (OSError, smtplib.SMTPException) as error:
            logger.warning("message_failed sender=smtp reason=%s", type(error).__name__)
            raise DeliveryError(type(error).__name__) from error
        return {"channel": "EMAIL", "to": to, "subject": subject}


class SmsGatewaySender(MessageSender):
    """Adapter for a generic HTTP SMS gateway: POST {"to", "from", "text"} with an optional bearer token."""
    name = "sms-gateway"
    MAX_TEXT = 459  # three concatenated SMS parts

    def __init__(self, url, token=None, sender_id=None, timeout=15, opener=None):
        self._url, self._token, self._sender_id = url, token, sender_id
        self._timeout = timeout
        self._open = opener or urlrequest.urlopen

    def send(self, channel, to, subject, body):
        if not to:
            raise DeliveryError("no phone number")
        text = f"{subject}: {body}" if subject else body
        payload = {"to": to, "text": text[:self.MAX_TEXT]}
        if self._sender_id:
            payload["from"] = self._sender_id
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        http_request = urlrequest.Request(self._url, data=json.dumps(payload).encode("utf-8"), headers=headers,
                                          method="POST")
        try:
            with self._open(http_request, timeout=self._timeout) as response:
                status = getattr(response, "status", 200)
        except (urlerror.URLError, OSError) as failure:
            logger.warning("message_failed sender=sms-gateway reason=%s", type(failure).__name__)
            raise DeliveryError(type(failure).__name__) from failure
        if status >= 300:
            raise DeliveryError(f"gateway status {status}")
        return {"channel": "SMS", "to": to, "subject": subject}


class ChannelRouter(MessageSender):
    """Strategy context: one MessageSender per channel value ("EMAIL", "SMS")."""
    name = "router"

    def __init__(self, strategies):
        self._strategies = dict(strategies)

    def strategy_for(self, channel):
        return self._strategies.get(getattr(channel, "value", channel))

    def send(self, channel, to, subject, body):
        strategy = self.strategy_for(channel)
        if strategy is None:
            raise DeliveryError(f"no sender for channel {getattr(channel, 'value', channel)}")
        return strategy.send(channel, to, subject, body)


_outbox = OutboxSender()  # one process-wide dev outbox (shared by requests and jobs)


def dev_outbox():
    return _outbox


def build_sender(config):
    """Pick the strategy of each channel from the configuration; nothing configured = the dev outbox."""
    email, sms = _outbox, _outbox
    host = config.get("SMTP_HOST")
    if host:
        email = SmtpSender(host, config.get("SMTP_PORT", 587), config.get("SMTP_USERNAME"),
                           config.get("SMTP_PASSWORD"), config.get("SMTP_FROM") or "no-reply@cliniccare.test",
                           bool(config.get("SMTP_USE_TLS", True)), fallback=_outbox)
    gateway = config.get("SMS_GATEWAY_URL")
    if gateway:
        sms = SmsGatewaySender(gateway, config.get("SMS_GATEWAY_TOKEN"), config.get("SMS_SENDER_ID"))
    if email is _outbox and sms is _outbox:
        return _outbox
    return ChannelRouter({"EMAIL": email, "SMS": sms})
