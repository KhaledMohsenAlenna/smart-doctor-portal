"""Pluggable message senders: e-mail, SMS and WhatsApp.

NOTIFY_EMAIL_BACKEND      console (default) | smtp | none
NOTIFY_SMS_BACKEND        console (default) | twilio | none
NOTIFY_WHATSAPP_BACKEND   none (default) | console | twilio | meta   (meta = WhatsApp Business Cloud API)

Every sender exposes send(OutgoingMessage) and raises DeliveryError(reason) on failure. Reasons are short codes
(timeout, http_401, smtp_auth ...): message bodies, recipients and credentials are never logged or stored.
SMS text is capped to one segment: 160 characters (GSM-7) or 70 when it needs Unicode (Arabic).
WhatsApp: outside the 24-hour customer-service window Meta only delivers pre-approved templates. A message that
carries a TemplateMessage is sent as a template (Meta: name + language + body parameters + quick-reply payloads;
Twilio: ContentSid + ContentVariables); otherwise as free text. services/messaging.py decides which one is allowed.
send() returns the provider's message id (Meta wamid / Twilio SID / console-N) for receipts and support look-ups.
"""
import base64
import json
import logging
import re
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
import itertools
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import make_msgid

from ..models.enums import Channel

logger = logging.getLogger(__name__)

SMS_GSM_LIMIT = 160
SMS_UNICODE_LIMIT = 70
_GSM7 = re.compile(r"^[A-Za-z0-9 @£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ!\"#¤%&'()*+,\-./:;<=>?¡ÄÖÑÜ§¿äöñüà^{}\\\[~\]|€]*$")
_USER_AGENT = "cliniccare-notify/1.0"


class DeliveryError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = str(reason)[:120]


@dataclass
class TemplateMessage:
    """A pre-approved WhatsApp template. params fill {{1}}..{{n}} of the body in order; buttons are quick-reply
    payloads (index 0, 1, ...); url_button fills the dynamic part of a URL / copy-code button (authentication)."""
    kind: str
    name: str = ""
    language: str = "en"
    params: list = field(default_factory=list)
    buttons: list = field(default_factory=list)
    url_button: str = ""
    content_sid: str = ""


@dataclass
class OutgoingMessage:
    channel: Channel
    to: str
    body: str
    subject: str = ""
    template: TemplateMessage = None


def sms_cap(text):
    """One SMS segment: 160 GSM-7 characters, or 70 when the text needs Unicode (e.g. Arabic)."""
    text = " ".join((text or "").split())
    limit = SMS_GSM_LIMIT if _GSM7.match(text) else SMS_UNICODE_LIMIT
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def mask(address):
    """For logs: 'mo***@example.test', '+2010****567'. Never the full address."""
    address = address or ""
    if "@" in address:
        name, _, domain = address.partition("@")
        return f"{name[:2]}***@{domain}"
    return f"{address[:5]}****{address[-3:]}" if len(address) > 8 else "****"


class ConsoleSender:
    """Development / tests: logs a line and keeps the last messages in memory (outbox).

    reveal=True (only FLASK_CONFIG=development with DEBUG) prints the body so a developer can click a verification
    link. Everywhere else the log line carries the channel, the masked recipient, the subject and the body length
    only: never a one-time code, a sign-in / reset link or health details."""

    def __init__(self, channel, keep=200, reveal=False):
        self.channel = channel
        self.outbox = deque(maxlen=keep)
        self.reveal = reveal
        self._ids = itertools.count(1)

    def send(self, message):
        self.outbox.append(message)
        if self.reveal:
            logger.info("notify_console channel=%s to=%s subject=%r\n%s", message.channel.value, mask(message.to),
                        message.subject, message.body)
        else:
            logger.info("notify_console channel=%s to=%s subject=%r template=%s body_chars=%d (body redacted)",
                        message.channel.value, mask(message.to), message.subject,
                        message.template.name if message.template else "-", len(message.body or ""))
        return f"console-{self.channel.value.lower()}-{next(self._ids)}"


