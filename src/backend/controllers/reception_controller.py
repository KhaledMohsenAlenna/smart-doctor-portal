"""ReceptionController: the receptionist console (role SUPPORT, own clinic only).

GET  /reception                                today's queue (?date=), check-in, no-show risk, schedule conflicts
POST /reception/appointments/<id>/check-in     mark arrival
GET  /reception/book                           book for a patient: search (?q=), choose patient, doctor, day, time
POST /reception/patients                       register a phone / walk-in patient
POST /reception/book                           two-step (review, then confirm) booking on behalf of the patient
"""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..adapters.notify import senders_for
from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.account_service import AccountService
from ..services.reception_service import ReceptionService
from ..services.schedule_conflict_service import ScheduleConflictService
from .phase5_support import confirm_then_apply, register_status_pages
from .responses import database

reception_bp = Blueprint("reception", __name__, url_prefix="/reception")
register_status_pages(reception_bp)

BOOKING_FIELDS = ("patient_id", "slot_id", "channel", "dependent_id")


def _service():
    return ReceptionService(database(), current_app.config)


@reception_bp.get("")
@role_required(Role.SUPPORT)
def console():
    actor, service = require_actor(), _service()
    return render_template("reception_console.html", queue=service.day_queue(actor, request.args.get("date")),
                           conflicts=ScheduleConflictService(database(), current_app.config).queue(actor))


@reception_bp.post("/appointments/<int:appointment_id>/check-in")
@role_required(Role.SUPPORT)
def check_in(appointment_id):
    appointment = _service().check_in(require_actor(), appointment_id)
    flash(f"{appointment.visitor_name} is checked in.", "success")
    return redirect(url_for("reception.console", date=request.form.get("date") or None))


@reception_bp.get("/book")
@role_required(Role.SUPPORT)
def new_booking():
    actor, service = require_actor(), _service()
    args = request.args
    query = (args.get("q") or "").strip()
    card = service.patient_card(actor, args.get("patient_id")) if args.get("patient_id") else None
    doctor_id = args.get("doctor_id", type=int)
    slots = service.open_slots(actor, doctor_id, args.get("date")) if card and doctor_id else None
    return render_template("reception_book.html", query=query,
                           results=service.find_patients(actor, query) if query and not card else [],
                           card=card, doctors=service.doctors(actor), doctor_id=doctor_id, slots=slots,
                           channel=args.get("channel", "PHONE"), dependent_id=args.get("dependent_id", ""),
                           date=args.get("date", ""))


@reception_bp.post("/patients")
@role_required(Role.SUPPORT)
def register_patient():
    view, email = _service().register_patient(require_actor(), request.form)
    if email:  # the patient gets a link to set their own password, so the account becomes theirs
        AccountService(database(), current_app.config, senders_for(current_app)).request_password_reset(email)
        flash(f"{view['full_name']} was registered. We e-mailed them a link to set their password.", "success")
    else:
        flash(f"{view['full_name']} was registered. They can sign in later with a code sent to their mobile "
              "(Log in → Sign in with a code).", "success")
    return redirect(url_for("reception.new_booking", patient_id=view["patient_id"]))


@reception_bp.post("/book")
@role_required(Role.SUPPORT)
def book():
    actor, service = require_actor(), _service()
    # step 2 posts only the token: the booking details come back from the signed payload
    form = {name: (request.form.get(name) or "").strip()[:20] for name in BOOKING_FIELDS}
    reviewing = not request.form.get("confirm_token")
    return confirm_then_apply(
        "reception.book", "on_behalf",
        preview=lambda: service.preview_booking(actor, form),
        apply=lambda payload: service.book(actor, payload),
        submit_url=url_for("reception.book"),
        back_url=(url_for("reception.new_booking", patient_id=form["patient_id"]) if reviewing and form["patient_id"]
                  else url_for("reception.console")),
        success="Appointment booked. The patient gets the confirmation by e-mail / SMS when they have an address.",
        payload=form)
