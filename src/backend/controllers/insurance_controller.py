"""InsuranceController: the insurer catalog and contracts (clinic admin, own clinic).

GET  /admin/insurance                                catalog, contracts, each doctor's accepted insurers
POST /admin/insurance/insurers                       add an insurer to the catalog
POST /admin/insurance/insurers/<id>/contract         contract on / off for the admin's clinic
POST /admin/insurance/doctors/<id>                   the doctor's own list (none ticked = all clinic contracts)
GET  /api/v1/doctors/<id>/insurers                   public: insurers a doctor accepts
"""
from flask import Blueprint, flash, redirect, render_template, request, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.insurance_service import InsuranceService
from .responses import database, json_ok

insurance_bp = Blueprint("insurance", __name__, url_prefix="/admin/insurance")
insurance_api_bp = Blueprint("insurance_api", __name__, url_prefix="/api/v1")


def _service():
    return InsuranceService(database())


@insurance_bp.get("")
@role_required(Role.CLINIC_ADMIN)
def admin_page():
    return render_template("insurance_admin.html", data=_service().admin_view(require_actor()))


@insurance_bp.post("/insurers")
@role_required(Role.CLINIC_ADMIN)
def add_insurer():
    insurer = _service().add_insurer(require_actor(), request.form)
    flash(f"{insurer.name} added to the catalog. Tick it to record your clinic's contract.", "success")
    return redirect(url_for("insurance.admin_page"))


@insurance_bp.post("/insurers/<int:insurer_id>/contract")
@role_required(Role.CLINIC_ADMIN)
def set_contract(insurer_id):
    contracted = request.form.get("contracted") == "true"
    _service().set_contract(require_actor(), insurer_id, contracted)
    flash("Contract saved." if contracted else "Contract removed.", "success")
    return redirect(url_for("insurance.admin_page"))


@insurance_bp.post("/doctors/<int:doctor_id>")
@role_required(Role.CLINIC_ADMIN)
def set_doctor(doctor_id):
    _service().set_doctor_insurers(require_actor(), doctor_id, request.form.getlist("insurer_id"))
    flash("The doctor's insurers were saved.", "success")
    return redirect(url_for("insurance.admin_page", _anchor=f"doctor-{doctor_id}"))


@insurance_api_bp.get("/doctors/<int:doctor_id>/insurers")
def api_doctor_insurers(doctor_id):
    return json_ok([{"insurer_id": item.insurer_id, "name": item.name, "name_ar": item.name_ar}
                    for item in _service().accepted_by_doctor_id(doctor_id)])
