"""AdminOpsController: Phase 5 admin operations console (/admin/ops) and AI copilot (/admin/copilot).

Clinic admins only (403 for every other role); every record is limited to the admin's clinic by
the services. Writes go through the confirmation gate.
"""
from flask import Blueprint, current_app, render_template, request, url_for, session

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.admin_copilot_service import AdminCopilotService
from ..services.admin_ops_service import AdminOpsService
from ..services.doctor_directory_service import DoctorDirectoryService
from .phase5_support import confirm_then_apply, register_status_pages
from .responses import database

admin_ops_bp = Blueprint("admin_ops", __name__, url_prefix="/admin")
register_status_pages(admin_ops_bp)


def _ops():
    return AdminOpsService(database(), current_app.config)


def _copilot():
    return AdminCopilotService(database(), current_app.config)


# ---------- operations console ----------
@admin_ops_bp.get("/ops")
@role_required(Role.CLINIC_ADMIN)
def ops_page():
    ops, actor = _ops(), require_actor()
    directory = DoctorDirectoryService(database())
    specialty_id = request.args.get("specialty_id", type=int)
    absence_doctor = request.args.get("absence_doctor", type=int)
    from ..services.schedule_conflict_service import ScheduleConflictService

    from ..services.messaging import no_show_metrics
    from ..services.worker_health import WorkerHealth

    return render_template("admin_ops.html", overview=ops.overview(actor), worker=WorkerHealth(database()).status(),
                           messaging=no_show_metrics(database(), ops.clinic_id_of(actor)),
                           conflicts=ScheduleConflictService(database(), current_app.config).queue(actor),
                           specialties=directory.list_specialties(), doctors=directory.list_doctors(actor),
                           precheck=ops.specialty_precheck(actor, specialty_id) if specialty_id else None,
                           absence=(ops.absence_preview(actor, absence_doctor, request.args.get("absence_date"))
                                    if absence_doctor else None))


@admin_ops_bp.post("/ops/doctors/<int:doctor_id>/deactivate")
@role_required(Role.CLINIC_ADMIN)
def deactivate_doctor(doctor_id):
    ops, actor = _ops(), require_actor()
    return confirm_then_apply(
        "doctor.deactivate", doctor_id,
        preview=lambda: ops.preview_doctor_deactivation(actor, doctor_id),
        apply=lambda payload: ops.apply_doctor_deactivation(actor, doctor_id),
        submit_url=url_for("admin_ops.deactivate_doctor", doctor_id=doctor_id),
        back_url=url_for("admin_ops.ops_page"), success="Doctor deactivated.")


@admin_ops_bp.post("/ops/absence/<int:doctor_id>")
@role_required(Role.CLINIC_ADMIN)
def absence_notice(doctor_id):
    ops, actor = _ops(), require_actor()
    day = request.form.get("date") or None
    return confirm_then_apply(
        "doctor.absence_notice", doctor_id,
        preview=lambda: ops.preview_absence_notice(actor, doctor_id, day),
        apply=lambda payload: ops.apply_absence_notice(actor, doctor_id, payload.get("date")),
        submit_url=url_for("admin_ops.absence_notice", doctor_id=doctor_id),
        back_url=url_for("admin_ops.ops_page", absence_doctor=doctor_id, absence_date=day),
        success="Patients notified. Their appointments were not moved.", payload={"date": day})


# ---------- AI operations copilot ----------
@admin_ops_bp.get("/copilot")
@role_required(Role.CLINIC_ADMIN)
def copilot_page():
    copilot, actor = _copilot(), require_actor()
    return render_template("admin_copilot.html", handles_chats=copilot.handles_patient_chats(actor),
                           assistant_result=session.pop("assistant_tool_result", None),
                           queue=copilot.support_queue(actor), unanswered=copilot.unanswered_queries(actor),
                           flags=copilot.document_flags(actor),
                           min_score=current_app.config.get("RAG_MIN_SCORE", 0.14))


@admin_ops_bp.post("/copilot/handoffs/<int:handoff_id>/reply")
@role_required(Role.CLINIC_ADMIN)
def support_reply(handoff_id):
    copilot, actor = _copilot(), require_actor()
    return confirm_then_apply(
        "handoff.reply", handoff_id,
        preview=lambda: copilot.preview_reply(actor, handoff_id),
        apply=lambda payload: copilot.send_reply(actor, handoff_id, request.form.get("reply")),
        submit_url=url_for("admin_ops.support_reply", handoff_id=handoff_id),
        back_url=url_for("admin_ops.copilot_page"), success="Reply sent and request resolved.",
        reply_field="reply")
