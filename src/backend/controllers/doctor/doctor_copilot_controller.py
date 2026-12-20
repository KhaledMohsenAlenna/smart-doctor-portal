"""DoctorCopilotController: Phase 5 doctor AI copilot workspace (/doctor/copilot).

The doctor always comes from the session; every slot or appointment id in the URL is checked
against that doctor by DoctorCopilotService (403 otherwise). Writes go through the confirmation gate.
"""
from flask import Blueprint, current_app, render_template, request, url_for, session

from ...middleware.auth import require_actor, role_required
from ...models import Role
from ...services.doctor_copilot_service import DoctorCopilotService
from ..common.phase5_support import confirm_then_apply, register_status_pages
from ..common.responses import database

doctor_copilot_bp = Blueprint("doctor_copilot", __name__, url_prefix="/doctor/copilot")
register_status_pages(doctor_copilot_bp)


def _service():
    return DoctorCopilotService(database(), current_app.config)


def _back(day=None):
    return url_for("doctor_copilot.page", date=day or request.form.get("date") or None)


@doctor_copilot_bp.get("")
@role_required(Role.DOCTOR)
def page():
    service, actor = _service(), require_actor()
    day, status = request.args.get("date"), request.args.get("status")
    schedule = service.schedule(actor, day, status)
    brief_id = request.args.get("brief", type=int)
    return render_template("doctor_copilot.html", schedule=schedule,
                           assistant_result=session.pop("assistant_tool_result", None),
                           slots=service.slots(actor, schedule["date"]),
                           brief=service.pre_visit_brief(actor, brief_id) if brief_id else None,
                           lookup=service.protocol_lookup(actor, request.args.get("q")),
                           question=request.args.get("q", ""))


@doctor_copilot_bp.post("/slots/<int:slot_id>/<action>")
@role_required(Role.DOCTOR)
def slot_action(slot_id, action):
    service, actor = _service(), require_actor()
    return confirm_then_apply(
        f"slot.{action}", slot_id,
        preview=lambda: service.preview_slot_action(actor, slot_id, action),
        apply=lambda payload: service.apply_slot_action(actor, slot_id, action),
        submit_url=url_for("doctor_copilot.slot_action", slot_id=slot_id, action=action, date=request.args.get("date")),
        back_url=_back(request.args.get("date")),
        success="Slot closed." if action == "close" else "Slot reopened.")


@doctor_copilot_bp.post("/appointments/<int:appointment_id>/reschedule-request")
@role_required(Role.DOCTOR)
def reschedule_request(appointment_id):
    service, actor = _service(), require_actor()
    return confirm_then_apply(
        "appointment.reschedule_request", appointment_id,
        preview=lambda: service.preview_reschedule_request(actor, appointment_id),
        apply=lambda payload: service.apply_reschedule_request(actor, appointment_id),
        submit_url=url_for("doctor_copilot.reschedule_request", appointment_id=appointment_id,
                           date=request.args.get("date")),
        back_url=_back(request.args.get("date")),
        success="Reschedule request queued for the patient.")
