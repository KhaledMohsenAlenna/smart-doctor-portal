"""FamilyController: a patient's family members (dependents) and waitlist entries.

GET  /family                               family members, waitlist entries and live offers
POST /family/dependents                    add a family member
POST /family/dependents/<id>/remove        remove one (only without upcoming appointments)
POST /waitlist                             join a doctor's waitlist (for me or a family member)
POST /waitlist/<id>/leave                  leave it (declining a live offer passes the slot on)
GET/POST /api/v1/family/dependents, GET/POST /api/v1/waitlist  JSON equivalents
The patient always comes from the session.
"""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role, utcnow
from ..services.booking_service import BookingService
from ..services.family_service import RELATIONSHIP_LABELS, FamilyService
from ..services.waitlist_service import WaitlistService
from .responses import database, json_body, json_ok

family_bp = Blueprint("family", __name__)
family_api_bp = Blueprint("family_api", __name__, url_prefix="/api/v1")


def _patient():
    return BookingService(database(), current_app.config).patient_for(require_actor())


def _waitlist():
    return WaitlistService(database(), current_app.config)


@family_bp.get("/family")
@role_required(Role.PATIENT)
def page():
    patient = _patient()
    return render_template("family.html", dependents=FamilyService(database()).dependents(patient),
                           entries=_waitlist().entries_for(patient), relationships=RELATIONSHIP_LABELS)


@family_bp.post("/family/dependents")
@role_required(Role.PATIENT)
def add_dependent():
    view = FamilyService(database()).add(require_actor(), _patient(), request.form)
    flash(f"{view['full_name']} was added. You can now book appointments for them.", "success")
    return redirect(url_for("family.page"))


@family_bp.post("/family/dependents/<int:dependent_id>/remove")
@role_required(Role.PATIENT)
def remove_dependent(dependent_id):
    dependent = FamilyService(database()).remove(require_actor(), _patient(), dependent_id)
    flash(f"{dependent.full_name} was removed from your family list.", "success")
    return redirect(url_for("family.page"))


@family_bp.post("/waitlist")
@role_required(Role.PATIENT)
def join_waitlist():
    entry = _waitlist().join(require_actor(), _patient(), request.form.get("doctor_id"),
                             request.form.get("dependent_id"))
    flash(f"You are on {entry.doctor.full_name}'s waitlist. We will message you when a time frees up.", "success")
    return redirect(url_for("family.page", _anchor="waitlist"))


@family_bp.post("/waitlist/<int:entry_id>/leave")
@role_required(Role.PATIENT)
def leave_waitlist(entry_id):
    _waitlist().leave(require_actor(), _patient(), entry_id)
    flash("You left the waitlist.", "success")
    return redirect(url_for("family.page", _anchor="waitlist"))


# ---------- JSON API ----------
@family_api_bp.get("/family/dependents")
@role_required(Role.PATIENT)
def api_dependents():
    return json_ok(FamilyService(database()).dependents(_patient()))


@family_api_bp.post("/family/dependents")
@role_required(Role.PATIENT)
def api_add_dependent():
    return json_ok(FamilyService(database()).add(require_actor(), _patient(), json_body()), 201)


@family_api_bp.get("/waitlist")
@role_required(Role.PATIENT)
def api_waitlist():
    return json_ok(_waitlist().entries_for(_patient()))


@family_api_bp.post("/waitlist")
@role_required(Role.PATIENT)
def api_join_waitlist():
    body = json_body()
    patient = _patient()
    service = _waitlist()
    entry = service.join(require_actor(), patient, body.get("doctor_id"), body.get("dependent_id"))
    return json_ok(service.view(entry, utcnow()), 201)
