"""PrivacyController: PDPL 151/2020 notice, consent gate and data-subject rights.

GET  /privacy                          public privacy notice (English or Arabic, ?lang=ar|en)
GET/POST /privacy/consent              a signed-in patient accepts the current notice (the consent gate sends them here)
GET  /account/privacy                  my consents, the external-AI choice, export and deletion
POST /account/privacy/ai               opt in / out of third-party AI processing
POST /account/privacy/export           download my data (JSON); password re-check, rate-limited, audited
POST /account/privacy/delete           two-step: review page with password, then de-identify the account
GET  /admin/privacy                    clinic admin: external-AI switch for the clinic, patient privacy requests
POST /admin/privacy/external-ai        two-step: turn third-party AI on/off for the clinic
POST /admin/privacy/patients/<id>/export, /erase   requests made at the desk (the admin's password re-checked)
GET  /api/v1/privacy/consents, POST /api/v1/privacy/consent, POST /api/v1/privacy/export   JSON equivalents

Consent gate: every request of a signed-in patient who has not accepted the current notice version is sent to
/privacy/consent (pages) or answered 403 CONSENT_REQUIRED (API). Auth, privacy, static, language and health routes
stay open, so a patient can always read the notice, export, delete or sign out.
"""
import json
from datetime import datetime

from flask import (Blueprint, Response, current_app, flash, g, redirect, render_template, request, session,
                   url_for)

from ..i18n import current_language
from ..middleware import rate_limit
from ..middleware.auth import clear_actor_from_session, current_actor, require_actor, role_required
from ..models import Role
from ..models.exceptions import ConsentRequiredException, ValidationException
from ..services.privacy_service import PrivacyService, notice_version, truthy
from .phase5_support import confirm_then_apply
from .responses import database, json_body, json_ok

privacy_bp = Blueprint("privacy", __name__)
privacy_api_bp = Blueprint("privacy_api", __name__, url_prefix="/api/v1/privacy")

EXPORT_USER = rate_limit.Rule("privacy_export", 5, 3600, by="user")
ERASE_USER = rate_limit.Rule("privacy_erase", 5, 3600, by="user")
SESSION_CONSENT = "consent_ok"
GATE_OPEN_BLUEPRINTS = {"auth", "auth_api", "privacy", "privacy_api", "voice_assets", "webhooks", "otp"}
GATE_OPEN_ENDPOINTS = {"static", "set_language", "health", "health_worker"}


def _service():
    return PrivacyService(database(), current_app.config)


def _consent_marker(user_id):
    return f"{user_id}:{notice_version(current_app.config)}"


def _safe_next(value):
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


@privacy_bp.before_app_request
def _consent_gate():
    endpoint = request.endpoint or ""
    if endpoint in GATE_OPEN_ENDPOINTS or endpoint.split(".")[0] in GATE_OPEN_BLUEPRINTS:
        return None
    actor = current_actor()
    if actor is None or actor.role != Role.PATIENT:
        return None
    marker = _consent_marker(actor.user_id)
    if session.get(SESSION_CONSENT) == marker:
        return None
    if _service().has_required(actor.user_id):
        session[SESSION_CONSENT] = marker
        return None
    if request.path.startswith("/api/"):
        raise ConsentRequiredException(details={"consent_url": url_for("privacy.consent")})
    return redirect(url_for("privacy.consent", next=request.full_path.rstrip("?") if request.method == "GET" else "/"))


