"""OpsController: Phase 5 shared read-only views (/ops/audit-log, /ops/notifications).

Clinic admins (their clinic) and doctors (themselves only); 403 for every other role.
"""
from flask import Blueprint, current_app, render_template, request

from ...middleware.auth import require_actor, role_required
from ...models import Role
from ...services.ops_views_service import OpsViewsService
from ..common.phase5_support import register_status_pages
from ..common.responses import database

ops_bp = Blueprint("ops", __name__, url_prefix="/ops")
register_status_pages(ops_bp)


def _service():
    return OpsViewsService(database(), current_app.config)


@ops_bp.get("/audit-log")
@role_required(Role.CLINIC_ADMIN, Role.DOCTOR)
def audit_log():
    return render_template("ops_audit_log.html", log=_service().audit_log(require_actor(), request.args.get("action")))


@ops_bp.get("/notifications")
@role_required(Role.CLINIC_ADMIN, Role.DOCTOR)
def notifications():
    return render_template("ops_notifications.html", data=_service().notifications(require_actor()))
