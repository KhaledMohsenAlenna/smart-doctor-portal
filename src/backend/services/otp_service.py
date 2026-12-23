"""One-time codes to a mobile number: sign in (and claim a desk-registered record), verify the phone, re-check identity.

Codes are 6 random digits. Only HMAC-SHA256(SECRET_KEY, "phone|purpose|code") is stored, so a database leak does not
reveal live codes. A code works once, for OTP_TTL_SECONDS (default 5 minutes), and is burnt after OTP_MAX_ATTEMPTS
wrong tries; asking for a new code invalidates the previous one. Throttles per IP and per number live in the
controller (rate_limit rules below) because they need the request. Delivery follows OTP_CHANNELS (SMS, WHATSAPP):
WhatsApp needs the approved authentication template WHATSAPP_TEMPLATE_OTP (or TWILIO_CONTENT_SID_OTP).
"""
import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from sqlalchemy import select

from ..adapters.notify import DeliveryError, OutgoingMessage
from ..middleware import rate_limit
from ..models import Channel, OtpCode, OtpPurpose, User, utcnow
from ..models.exceptions import DomainException, ValidationException
from . import notification_templates
from .messaging import template_for
from .phone import normalize_phone

logger = logging.getLogger(__name__)

SEND_PHONE = rate_limit.Rule("otp_send_phone", 3, 600)
SEND_PHONE_DAY = rate_limit.Rule("otp_send_phone_day", 10, 86_400)
SEND_IP = rate_limit.Rule("otp_send_ip", 10, 3600)
VERIFY_PHONE = rate_limit.Rule("otp_verify_phone", 10, 900)
VERIFY_IP = rate_limit.Rule("otp_verify_ip", 30, 900)
INVALID_CODE = "That code is not valid or has expired. Ask for a new one."


class OtpDeliveryException(DomainException):
    status_code = 503
    error_code = "OTP_NOT_SENT"
    default_message = "We could not send the code right now. Please try again in a few minutes."


def phone_key(phone):
    """Rate-limit subject for a number: a hash, so no phone number is kept in the limiter."""
    return "phone:" + hashlib.sha256((phone or "").encode()).hexdigest()[:32]


def check_send_limits(phone):
    rate_limit.check(SEND_IP)
    rate_limit.check(SEND_PHONE, subject=phone_key(phone))
    rate_limit.check(SEND_PHONE_DAY, subject=phone_key(phone))


def check_verify_limits(phone):
    rate_limit.check(VERIFY_IP)
    rate_limit.check(VERIFY_PHONE, subject=phone_key(phone))


class OtpService:
    def __init__(self, database, config, senders=None):
        self._database = database
        self._config = config or {}
        self._senders = senders or {}

    @property
    def _session(self):
        return self._database.session

    def _hash(self, phone, purpose, code):
        key = (self._config.get("SECRET_KEY") or "").encode()
        return hmac.new(key, f"{phone}|{purpose.value}|{code}".encode(), hashlib.sha256).hexdigest()

    @property
    def ttl(self):
        return int(self._config.get("OTP_TTL_SECONDS", 300))

    def _channels(self):
        names = (self._config.get("OTP_CHANNELS") or "SMS").upper().replace(" ", "").split(",")
        return [Channel(name) for name in names if name in ("SMS", "WHATSAPP")] or [Channel.SMS]

    def find_user_by_phone(self, phone):
        return self._session.execute(select(User).where(User.phone_e164 == phone, User.deleted_at.is_(None))
                                     ).scalar_one_or_none()

    def issue(self, phone_raw, purpose, user=None, ip_address=None, now=None):
        """Creates and sends a code. Returns the E.164 number. Raises OtpDeliveryException if no channel works."""
        now = now or utcnow()
        phone = normalize_phone(phone_raw)
        if phone is None:
            raise ValidationException("Enter a valid mobile number, e.g. 01001234567.")
        code = f"{secrets.randbelow(1_000_000):06d}"
        with self._database.transaction():
            for old in self._session.execute(select(OtpCode).where(
                    OtpCode.phone_e164 == phone, OtpCode.purpose == purpose, OtpCode.used_at.is_(None))).scalars():
                old.used_at = now  # only the newest code works
            record = OtpCode(phone_e164=phone, purpose=purpose, user_id=user.user_id if user else None,
                             code_hash=self._hash(phone, purpose, code), channel=Channel.SMS, attempts=0,
                             expires_at=now + timedelta(seconds=self.ttl), ip_address=(ip_address or "")[:45] or None,
                             created_at=now)
            self._session.add(record)
            self._session.flush()
            otp_id = record.otp_id
        channel = self._deliver(phone, code, (user.preferred_language if user else None) or "en")
        with self._database.transaction():
            record = self._session.get(OtpCode, otp_id)
            if channel is None:
                record.used_at = now  # never usable: nobody received it
            else:
                record.channel = channel
        if channel is None:
            raise OtpDeliveryException()
        logger.info("otp_sent purpose=%s channel=%s", purpose.value, channel.value)
        return phone

    def _deliver(self, phone, code, language):
        minutes = max(1, self.ttl // 60)
        body = notification_templates.otp_text(language, code, minutes)
        for channel in self._channels():
            sender = self._senders.get(channel)
            if sender is None:
                continue
            template = None
            if channel == Channel.WHATSAPP:
                template = template_for(self._config, "OTP", language, [code], url_button=code)
                if template is None:
                    logger.info("otp_whatsapp_skipped reason=template_not_configured")
                    continue
            try:
                sender.send(OutgoingMessage(channel, phone, body, template=template))
                return channel
            except DeliveryError as error:
                logger.warning("otp_delivery_failed channel=%s reason=%s", channel.value, error.reason)
        return None

    def verify(self, phone_raw, purpose, code, now=None):
        """The live code record when `code` is right (and marks it used). Raises ValidationException otherwise."""
        now = now or utcnow()
        phone = normalize_phone(phone_raw)
        code = "".join(ch for ch in str(code or "") if ch.isdigit())[:6]
        if phone is None or len(code) != 6:
            raise ValidationException(INVALID_CODE)
        error = None
        with self._database.transaction():
            statement = (select(OtpCode).where(OtpCode.phone_e164 == phone, OtpCode.purpose == purpose,
                                               OtpCode.used_at.is_(None))
                         .order_by(OtpCode.otp_id.desc()).limit(1))
            if not self._database.is_sqlite:
                statement = statement.with_for_update()
            record = self._session.execute(statement).scalar_one_or_none()
            if record is None or not record.is_live(now):
                error = ValidationException(INVALID_CODE)
            else:
                record.attempts = (record.attempts or 0) + 1
                if not hmac.compare_digest(record.code_hash, self._hash(phone, purpose, code)):
                    if record.attempts >= int(self._config.get("OTP_MAX_ATTEMPTS", 5)):
                        record.used_at = now  # burnt: too many wrong tries
                    error = ValidationException(INVALID_CODE)
                else:
                    record.used_at = now
        if error is not None:  # raised after the commit, so the attempt counter is saved
            raise error
        return record
