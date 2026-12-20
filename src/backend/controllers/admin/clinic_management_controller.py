"""ClinicManagementController: clinic-admin screens added in Phase 5 (CLINIC_ADMIN only).

GET   /admin/users                               UC-28 accounts of the clinic
POST  /admin/users/<id>/status                   UC-28 ACTIVE | SUSPENDED | DISABLED
POST  /admin/users/<id>/unlock                   UC-28 clear a login lockout
GET   /admin/policy, POST /admin/policy          UC-29 booking policy
GET   /admin/exceptions                          UC-30 booked appointments inside a doctor's time off
POST  /admin/exceptions/<appointment_id>         UC-30 resolution=cancel|keep
GET   /admin/reports[?from=&to=&format=csv]      UC-33 reports
POST  /admin/jobs/run                            UC-37..41 run the background jobs now
JSON: /api/v1/admin/users, /api/v1/admin/users/<id>/status (PATCH), /api/v1/admin/users/<id>/unlock (POST),
      /api/v1/admin/policy (GET, PUT), /api/v1/admin/exceptions (GET), /api/v1/admin/exceptions/<id> (POST),
      /api/v1/admin/reports (GET), /api/v1/admin/jobs/run (POST)
"""
from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, url_for

from ...middleware.auth import require_actor, role_required
from ...models import Role
from ...models.exceptions import DomainException, ValidationException
from ...services.availability_service import AvailabilityService
from ...services.clinic_management_service import POLICY_LIMITS, ClinicManagementService
from ...services.jobs import JOB_NAMES, run_jobs
from ..common.responses import database, json_body, json_ok

management_bp = Blueprint("management", __name__, url_prefix="/admin")
management_api_bp = Blueprint("management_api", __name__, url_prefix="/api/v1/admin")
ADMIN = Role.CLINIC_ADMIN


def _service():
    return ClinicManagementService(database())


def _availability():
    return AvailabilityService(database())


# ---------- UC-28 ----------
@management_bp.get("/users")
@role_required(ADMIN)
def users():
    return render_template("admin_users.html", users=_service().list_users(require_actor()))


@management_bp.post("/users/<int:user_id>/status")
@role_required(ADMIN)
def set_user_status(user_id):
    result = _service().set_status(require_actor(), user_id, request.form.get("status"))
    flash(f"Account #{user_id} is now {result['status'].lower()}.", "success")
    return redirect(url_for("management.users"))


@management_bp.post("/users/<int:user_id>/unlock")
@role_required(ADMIN)
def unlock_user(user_id):
    _service().unlock(require_actor(), user_id)
    flash(f"Account #{user_id} is unlocked.", "success")
    return redirect(url_for("management.users"))


# ---------- UC-29 ----------
@management_bp.route("/policy", methods=["GET", "POST"])
@role_required(ADMIN)
def policy():
    actor = require_actor()
    errors, status, values = {}, 200, None
    if request.method == "POST":
        values = {field: request.form.get(field, "") for field in POLICY_LIMITS}
        try:
            _service().save_policy(actor, values)
        except ValidationException as failure:
            errors, status = failure.details or {"form": failure.message}, 422
        else:
            flash("The booking policy was saved. It applies to new bookings and changes at once.", "success")
            return redirect(url_for("management.policy"))
    return render_template("admin_policy.html", policy=values or _service().get_policy(actor), limits=POLICY_LIMITS,
                           errors=errors), status


# ---------- UC-30 ----------
@management_bp.get("/exceptions")
@role_required(ADMIN)
def exceptions():
    return render_template("admin_exceptions.html", rows=_availability().schedule_exceptions(require_actor()))


@management_bp.post("/exceptions/<int:appointment_id>")
@role_required(ADMIN)
def resolve_exception(appointment_id):
    result = _availability().resolve_exception(require_actor(), appointment_id, request.form.get("resolution"))
    flash(f"Appointment #{appointment_id}: "
          f"{'cancelled and the patient notified' if result['resolution'] == 'cancel' else 'kept'}.", "success")
    return redirect(url_for("management.exceptions"))


# ---------- UC-33 ----------
@management_bp.get("/reports")
@role_required(ADMIN)
def reports():
    actor = require_actor()
    from_text, to_text = request.args.get("from") or None, request.args.get("to") or None
    if request.args.get("format") == "csv":
        body = _service().report_csv(actor, from_text, to_text)
        return Response(body, mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=clinic_report.csv"})
    try:
        data, error = _service().report(actor, from_text, to_text), None
    except ValidationException as failure:
        data, error = _service().report(actor), failure.message
    return render_template("admin_reports.html", report=data, error=error)


# ---------- UC-37 .. UC-41 ----------
@management_bp.post("/jobs/run")
@role_required(ADMIN)
def run_background_jobs():
    _service().clinic_of(require_actor())  # admin with a clinic only
    names = [name for name in request.form.getlist("job") if name in JOB_NAMES] or None
    results = run_jobs(database(), current_app.config, names)
    summary = "; ".join(f"{name}: " + ", ".join(f"{key} {value}" for key, value in result.items())
                        for name, result in results.items())
    flash(f"Jobs finished. {summary}", "success")
    return redirect(request.referrer if request.referrer and request.referrer.startswith(request.host_url)
                    else url_for("management.reports"))


# ---------- JSON API ----------
@management_api_bp.get("/users")
@role_required(ADMIN)
def api_users():
    return json_ok(_service().list_users(require_actor()))


@management_api_bp.patch("/users/<int:user_id>/status")
@role_required(ADMIN)
def api_set_user_status(user_id):
    return json_ok(_service().set_status(require_actor(), user_id, json_body().get("status")))


@management_api_bp.post("/users/<int:user_id>/unlock")
@role_required(ADMIN)
def api_unlock_user(user_id):
    return json_ok(_service().unlock(require_actor(), user_id))


@management_api_bp.get("/policy")
@role_required(ADMIN)
def api_policy():
    return json_ok(_service().get_policy(require_actor()))


@management_api_bp.put("/policy")
@role_required(ADMIN)
def api_save_policy():
    return json_ok(_service().save_policy(require_actor(), json_body()))


@management_api_bp.get("/exceptions")
@role_required(ADMIN)
def api_exceptions():
    return json_ok(_availability().schedule_exceptions(require_actor()))


@management_api_bp.post("/exceptions/<int:appointment_id>")
@role_required(ADMIN)
def api_resolve_exception(appointment_id):
    return json_ok(_availability().resolve_exception(require_actor(), appointment_id,
                                                     json_body().get("resolution")))


@management_api_bp.get("/reports")
@role_required(ADMIN)
def api_reports():
    return json_ok(_service().report(require_actor(), request.args.get("from"), request.args.get("to")))


@management_api_bp.post("/jobs/run")
@role_required(ADMIN)
def api_run_jobs():
    _service().clinic_of(require_actor())
    body = request.get_json(silent=True) or {}
    names = body.get("jobs") or None
    try:
        return json_ok(run_jobs(database(), current_app.config, names))
    except ValueError as error:
        raise ValidationException(str(error)) from error
