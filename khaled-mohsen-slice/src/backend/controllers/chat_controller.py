"""ChatController: patient dashboard with the clinic assistant (UC-17, UC-18) and /api/v1/chat."""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.assistant_service import AssistantService
from ..services.booking_service import BookingService
from .responses import database, json_body, json_ok

chat_bp = Blueprint("chat", __name__)
chat_api_bp = Blueprint("chat_api", __name__, url_prefix="/api/v1/chat")

SUGGESTED_QUESTIONS = (
    "How can I cancel my appointment?",
    "What are the clinic opening hours?",
    "Which insurance cards do you accept?",
)


def _assistant():
    return AssistantService(database(), current_app.config)


# ---------- pages (View: patient_dashboard.html) ----------
@chat_bp.get("/dashboard")
@role_required(Role.PATIENT)
def dashboard():
    actor = require_actor()
    appointments = BookingService(database()).my_appointments(actor)["upcoming"]
    return render_template("patient_dashboard.html", appointments=appointments,
                           chat=_assistant().conversation(actor), suggestions=SUGGESTED_QUESTIONS)


@chat_bp.post("/assistant/ask")
@role_required(Role.PATIENT)
def ask():
    _assistant().ask(require_actor(), request.form.get("question"))
    return redirect(url_for("chat.dashboard", _anchor="assistant"))


@chat_bp.post("/assistant/handoff")
@role_required(Role.PATIENT)
def handoff():
    _assistant().request_handoff(require_actor())
    flash("Your request was sent to the clinic staff.", "success")
    return redirect(url_for("chat.dashboard", _anchor="assistant"))


@chat_bp.post("/assistant/new")
@role_required(Role.PATIENT)
def new_conversation():
    _assistant().new_conversation(require_actor())
    return redirect(url_for("chat.dashboard", _anchor="assistant"))


# ---------- JSON API ----------
@chat_api_bp.get("/messages")
@role_required(Role.PATIENT)
def api_conversation():
    return json_ok(_assistant().conversation(require_actor()))


@chat_api_bp.post("/messages")
@role_required(Role.PATIENT)
def api_ask():
    return json_ok(_assistant().ask(require_actor(), json_body().get("question")), 201)


@chat_api_bp.post("/handoff")
@role_required(Role.PATIENT)
def api_handoff():
    return json_ok(_assistant().request_handoff(require_actor()), 201)


@chat_api_bp.post("/new")
@role_required(Role.PATIENT)
def api_new_conversation():
    _assistant().new_conversation(require_actor())
    return json_ok({"closed": True})