# ---------- public notice ----------
@privacy_bp.get("/privacy")
def notice():
    language = request.args.get("lang") if request.args.get("lang") in ("ar", "en") else current_language()
    return render_template("privacy_notice.html", notice_lang=language,
                           version=notice_version(current_app.config),
                           controller=current_app.config.get("PRIVACY_CONTROLLER_NAME") or "ClinicCare",
                           contact=current_app.config.get("PRIVACY_CONTACT_EMAIL") or "",
                           retention_days=max(1, int(current_app.config.get("CHAT_RETENTION_HOURS", 720)) // 24))


# ---------- consent gate page ----------
@privacy_bp.route("/privacy/consent", methods=["GET", "POST"])
@role_required(Role.PATIENT)
def consent():
    actor = require_actor()
    service = _service()
    next_url = _safe_next(request.values.get("next"))
    error = None
    if request.method == "POST":
        if truthy(request.form.get("accept_privacy")) and truthy(request.form.get("accept_health_data")):
            service.accept_notice(actor, truthy(request.form.get("accept_external_ai")))
            session[SESSION_CONSENT] = _consent_marker(actor.user_id)
            flash("Thank you. Your choices are saved; you can change the AI choice any time in Privacy & data.",
                  "success")
            return redirect(next_url)
        error = "Both boxes are needed to use the portal. You can still export or delete your data below."
    return render_template("privacy_consent.html", next_url=next_url, error=error,
                           version=notice_version(current_app.config),
                           ai_opt_in=service.ai_opt_in(actor.user_id)), 400 if error else 200


# ---------- my privacy ----------
@privacy_bp.get("/account/privacy")
@role_required(Role.PATIENT)
def account():
    actor = require_actor()
    service = _service()
    clinic_id = actor.clinic_id or current_app.config.get("DEFAULT_CLINIC_ID", 1)
    return render_template("account_privacy.html", history=service.consent_history(actor.user_id),
                           uses_code=service.uses_code(actor.user_id),
                           ai_opt_in=service.ai_opt_in(actor.user_id),
                           ai_available=service.deployment_allows_external_ai() and
                           service.clinic_allows_external_ai(clinic_id),
                           has_required=service.has_required(actor.user_id),
                           version=notice_version(current_app.config))


@privacy_bp.post("/account/privacy/code")
@role_required(Role.PATIENT)
def send_code():
    """Accounts without a password confirm export / deletion with a code sent to their mobile."""
    from ..adapters.notify import senders_for
    from ..daos.user_dao import UserDAO
    from ..models import OtpPurpose
    from ..services.otp_service import OtpDeliveryException, OtpService, check_send_limits

    user = UserDAO(database()).find_by_id(require_actor().user_id)
    if user is None or not user.phone_e164:
        return redirect(url_for("privacy.account"))
    check_send_limits(user.phone_e164)
    try:
        OtpService(database(), current_app.config, senders_for(current_app)).issue(
            user.phone_e164, OtpPurpose.REAUTH, user=user, ip_address=rate_limit.client_ip())
        flash("A code is on its way to your mobile. Enter it below.", "success")
    except OtpDeliveryException as failure:
        flash(failure.message, "error")
    return redirect(url_for("privacy.account"))


@privacy_bp.post("/account/privacy/ai")
@role_required(Role.PATIENT)
def set_ai():
    granted = truthy(request.form.get("external_ai"))
    _service().set_ai_opt_in(require_actor(), granted)
    flash("AI providers may now help answer your questions." if granted else
          "Done: your questions and voice will no longer be sent to outside AI providers.", "success")
    return redirect(url_for("privacy.account"))


def _download(data, name):
    body = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    response = Response(body, mimetype="application/json")
    response.headers["Content-Disposition"] = f'attachment; filename="{name}-{datetime.utcnow():%Y%m%d}.json"'
    response.headers["Cache-Control"] = "no-store"
    return response


@privacy_bp.post("/account/privacy/export")
@role_required(Role.PATIENT)
def export():
    actor = require_actor()
    rate_limit.check(EXPORT_USER)
    service = _service()
    service.check_password(actor.user_id, request.form.get("password", ""))
    return _download(service.export(actor), "cliniccare-my-data")


@privacy_bp.post("/account/privacy/delete")
@role_required(Role.PATIENT)
def delete():
    actor = require_actor()
    service = _service()
    code = service.uses_code(actor.user_id)
    preview = {**service.erasure_preview(actor),
               "password_label": "Code sent to your mobile" if code else "Your password",
               "password_autocomplete": "one-time-code" if code else "current-password",
               "password_hint": ("Use 'Send me a code' on the Privacy & data page first. The code works once."
                                 if code else "We ask for it again because this cannot be undone.")}

    def apply(_payload):
        rate_limit.check(ERASE_USER)
        service.check_password(actor.user_id, request.form.get("password", ""))
        service.erase(actor)
        g.privacy_erased = True

    try:
        response = confirm_then_apply("privacy.erase", "me", lambda: preview, apply,
                                      submit_url=url_for("privacy.delete"), back_url=url_for("privacy.account"),
                                      success="Your account was deleted.", password_field="password")
    except ValidationException as failure:  # wrong password: nothing was written, start again from the page
        flash(failure.message, "error")
        return redirect(url_for("privacy.account"))
    if getattr(g, "privacy_erased", False):
        clear_actor_from_session()
        flash("Your account and personal data were deleted. Thank you for using ClinicCare.", "success")
        return redirect(url_for("auth.login") if "auth.login" in current_app.view_functions else "/")
    return response


# ---------- clinic admin ----------
@privacy_bp.get("/admin/privacy")
@role_required(Role.CLINIC_ADMIN)
def admin_page():
    actor = require_actor()
    service = _service()
    query = request.args.get("q", "")
    return render_template("privacy_admin.html", query=query, results=service.search_patients(actor, query),
                           clinic_enabled=service.clinic_allows_external_ai(actor.clinic_id),
                           deployment_enabled=service.deployment_allows_external_ai())


@privacy_bp.post("/admin/privacy/external-ai")
@role_required(Role.CLINIC_ADMIN)
def admin_external_ai():
    actor = require_actor()
    service = _service()
    enable = not service.clinic_allows_external_ai(actor.clinic_id)
    target = f"{actor.clinic_id}:{'on' if enable else 'off'}"
    preview = {"title": "Turn third-party AI on" if enable else "Turn third-party AI off",
               "summary": ["Questions to the assistant may be sent to the configured AI providers (possibly outside "
                           "Egypt) to write the answer; voice may use server speech providers."] if enable else
               ["The assistant answers only from your approved documents (extractive answers).",
                "Server speech-to-text and text-to-speech are switched off; browser speech recognition is too.",
                "Nothing of this clinic's patients is sent to an outside AI provider."],
               "warnings": [] if enable else ["Answers become shorter quotes from your documents."]}
    return confirm_then_apply("privacy.external_ai", target, lambda: preview,
                              lambda _payload: service.set_clinic_external_ai(actor, actor.clinic_id, enable),
                              submit_url=url_for("privacy.admin_external_ai"), back_url=url_for("privacy.admin_page"),
                              success="Third-party AI is now " + ("on." if enable else "off for this clinic."))


@privacy_bp.post("/admin/privacy/patients/<int:patient_id>/export")
@role_required(Role.CLINIC_ADMIN)
def admin_export(patient_id):
    actor = require_actor()
    rate_limit.check(EXPORT_USER)
    service = _service()
    service.check_password(actor.user_id, request.form.get("password", ""))
    return _download(service.export_for_staff(actor, patient_id), f"cliniccare-patient-{patient_id}")


@privacy_bp.post("/admin/privacy/patients/<int:patient_id>/erase")
@role_required(Role.CLINIC_ADMIN)
def admin_erase(patient_id):
    actor = require_actor()
    service = _service()
    patient = service.staff_patient(actor, patient_id)
    preview = {"title": f"Delete the personal data of {patient.full_name}",
               "summary": ["Use this only for a verified request from the patient (or their legal guardian).",
                           "Name, phone, e-mail and family members are wiped; chats deleted; future appointments "
                           "cancelled and released; the patient's login stops working.",
                           "De-identified visit records stay for the clinic's medical and financial records."],
               "warnings": ["This cannot be undone. It is recorded in the audit log under your name."],
               "password_label": "Your password", "password_autocomplete": "current-password",
               "password_hint": "Your own administrator password, to confirm it is you."}

    def apply(_payload):
        rate_limit.check(ERASE_USER)
        service.check_password(actor.user_id, request.form.get("password", ""))
        service.erase_for_staff(actor, patient_id)

    try:
        return confirm_then_apply("privacy.erase_patient", str(patient_id), lambda: preview, apply,
                                  submit_url=url_for("privacy.admin_erase", patient_id=patient_id),
                                  back_url=url_for("privacy.admin_page"), success="The patient's personal data was "
                                  "deleted.", password_field="password")
    except ValidationException as failure:
        flash(failure.message, "error")
        return redirect(url_for("privacy.admin_page"))


# ---------- JSON API ----------
@privacy_api_bp.get("/consents")
@role_required(Role.PATIENT)
def api_consents():
    actor = require_actor()
    service = _service()
    return json_ok({"version": notice_version(current_app.config), "accepted": service.has_required(actor.user_id),
                    "external_ai": service.ai_opt_in(actor.user_id), "history": service.consent_history(actor.user_id)})


@privacy_api_bp.post("/consent")
@role_required(Role.PATIENT)
def api_consent():
    actor = require_actor()
    body = json_body()
    service = _service()
    service.check_registration(body)
    service.accept_notice(actor, truthy(body.get("accept_external_ai")))
    session[SESSION_CONSENT] = _consent_marker(actor.user_id)
    return json_ok({"accepted": True, "version": notice_version(current_app.config)})


@privacy_api_bp.post("/export")
@role_required(Role.PATIENT)
def api_export():
    actor = require_actor()
    rate_limit.check(EXPORT_USER)
    service = _service()
    service.check_password(actor.user_id, str(json_body().get("password") or ""))
    response = json_ok(service.export(actor))
    response.headers["Cache-Control"] = "no-store"
    return response
