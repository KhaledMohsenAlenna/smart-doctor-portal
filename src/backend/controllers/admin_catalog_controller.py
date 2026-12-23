"""AdminCatalogController: clinics, specialties and doctors for clinic admins (UC-25, UC-26, UC-27).

Page: /admin/clinics (endpoint clinic_admin.setup). JSON API: /api/v1/admin/...
"""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..adapters.notify import senders_for
from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..services.account_service import AccountService
from ..services.doctor_directory_service import DoctorDirectoryService
from .responses import database, json_body, json_ok

clinic_admin_bp = Blueprint("clinic_admin", __name__, url_prefix="/admin")
admin_api_bp = Blueprint("admin_api", __name__, url_prefix="/api/v1/admin")


def _service():
    return DoctorDirectoryService(database())


def clinic_json(clinic):
    return {"clinic_id": clinic.clinic_id, "name": clinic.name, "timezone": clinic.timezone,
            "is_active": clinic.is_active}


def specialty_json(specialty):
    return {"specialty_id": specialty.specialty_id, "name": specialty.name}


def doctor_json(doctor):
    return {"doctor_id": doctor.doctor_id, "user_id": doctor.user_id, "full_name": doctor.full_name,
            "bio": doctor.bio, "is_active": doctor.is_active, "clinic_id": doctor.clinic_id,
            "specialty_id": doctor.specialty_id,
            "specialty_name": doctor.specialty.name if doctor.specialty else None}


# ---------- page (View: clinic_setup.html) ----------
@clinic_admin_bp.get("/clinics")
@role_required(Role.CLINIC_ADMIN)
def setup():
    service = _service()
    actor = require_actor()
    profile = service.admin_profile(actor)
    return render_template("clinic_setup.html", clinics=service.list_clinics(),
                           own_clinic_id=profile.clinic_id, specialties=service.list_specialties(),
                           doctors=service.list_doctors(actor), reception=service.list_reception(actor))


@clinic_admin_bp.post("/clinics")
@role_required(Role.CLINIC_ADMIN)
def create_clinic():
    clinic = _service().save_clinic(require_actor(), request.form.to_dict())
    flash(f"Clinic '{clinic.name}' created.", "success")
    return redirect(url_for("clinic_admin.setup"))


@clinic_admin_bp.post("/clinics/<int:clinic_id>")
@role_required(Role.CLINIC_ADMIN)
def update_clinic(clinic_id):
    data = request.form.to_dict()
    data["is_active"] = "is_active" in request.form
    clinic = _service().save_clinic(require_actor(), data, clinic_id)
    flash(f"Clinic '{clinic.name}' saved.", "success")
    return redirect(url_for("clinic_admin.setup"))


@clinic_admin_bp.post("/specialties")
@role_required(Role.CLINIC_ADMIN)
def create_specialty():
    specialty = _service().save_specialty(require_actor(), request.form.to_dict())
    flash(f"Specialty '{specialty.name}' added.", "success")
    return redirect(url_for("clinic_admin.setup"))


@clinic_admin_bp.post("/doctors")
@role_required(Role.CLINIC_ADMIN)
def create_doctor():
    doctor = _service().save_doctor(require_actor(), request.form.to_dict())
    flash(f"{doctor.full_name} added to your clinic.", "success")
    return redirect(url_for("clinic_admin.setup"))


@clinic_admin_bp.post("/reception-staff")
@role_required(Role.CLINIC_ADMIN)
def create_reception():
    email = _service().add_reception(require_actor(), request.form.to_dict())
    AccountService(database(), current_app.config, senders_for(current_app)).request_password_reset(email)
    flash("Reception account created. We e-mailed a link to set the password.", "success")
    return redirect(url_for("clinic_admin.setup", _anchor="reception"))


@clinic_admin_bp.post("/doctors/<int:doctor_id>/active")
@role_required(Role.CLINIC_ADMIN)
def set_doctor_active(doctor_id):
    doctor = _service().set_doctor_active(require_actor(), doctor_id, request.form.get("is_active"))
    flash(f"{doctor.full_name} is now {'active' if doctor.is_active else 'inactive'}.", "success")
    return redirect(url_for("clinic_admin.setup"))


# ---------- JSON API ----------
@admin_api_bp.get("/clinics")
@role_required(Role.CLINIC_ADMIN)
def api_list_clinics():
    return json_ok([clinic_json(c) for c in _service().list_clinics()])


@admin_api_bp.post("/clinics")
@role_required(Role.CLINIC_ADMIN)
def api_create_clinic():
    return json_ok(clinic_json(_service().save_clinic(require_actor(), json_body())), 201)


@admin_api_bp.put("/clinics/<int:clinic_id>")
@role_required(Role.CLINIC_ADMIN)
def api_update_clinic(clinic_id):
    return json_ok(clinic_json(_service().save_clinic(require_actor(), json_body(), clinic_id)))


@admin_api_bp.get("/specialties")
@role_required(Role.CLINIC_ADMIN)
def api_list_specialties():
    return json_ok([specialty_json(s) for s in _service().list_specialties()])


@admin_api_bp.post("/specialties")
@role_required(Role.CLINIC_ADMIN)
def api_create_specialty():
    return json_ok(specialty_json(_service().save_specialty(require_actor(), json_body())), 201)


@admin_api_bp.put("/specialties/<int:specialty_id>")
@role_required(Role.CLINIC_ADMIN)
def api_update_specialty(specialty_id):
    return json_ok(specialty_json(_service().save_specialty(require_actor(), json_body(), specialty_id)))


@admin_api_bp.get("/doctors")
@role_required(Role.CLINIC_ADMIN)
def api_list_doctors():
    return json_ok([doctor_json(d) for d in _service().list_doctors(require_actor())])


@admin_api_bp.post("/doctors")
@role_required(Role.CLINIC_ADMIN)
def api_create_doctor():
    return json_ok(doctor_json(_service().save_doctor(require_actor(), json_body())), 201)


@admin_api_bp.put("/doctors/<int:doctor_id>")
@role_required(Role.CLINIC_ADMIN)
def api_update_doctor(doctor_id):
    return json_ok(doctor_json(_service().save_doctor(require_actor(), json_body(), doctor_id)))


@admin_api_bp.patch("/doctors/<int:doctor_id>/active")
@role_required(Role.CLINIC_ADMIN)
def api_set_doctor_active(doctor_id):
    body = json_body()
    return json_ok(doctor_json(_service().set_doctor_active(require_actor(), doctor_id, body.get("is_active", True))))
