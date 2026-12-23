"""ScheduleConflictController: doctor time off and the clinic's schedule-conflict queue.

POST /doctor/time-off                              doctor          (two-step: preview, then confirm)
POST /staff/doctors/<doctor_id>/time-off           admin, support  (time off on behalf of a doctor of the clinic)
POST /staff/conflicts/<conflict_id>/<keep|cancel>  admin, support  (two-step)
Every write goes through the confirmation gate; the services check the clinic scope and write the audit log.
"""
from flask import Blueprint, current_app, request, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..models.exceptions import NotFoundException
from ..services.schedule_conflict_service import ScheduleConflictService
from .phase5_support import confirm_then_apply, register_status_pages
from .responses import database

schedule_conflict_bp = Blueprint("schedule_conflicts", __name__)
register_status_pages(schedule_conflict_bp)

TIME_OFF_FIELDS = ("start_date", "end_date", "start_time", "end_time", "reason")


def _service():
    return ScheduleConflictService(database(), current_app.config)


def _period():
    if request.form.get("confirm_token"):
        return {}
    return {name: (request.form.get(name) or "").strip()[:255] for name in TIME_OFF_FIELDS}


def staff_back_url():
    if "reception.console" in current_app.view_functions and require_actor().role == Role.SUPPORT:
        return url_for("reception.console", _anchor="conflicts")
    return url_for("admin_ops.ops_page", _anchor="conflicts")


@schedule_conflict_bp.post("/doctor/time-off")
@role_required(Role.DOCTOR)
def doctor_time_off():
    service, actor, period = _service(), require_actor(), _period()
    return confirm_then_apply(
        "doctor.time_off", "own",
        preview=lambda: service.preview_time_off(actor, period),
        apply=lambda payload: service.apply_time_off(actor, payload),
        submit_url=url_for("schedule_conflicts.doctor_time_off"),
        back_url=url_for("doctor.workspace", _anchor="time-off"),
        success="Time off saved. Booked patients were notified and the clinic staff can see them in the conflict "
                "queue; no appointment was cancelled.", payload=period)


@schedule_conflict_bp.post("/staff/doctors/<int:doctor_id>/time-off")
@role_required(Role.CLINIC_ADMIN, Role.SUPPORT)
def staff_time_off(doctor_id):
    service, actor, period = _service(), require_actor(), _period()
    return confirm_then_apply(
        "staff.time_off", doctor_id,
        preview=lambda: service.preview_time_off(actor, period, doctor_id),
        apply=lambda payload: service.apply_time_off(actor, payload, doctor_id),
        submit_url=url_for("schedule_conflicts.staff_time_off", doctor_id=doctor_id),
        back_url=staff_back_url(),
        success="Time off saved. Booked patients were notified; their appointments wait in the conflict queue.",
        payload=period)


@schedule_conflict_bp.post("/staff/conflicts/<int:conflict_id>/<action>")
@role_required(Role.CLINIC_ADMIN, Role.SUPPORT)
def resolve_conflict(conflict_id, action):
    if action not in ("keep", "cancel"):
        raise NotFoundException("Unknown action.")
    service, actor = _service(), require_actor()
    return confirm_then_apply(
        f"conflict.{action}", conflict_id,
        preview=lambda: service.preview_resolution(actor, conflict_id, action),
        apply=lambda payload: service.apply_resolution(actor, conflict_id, action),
        submit_url=url_for("schedule_conflicts.resolve_conflict", conflict_id=conflict_id, action=action),
        back_url=staff_back_url(),
        success="Appointment kept; conflict closed." if action == "keep" else
        "Appointment cancelled for the patient; they were notified.")
