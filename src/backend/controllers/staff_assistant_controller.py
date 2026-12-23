"""StaffAssistantController: the assistant for doctors and clinic admins, and one JSON entry point for every role.

POST /assistant/tools/ask      doctor or admin page form; the answer (text + confirmation buttons) is shown once on the
                               page it came from. Nothing is written: buttons open the two-step confirmation pages.
POST /api/v1/assistant/query   JSON {"question"}: patients get the chat answer (stored in their conversation, as
                               POST /api/v1/chat/messages); doctors and admins get a stateless answer.
"""
from ..middleware import rate_limit
from ..middleware.rate_limit import rate_limited
from flask import Blueprint, current_app, redirect, request, session, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.assistant_service import AssistantService
from .chat_controller import decorate
from .phase5_support import register_status_pages
from .responses import database, json_body, json_ok

SESSION_TOOL_RESULT = "assistant_tool_result"
HOME = {Role.DOCTOR: "doctor_copilot.page", Role.CLINIC_ADMIN: "admin_ops.copilot_page"}

staff_assistant_bp = Blueprint("staff_assistant", __name__)
assistant_api_bp = Blueprint("assistant_api", __name__, url_prefix="/api/v1/assistant")
register_status_pages(staff_assistant_bp)  # wrong role: a real 403 page, not a flash and redirect


def _assistant():
    return AssistantService(database(), current_app.config)


def compact(result):
    """What the page needs to show the answer once; kept small because it lives in the signed session cookie."""
    return {"question": result.get("question", "")[:200], "kind": result["kind"], "text": result["text"][:1500],
            "sources": result.get("sources", [])[:5], "tool": result.get("tool"), "write": result.get("write"),
            "mode_label": result.get("mode_label"), "confidence": result.get("confidence"),
            "actions": [{key: action.get(key) for key in ("label", "url", "fields", "danger")}
                        for action in result.get("actions", [])[:6]]}


@staff_assistant_bp.post("/assistant/tools/ask")
@rate_limited(rate_limit.ASSISTANT_QUERY_USER)
@role_required(Role.DOCTOR, Role.CLINIC_ADMIN)
def staff_ask():
    actor = require_actor()
    question = request.form.get("question", "")
    result = decorate(_assistant().query(actor, question))
    session[SESSION_TOOL_RESULT] = compact({**result, "question": question})
    return redirect(url_for(HOME[actor.role], _anchor="assistant-tools"))


@assistant_api_bp.post("/query")
@rate_limited(rate_limit.ASSISTANT_QUERY_USER)
@role_required(Role.PATIENT, Role.DOCTOR, Role.CLINIC_ADMIN)
def api_query():
    actor, question = require_actor(), json_body().get("question")
    if actor.role == Role.PATIENT:
        return json_ok(decorate(_assistant().ask(actor, question)), 201)
    return json_ok(decorate(_assistant().query(actor, question)))