class SmtpSender:
    def __init__(self, host, port, username, password, sender, security="starttls", timeout=10):
        self._host, self._port, self._username, self._password = host, int(port), username, password
        self._sender, self._security, self._timeout = sender, (security or "starttls").lower(), timeout
        self.channel = Channel.EMAIL

    def send(self, message):
        email = EmailMessage()
        email["From"] = self._sender
        email["To"] = message.to
        email["Subject"] = message.subject
        email["Message-ID"] = make_msgid(domain=self._sender.rpartition("@")[2].strip("> ") or None)
        email.set_content(message.body)
        context = ssl.create_default_context()
        try:
            if self._security == "ssl":
                server = smtplib.SMTP_SSL(self._host, self._port, timeout=self._timeout, context=context)
            else:
                server = smtplib.SMTP(self._host, self._port, timeout=self._timeout)
            with server:
                if self._security == "starttls":
                    server.starttls(context=context)
                if self._username:
                    server.login(self._username, self._password or "")
                server.send_message(email)
        except smtplib.SMTPAuthenticationError as error:
            raise DeliveryError("smtp_auth") from error
        except smtplib.SMTPRecipientsRefused as error:
            raise DeliveryError("smtp_recipient_refused") from error
        except (smtplib.SMTPException, OSError) as error:
            raise DeliveryError(f"smtp_{type(error).__name__}") from error
        return "smtp"


