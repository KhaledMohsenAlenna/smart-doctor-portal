"""AvailabilityController: doctor time off (UC-22) and the public doctor profile (UC-10).

GET   /doctor/time-off                         time-off form and the coming periods (DOCTOR)
POST  /doctor/time-off                         add a period: OPEN slots blocked, admins told about booked ones
GET   /api/v1/schedule/time-off                coming periods (DOCTOR)
POST  /api/v1/schedule/time-off                JSON {"start_date", "end_date", "start_time"?, "end_time"?, "reason"?}
GET   /api/v1/doctors/<id>/profile             public profile: name, specialty, clinic, bio (everyone)
"""
from flask import Blueprint, flash, redirect, render_template, request, url_for

from ...middleware.auth import require_actor, role_required
from ...models import Role
from ...models.exceptions import DomainException
from ...services.availability_service import AvailabilityService
from ...services.booking_service import BookingService
from ..common.responses import database, json_body, json_ok

availability_bp = Blueprint("availability", __name__)
availability_api_bp = Blueprint("availability_api", __name__, url_prefix="/api/v1")


def _service():
    return AvailabilityService(database())


@availability_bp.route("/doctor/time-off", methods=["GET", "POST"])
@role_required(Role.DOCTOR)
def time_off():
    actor = require_actor()
    form, error, status = {}, None, 200
    if request.method == "POST":
        form = {key: request.form.get(key, "") for key in ("start_date", "start_time", "end_date", "end_time",
                                                            "reason")}
        try:
            result = _service().add_time_off(actor, form)
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            flash(f"Time off saved: {result['blocked_slots']} free slot(s) blocked, "
                  f"{result['affected_appointments']} booked appointment(s) sent to the clinic admin.", "success")
            return redirect(url_for("availability.time_off"))
    return render_template("doctor_time_off.html", periods=_service().list_time_off(actor), form=form,
                           error=error), status


@availability_api_bp.get("/schedule/time-off")
@role_required(Role.DOCTOR)
def api_list_time_off():
    return json_ok(_service().list_time_off(require_actor()))


@availability_api_bp.post("/schedule/time-off")
@role_required(Role.DOCTOR)
def api_add_time_off():
    return json_ok(_service().add_time_off(require_actor(), json_body()), 201)


@availability_api_bp.get("/doctors/<int:doctor_id>/profile")
def api_doctor_profile(doctor_id):
    return json_ok(BookingService(database()).doctor_profile(doctor_id))
