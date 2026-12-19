"""Outgoing e-mail / SMS (Adapter pattern).

MessageSender is the interface the services use: send(channel, to, subject, body). Two adapters implement it:

  OutboxSender  default. Writes every message to the log and keeps the newest ones in memory (the "dev outbox"),
                so verification and reset links can be shown in development and asserted in tests.
  SmtpSender    wraps Python's smtplib when SMTP_HOST is set (e-mail only; SMS stays in the outbox).

The notification dispatch job and the account service never know which one is active.
"""
import logging
import smtplib
import threading
from collections import deque
from email.message import EmailMessage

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


_outbox = OutboxSender()  # one process-wide dev outbox (shared by requests and jobs)


def dev_outbox():
    return _outbox


def build_sender(config):
    host = config.get("SMTP_HOST")
    if host:
        return SmtpSender(host, config.get("SMTP_PORT", 587), config.get("SMTP_USERNAME"),
                          config.get("SMTP_PASSWORD"), config.get("SMTP_FROM") or "no-reply@cliniccare.test",
                          bool(config.get("SMTP_USE_TLS", True)), fallback=_outbox)
    return _outbox