def _http(request, timeout):
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as error:
        raise DeliveryError(f"http_{error.code}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise DeliveryError("timeout" if "timed out" in str(error).lower() else "network_unreachable") from error


class TwilioSender:
    """Twilio Programmable Messaging: SMS, or WhatsApp when `whatsapp=True` (numbers get the 'whatsapp:' prefix)."""
    API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"

    def __init__(self, account_sid, auth_token, from_number, whatsapp=False, timeout=10):
        self._url = self.API.format(sid=urllib.parse.quote(account_sid))
        self._auth = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()
        self._from, self._whatsapp, self._timeout = from_number, whatsapp, timeout
        self.channel = Channel.WHATSAPP if whatsapp else Channel.SMS

    def send(self, message):
        prefix = "whatsapp:" if self._whatsapp else ""
        fields = {"To": prefix + message.to, "From": prefix + self._from}
        template = message.template
        if self._whatsapp and template is not None and template.content_sid:
            values = list(template.params) + ([template.url_button] if template.url_button else [])
            fields["ContentSid"] = template.content_sid
            fields["ContentVariables"] = json.dumps({str(index): str(value) for index, value in
                                                    enumerate(values, start=1)}, ensure_ascii=False)
        else:
            fields["Body"] = message.body if self._whatsapp else sms_cap(message.body)
        request = urllib.request.Request(self._url, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                         headers={"Authorization": f"Basic {self._auth}",
                                                  "Content-Type": "application/x-www-form-urlencoded",
                                                  "Accept": "application/json", "User-Agent": _USER_AGENT})
        return str(_http(request, self._timeout).get("sid") or "twilio")


class WhatsAppCloudSender:
    """Meta WhatsApp Business Cloud API (free-form text inside the 24-hour window; templates otherwise)."""
    API = "https://graph.facebook.com/v20.0/{phone_id}/messages"

    def __init__(self, token, phone_number_id, timeout=10):
        self._url = self.API.format(phone_id=urllib.parse.quote(str(phone_number_id)))
        self._token, self._timeout = token, timeout
        self.channel = Channel.WHATSAPP

    @staticmethod
    def template_payload(template):
        components = []
        if template.params:
            components.append({"type": "body", "parameters": [{"type": "text", "text": str(value)[:1024]}
                                                              for value in template.params]})
        for index, payload in enumerate(template.buttons):
            components.append({"type": "button", "sub_type": "quick_reply", "index": str(index),
                               "parameters": [{"type": "payload", "payload": str(payload)[:256]}]})
        if template.url_button:
            components.append({"type": "button", "sub_type": "url", "index": str(len(template.buttons)),
                               "parameters": [{"type": "text", "text": str(template.url_button)[:15]}]})
        return {"name": template.name, "language": {"code": template.language}, "components": components}

    def send(self, message):
        payload = {"messaging_product": "whatsapp", "to": message.to.lstrip("+")}
        if message.template is not None and message.template.name:
            payload.update(type="template", template=self.template_payload(message.template))
        else:
            payload.update(type="text", text={"preview_url": False, "body": message.body[:4096]})
        request = urllib.request.Request(self._url, data=json.dumps(payload).encode(), method="POST", headers={
            "Authorization": f"Bearer {self._token}", "Content-Type": "application/json", "User-Agent": _USER_AGENT})
        response = _http(request, self._timeout)
        messages = response.get("messages") or [{}]
        return str(messages[0].get("id") or "meta")


def _build(channel, backend, config):
    backend = (backend or "none").strip().lower()
    timeout = config.get("NOTIFY_TIMEOUT_SECONDS", 10)
    if backend == "console":
        reveal = bool(config.get("DEBUG")) and config.get("CONFIG_NAME") == "development"
        if config.get("CONFIG_NAME") == "production":
            logger.warning("notify_console_in_production channel=%s (messages are NOT delivered)", channel.value)
        return ConsoleSender(channel, reveal=reveal)
    if channel == Channel.EMAIL and backend == "smtp" and config.get("SMTP_HOST"):
        return SmtpSender(config["SMTP_HOST"], config.get("SMTP_PORT", 587), config.get("SMTP_USERNAME"),
                          config.get("SMTP_PASSWORD"), config.get("SMTP_FROM"), config.get("SMTP_SECURITY"), timeout)
    if backend == "twilio" and config.get("TWILIO_ACCOUNT_SID") and config.get("TWILIO_AUTH_TOKEN"):
        if channel == Channel.SMS and config.get("TWILIO_SMS_FROM"):
            return TwilioSender(config["TWILIO_ACCOUNT_SID"], config["TWILIO_AUTH_TOKEN"], config["TWILIO_SMS_FROM"],
                                timeout=timeout)
        if channel == Channel.WHATSAPP and config.get("TWILIO_WHATSAPP_FROM"):
            return TwilioSender(config["TWILIO_ACCOUNT_SID"], config["TWILIO_AUTH_TOKEN"],
                                config["TWILIO_WHATSAPP_FROM"], whatsapp=True, timeout=timeout)
    if channel == Channel.WHATSAPP and backend == "meta" and config.get("WHATSAPP_CLOUD_TOKEN") \
            and config.get("WHATSAPP_PHONE_NUMBER_ID"):
        return WhatsAppCloudSender(config["WHATSAPP_CLOUD_TOKEN"], config["WHATSAPP_PHONE_NUMBER_ID"], timeout)
    if backend not in ("none", ""):
        logger.warning("notify_backend_unusable channel=%s backend=%s (missing settings)", channel.value, backend)
    return None


def build_senders(config):
    """{Channel: sender or None}. A channel without a sender is skipped when queueing and fails when dispatching."""
    return {
        Channel.EMAIL: _build(Channel.EMAIL, config.get("NOTIFY_EMAIL_BACKEND"), config),
        Channel.SMS: _build(Channel.SMS, config.get("NOTIFY_SMS_BACKEND"), config),
        Channel.WHATSAPP: _build(Channel.WHATSAPP, config.get("NOTIFY_WHATSAPP_BACKEND"), config),
    }


def senders_for(app):
    """One set of senders per app (console outboxes survive between requests; tests read them)."""
    senders = app.extensions.get("notify_senders")
    if senders is None:
        senders = app.extensions["notify_senders"] = build_senders(app.config)
    return senders
