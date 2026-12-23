"""ChatController: patient dashboard with the clinic assistant (UC-17, UC-18) and /api/v1/chat."""
from ..middleware import rate_limit
from ..middleware.rate_limit import rate_limited
from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.assistant_service import TICKET_NOTICE_PREFIX_AR, AssistantService
from ..services.booking_service import BookingService
from .responses import database, json_body, json_ok

chat_bp = Blueprint("chat", __name__)
chat_api_bp = Blueprint("chat_api", __name__, url_prefix="/api/v1/chat")

SUGGESTED_QUESTIONS = (
    "What are the clinic opening hours?",
    "How can I cancel my appointment?",
    "Can I reschedule my appointment?",
    "Which insurance cards do you accept?",
    "Where is the clinic located?",
    "What happens if I arrive late?",
)
SESSION_LAST_ANSWER = "assistant_last_answer"
PROVIDER_NAMES = {"groq": "Groq", "openai": "OpenAI", "gemini": "Gemini"}


def _assistant():
    return AssistantService(database(), current_app.config)


def mode_label(mode, config=None):
    """Badge text: "Groq Active" for the configured provider, "<Name> Fallback" for a fallback, "Extractive Mode"."""
    if not mode:
        return None
    if mode == "extractive":
        return "Extractive Mode"
    primary = ((config or current_app.config).get("LLM_PROVIDER") or "").strip().lower()
    name = PROVIDER_NAMES.get(mode, mode.title())
    return f"{name} Active" if mode == primary or not primary else f"{name} Fallback"


def suggested_action(result):
    """A page that can do what the patient seems to want. A link only: booking pages keep their own checks."""
    intent = result.get("intent")
    if intent == "admin_action":
        return None  # patients cannot open admin pages; the reply tells them to ask the staff
    if intent == "book":
        return {"label": "Find a doctor and book", "url": url_for("booking.doctor_search")}
    if intent in ("cancel", "reschedule"):
        return {"label": "Open my appointments", "url": url_for("booking.my_appointments")}
    if intent == "find_doctor" and result.get("doctor_name"):
        return {"label": f"See {result['doctor_name']}'s free times",
                "url": url_for("booking.doctor_search", q=result["doctor_name"])}
    return None


def decorate(result):
    if result.get("kind") == "tool":  # live database answer: its own confirmation buttons replace the page link
        return {**result, "mode_label": "Live clinic data", "suggested_action": None}
    return {**result, "mode_label": mode_label(result.get("mode")), "suggested_action": suggested_action(result)}


# ---------- pages (View: patient_dashboard.html) ----------
@chat_bp.get("/dashboard")
@role_required(Role.PATIENT)
def dashboard():
    actor = require_actor()
    appointments = BookingService(database()).my_appointments(actor)["upcoming"]
    return render_template("patient_dashboard.html", appointments=appointments,
                           chat=_assistant().conversation(actor), suggestions=SUGGESTED_QUESTIONS,
                           last_answer=session.get(SESSION_LAST_ANSWER))


@chat_bp.post("/assistant/ask")
@rate_limited(rate_limit.CHAT_USER, rate_limit.CHAT_USER_DAY)
@role_required(Role.PATIENT)
def ask():
    result = decorate(_assistant().ask(require_actor(), request.form.get("question")))
    # badges of the newest answer survive the redirect; nothing about them is stored in the database
    session[SESSION_LAST_ANSWER] = {key: result.get(key) for key in (
        "message_id", "confidence", "mode_label", "interpreted_as", "ambiguous", "suggested_action", "intent",
        "kind", "tool", "write")}
    # proposal buttons of a database answer (at most 6, small: the session lives in a signed cookie)
    session[SESSION_LAST_ANSWER]["actions"] = [{key: action.get(key) for key in ("label", "url", "fields", "danger",
                                                                           "method")}
                                               for action in result.get("actions", [])[:6]]
    return redirect(url_for("chat.dashboard", _anchor="assistant"))


@chat_bp.post("/assistant/handoff")
@role_required(Role.PATIENT)
def handoff():
    ticket = _assistant().request_handoff(require_actor())
    arabic = ticket["text"].startswith(TICKET_NOTICE_PREFIX_AR)  # the notice follows the language of the chat
    flash(f"تذكرة الدعم رقم #{ticket['ticket_id']} مفتوحة. تقدر تكمّل كلام مع المساعد." if arabic else
          f"Staff ticket #{ticket['ticket_id']} is open. You can keep chatting with the assistant.", "success")
    return redirect(url_for("chat.dashboard", _anchor="assistant"))


@chat_bp.post("/assistant/new")
@role_required(Role.PATIENT)
def new_conversation():
    _assistant().new_conversation(require_actor())
    session.pop(SESSION_LAST_ANSWER, None)
    return redirect(url_for("chat.dashboard", _anchor="assistant"))


# ---------- JSON API ----------
@chat_api_bp.get("/messages")
@role_required(Role.PATIENT)
def api_conversation():
    return json_ok(_assistant().conversation(require_actor()))


@chat_api_bp.post("/messages")
@rate_limited(rate_limit.CHAT_USER, rate_limit.CHAT_USER_DAY)
@role_required(Role.PATIENT)
def api_ask():
    return json_ok(decorate(_assistant().ask(require_actor(), json_body().get("question"))), 201)


@chat_api_bp.post("/handoff")
@role_required(Role.PATIENT)
def api_handoff():
    return json_ok(_assistant().request_handoff(require_actor()), 201)


@chat_api_bp.post("/new")
@role_required(Role.PATIENT)
def api_new_conversation():
    _assistant().new_conversation(require_actor())
    return json_ok({"closed": True})
