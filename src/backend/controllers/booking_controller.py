"""BookingController: S2 find a doctor, S3 book, S4 my appointments (UC-07, 09, 10, 11, 12, 13).

Searching doctors and viewing free slots is public; booking and managing appointments needs a
patient login. The patient is always taken from the session, never from the request.
"""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..middleware import rate_limit
from ..middleware.auth import current_actor, require_actor, role_required
from ..middleware.rate_limit import rate_limited
from ..models import Role
from ..services.booking_service import BookingService
from ..services.family_service import FamilyService
from ..services.insurance_service import InsuranceService
from .responses import database, json_body, json_ok

booking_bp = Blueprint("booking", __name__)
booking_api_bp = Blueprint("booking_api", __name__, url_prefix="/api/v1")


def _service():
    return BookingService(database(), current_app.config)


def _search_args():
    return (request.args.get("clinic_id", type=int), request.args.get("specialty_id", type=int),
            request.args.get("q", "").strip(), request.args.get("insurer_id", type=int))


def _family_choices():
    """(patient, [dependent views]) of the signed-in patient, or (None, []) for anyone else."""
    actor = current_actor()
    if actor is None or actor.role != Role.PATIENT:
        return None, []
    patient = _service().patient_for(actor)
    return patient, FamilyService(database()).dependents(patient)


# ---------- pages ----------
@booking_bp.get("/doctors")
def doctor_search():
    service = _service()
    clinic_id, specialty_id, query, insurer_id = _search_args()
    return render_template("doctor_search.html",
                           doctors=service.search_doctors(clinic_id, specialty_id, query, insurer_id=insurer_id),
                           filters=service.search_filters(), clinic_id=clinic_id, specialty_id=specialty_id,
                           query=query, insurer_id=insurer_id, insurers=InsuranceService(database()).active_insurers())


@booking_bp.get("/doctors/<int:doctor_id>")
def doctor_slots(doctor_id):
    _, dependents = _family_choices()
    return render_template("doctor_slots.html", data=_service().available_slots(doctor_id), dependents=dependents,
                           insurers=InsuranceService(database()).accepted_by_doctor_id(doctor_id))


@booking_bp.get("/book/<int:slot_id>")
@role_required(Role.PATIENT)
def confirm_page(slot_id):
    patient, dependents = _family_choices()
    return render_template("book_confirm.html", data=_service().slot_details(slot_id, patient_id=patient.patient_id),
                           dependents=dependents)


@booking_bp.post("/book/<int:slot_id>")
@rate_limited(rate_limit.BOOKING_USER)
@role_required(Role.PATIENT)
def book(slot_id):
    view = _service().book(require_actor(), slot_id, dependent_id=request.form.get("dependent_id"))
    who = f" for {view['for']}" if view.get("for") else ""
    flash(f"Appointment confirmed{who} with {view['doctor']} on {view['label']}.", "success")
    return redirect(url_for("booking.my_appointments"))


@booking_bp.get("/appointments")
@role_required(Role.PATIENT)
def my_appointments():
    return render_template("my_appointments.html", data=_service().my_appointments(require_actor()))


@booking_bp.post("/appointments/<int:appointment_id>/cancel")
@rate_limited(rate_limit.BOOKING_USER)
@role_required(Role.PATIENT)
def cancel(appointment_id):
    view = _service().cancel(require_actor(), appointment_id, request.form.get("reason"))
    flash(f"Your appointment on {view['label']} was cancelled.", "success")
    return redirect(url_for("booking.my_appointments"))


@booking_bp.get("/appointments/<int:appointment_id>/reschedule")
@role_required(Role.PATIENT)
def reschedule_page(appointment_id):
    service = _service()
    appointment = service.get_appointment(require_actor(), appointment_id)
    slots = service.available_slots(appointment["doctor_id"])
    return render_template("reschedule.html", appointment=appointment, data=slots)


@booking_bp.post("/appointments/<int:appointment_id>/reschedule")
@rate_limited(rate_limit.BOOKING_USER)
@role_required(Role.PATIENT)
def reschedule(appointment_id):
    view = _service().reschedule(require_actor(), appointment_id, request.form.get("slot_id"))
    flash(f"Appointment moved to {view['label']}.", "success")
    return redirect(url_for("booking.my_appointments"))


# ---------- JSON API ----------
@booking_api_bp.get("/doctors")
def api_search_doctors():
    clinic_id, specialty_id, query, insurer_id = _search_args()
    return json_ok(_service().search_doctors(clinic_id, specialty_id, query, insurer_id=insurer_id))


@booking_api_bp.get("/doctors/<int:doctor_id>/slots")
def api_doctor_slots(doctor_id):
    return json_ok(_service().available_slots(doctor_id))


@booking_api_bp.post("/appointments")
@rate_limited(rate_limit.BOOKING_USER)
@role_required(Role.PATIENT)
def api_book():
    body = json_body()
    return json_ok(_service().book(require_actor(), body.get("slot_id"), dependent_id=body.get("dependent_id")), 201)


@booking_api_bp.get("/appointments")
@role_required(Role.PATIENT)
def api_my_appointments():
    return json_ok(_service().my_appointments(require_actor()))


@booking_api_bp.get("/appointments/<int:appointment_id>")
@role_required(Role.PATIENT)
def api_get_appointment(appointment_id):
    return json_ok(_service().get_appointment(require_actor(), appointment_id))


@booking_api_bp.post("/appointments/<int:appointment_id>/cancel")
@rate_limited(rate_limit.BOOKING_USER)
@role_required(Role.PATIENT)
def api_cancel(appointment_id):
    body = request.get_json(silent=True) or {}
    return json_ok(_service().cancel(require_actor(), appointment_id, body.get("reason")))


@booking_api_bp.post("/appointments/<int:appointment_id>/reschedule")
@rate_limited(rate_limit.BOOKING_USER)
@role_required(Role.PATIENT)
def api_reschedule(appointment_id):
    return json_ok(_service().reschedule(require_actor(), appointment_id, json_body().get("slot_id")))
