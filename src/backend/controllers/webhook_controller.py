"""Inbound WhatsApp / SMS webhooks (two-way messaging). No session, no CSRF token: the provider's signature is the
authentication, checked with a constant-time comparison before anything is read.

GET  /webhooks/whatsapp   Meta subscription handshake (hub.verify_token must equal WHATSAPP_VERIFY_TOKEN)
POST /webhooks/whatsapp   Meta WhatsApp Cloud API events; X-Hub-Signature-256 = HMAC-SHA256(WHATSAPP_APP_SECRET, body)
POST /webhooks/twilio     Twilio WhatsApp / SMS; X-Twilio-Signature = Base64(HMAC-SHA1(TWILIO_AUTH_TOKEN,
                          TWILIO_WEBHOOK_URL + sorted form fields))
Unsigned or wrongly signed requests get 403 and change nothing; an unconfigured secret answers 503 (never "accept
everything"). Each message is applied once (inbound_messages has a unique provider id), so provider retries are safe.
"""
import base64
import hashlib
import hmac
import logging

from flask import Blueprint, Response, abort, current_app, jsonify, request

from ..adapters.notify import senders_for
from ..middleware import rate_limit
from ..models import Channel
from ..services.messaging import ReplyService
from .responses import database

logger = logging.getLogger(__name__)

webhooks_bp = Blueprint("webhooks", __name__, url_prefix="/webhooks")

WEBHOOK_IP = rate_limit.Rule("webhook_ip", 600, 60)
MAX_BODY_BYTES = 256 * 1024


def _replies():
    return ReplyService(database(), current_app.config, senders_for(current_app))


def _body():
    if (request.content_length or 0) > MAX_BODY_BYTES:
        abort(413)
    return request.get_data(cache=True)


def meta_signature_ok(secret, body, header):
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


def twilio_signature(token, url, params):
    data = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    return base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()


def twilio_signature_ok(token, url, params, header):
    if not token or not header:
        return False
    return hmac.compare_digest(twilio_signature(token, url, params), header)


# ---------- Meta WhatsApp Cloud API ----------
@webhooks_bp.get("/whatsapp")
def meta_verify():
    token = current_app.config.get("WHATSAPP_VERIFY_TOKEN")
    if not token:
        abort(503)
    if request.args.get("hub.mode") == "subscribe" and \
            hmac.compare_digest(request.args.get("hub.verify_token", ""), token):
        return Response(request.args.get("hub.challenge", ""), mimetype="text/plain")
    abort(403)


def _meta_messages(event):
    """(message id, from, text, payload) for each user message in a Meta webhook body."""
    for entry in event.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for message in value.get("messages") or []:
                kind = message.get("type")
                text = payload = None
                if kind == "text":
                    text = (message.get("text") or {}).get("body")
                elif kind == "button":
                    button = message.get("button") or {}
                    payload, text = button.get("payload"), button.get("text")
                elif kind == "interactive":
                    reply = (message.get("interactive") or {}).get("button_reply") or {}
                    payload, text = reply.get("id"), reply.get("title")
                yield message.get("id"), message.get("from"), text, payload


@webhooks_bp.post("/whatsapp")
def meta_inbound():
    rate_limit.check(WEBHOOK_IP)
    secret = current_app.config.get("WHATSAPP_APP_SECRET")
    if not secret:
        abort(503)
    body = _body()
    if not meta_signature_ok(secret, body, request.headers.get("X-Hub-Signature-256", "")):
        logger.warning("webhook_signature_rejected provider=meta")
        abort(403)
    event = request.get_json(silent=True) or {}
    outcomes = []
    service = _replies()
    for message_id, sender, text, payload in _meta_messages(event):
        outcomes.append(service.handle("META", message_id, Channel.WHATSAPP, "+" + str(sender or "").lstrip("+"),
                                       text=text, payload=payload))
    return jsonify({"received": len(outcomes)})  # 200 quickly; statuses (delivered/read) are acknowledged only


# ---------- Twilio (WhatsApp and SMS) ----------
@webhooks_bp.post("/twilio")
def twilio_inbound():
    rate_limit.check(WEBHOOK_IP)
    token = current_app.config.get("TWILIO_AUTH_TOKEN")
    if not token:
        abort(503)
    _body()
    params = request.form.to_dict()
    url = current_app.config.get("TWILIO_WEBHOOK_URL") or \
        current_app.config.get("PUBLIC_BASE_URL", "").rstrip("/") + request.path
    if not twilio_signature_ok(token, url, params, request.headers.get("X-Twilio-Signature", "")):
        logger.warning("webhook_signature_rejected provider=twilio")
        abort(403)
    sender = params.get("From", "")
    channel = Channel.WHATSAPP if sender.lower().startswith("whatsapp:") else Channel.SMS
    _replies().handle("TWILIO", params.get("MessageSid") or params.get("SmsSid"), channel, sender,
                      text=params.get("Body"), payload=params.get("ButtonPayload"))
    return Response("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response></Response>", mimetype="text/xml")
