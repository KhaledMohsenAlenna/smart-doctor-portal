"""ScheduleController: doctor workspace screen and its JSON API (UC-19, UC-20, UC-21, UC-40).

Thin controller: reads the request, calls ScheduleService, renders or returns JSON.
The doctor is always taken from the session (current_actor), never from the request.
"""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..models.schedule import WEEKDAY_NAMES
from ..services.schedule_service import ScheduleService
from .responses import database, json_body, json_ok

doctor_bp = Blueprint("doctor", __name__, url_prefix="/doctor")
schedule_api_bp = Blueprint("schedule_api", __name__, url_prefix="/api/v1/schedule")

# Sunday first, as in the clinic week.
WEEKDAY_ORDER = (6, 0, 1, 2, 3, 4, 5)


def _service():
    return ScheduleService(database(), current_app.config)


def _hours_json(rows):
    return [{"id": row.id, "weekday": row.weekday, "weekday_name": WEEKDAY_NAMES[row.weekday],
             "start": row.start_time.strftime("%H:%M"), "end": row.end_time.strftime("%H:%M")} for row in rows]


# ---------- pages (View: doctor_workspace.html) ----------
@doctor_bp.get("/workspace")
@role_required(Role.DOCTOR)
def workspace():
    service = _service()
    actor = require_actor()
    schedule = service.day_schedule(actor, request.args.get("date"))
    hours = sorted(service.get_working_hours(actor), key=lambda row: (WEEKDAY_ORDER.index(row.weekday), row.start_time))
    from ..services.schedule_conflict_service import ScheduleConflictService

    time_off = ScheduleConflictService(database(), current_app.config).upcoming_time_off(actor)
    return render_template("doctor_workspace.html", schedule=schedule, hours=hours, time_off=time_off,
                           weekday_names=WEEKDAY_NAMES, weekday_order=WEEKDAY_ORDER, empty_rows=2)


@doctor_bp.post("/working-hours")
@role_required(Role.DOCTOR)
def save_working_hours():
    form = request.form
    rows = [{"weekday": weekday, "start": start, "end": end}
            for weekday, start, end in zip(form.getlist("weekday"), form.getlist("start"), form.getlist("end"))
            if start or end]  # a row with both times empty is removed
    _service().set_working_hours(require_actor(), rows)
    flash("Working hours saved. Generate slots again to open the new times for booking.", "success")
    return redirect(url_for("doctor.workspace"))


@doctor_bp.post("/slots/generate")
@role_required(Role.DOCTOR)
def generate_slots():
    result = _service().generate_slots(require_actor(), request.form.get("days"))
    upcoming = result["upcoming_by_status"]
    flash(f"{result['created']} new slots created ({result['already_existed']} already existed) "
          f"from {result['from']} to {result['to']}. Upcoming: {upcoming.get('OPEN', 0)} open, "
          f"{upcoming.get('BOOKED', 0)} booked.", "success")
    return redirect(url_for("doctor.workspace"))


@doctor_bp.post("/appointments/<int:appointment_id>/status")
@role_required(Role.DOCTOR)
def update_status(appointment_id):
    status = request.form.get("status", "")
    _service().update_status(require_actor(), appointment_id, status)
    flash(f"Appointment marked as {status.replace('_', '-').title()}.", "success")
    return redirect(url_for("doctor.workspace", date=request.form.get("date") or None))


# ---------- JSON API ----------
@schedule_api_bp.get("/working-hours")
@role_required(Role.DOCTOR)
def api_get_working_hours():
    return json_ok(_hours_json(_service().get_working_hours(require_actor())))


@schedule_api_bp.put("/working-hours")
@role_required(Role.DOCTOR)
def api_set_working_hours():
    return json_ok(_hours_json(_service().set_working_hours(require_actor(), json_body().get("hours"))))


@schedule_api_bp.post("/slots/generate")
@role_required(Role.DOCTOR)
def api_generate_slots():
    body = request.get_json(silent=True) or {}
    return json_ok(_service().generate_slots(require_actor(), body.get("days")), 201)


@schedule_api_bp.get("/appointments")
@role_required(Role.DOCTOR)
def api_day_schedule():
    schedule = _service().day_schedule(require_actor(), request.args.get("date"))
    schedule.pop("doctor")
    return json_ok(schedule)


@schedule_api_bp.patch("/appointments/<int:appointment_id>/status")
@role_required(Role.DOCTOR)
def api_update_status(appointment_id):
    return json_ok(_service().update_status(require_actor(), appointment_id, json_body().get("status")))
