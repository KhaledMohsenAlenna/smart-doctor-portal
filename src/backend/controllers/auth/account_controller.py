"""AccountController: self-service account pages and /api/v1/account (Phase 5).

GET       /verify-email/<token>             UC-02 confirm the e-mail address
POST      /verify-email/resend              UC-02 send a new link (signed-in user)
GET,POST  /forgot-password                  UC-06 request a reset link (same answer for every e-mail)
GET,POST  /reset-password/<token>           UC-07 choose a new password
GET,POST  /profile                          UC-17 / UC-24 view and edit the profile (patient, doctor)
POST      /profile/password                 change password (every role)
GET       /my/notifications                 UC-16 the user's notification inbox
GET       /records                          UC-17 / UC-23 record references (patient: own, doctor: own patients)
JSON: /api/v1/account/profile (GET, PUT), /api/v1/account/password (POST), /api/v1/account/notifications (GET),
      /api/v1/account/records (GET), /api/v1/auth/forgot-password, /api/v1/auth/reset-password,
      /api/v1/auth/verify-email (POST)
"""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ...middleware.auth import current_actor, require_actor, role_required
from ...models import Role
from ...models.exceptions import DomainException, ValidationException
from ...services.account_service import AccountService
from ...services.record_service import RecordService
from ..common.responses import database, json_body, json_ok

account_bp = Blueprint("account", __name__)
account_api_bp = Blueprint("account_api", __name__, url_prefix="/api/v1/account")
auth_extra_api_bp = Blueprint("auth_extra_api", __name__, url_prefix="/api/v1/auth")

ALL_ROLES = (Role.PATIENT, Role.DOCTOR, Role.CLINIC_ADMIN)


def _service():
    return AccountService(database(), current_app.config)


def show_dev_links():
    """Development / demo only: there is no mail server, so the link is also shown on the page."""
    return bool(current_app.config.get("SHOW_DEMO_CREDENTIALS")) or current_app.config.get("TESTING")


def _verify_link(token):
    return url_for("account.verify_email", token=token, _external=True)


def _reset_link(token):
    return url_for("account.reset_password", token=token, _external=True)


def send_verification_for(user_id):
    """Called after registration. Returns the link when it may be shown on the page."""
    link = _service().send_verification(user_id, _verify_link)
    return link if show_dev_links() else None


# ---------- UC-02 ----------
@account_bp.get("/verify-email/<token>")
def verify_email(token):
    try:
        result = _service().verify_email(token)
    except ValidationException as error:
        flash(error.message, "error")
    else:
        flash(f"Thank you. {result['email']} is confirmed.", "success")
    return redirect(url_for("account.profile") if current_actor() else url_for("auth.login"))


@account_bp.post("/verify-email/resend")
@role_required(*ALL_ROLES)
def resend_verification():
    link = send_verification_for(require_actor().user_id)
    if link is None and not show_dev_links():
        flash("A new confirmation link was sent to your e-mail.", "success")
    elif link is None:
        flash("Your e-mail is already confirmed.", "success")
    else:
        flash(f"A new confirmation link was sent. Development link: {link}", "info")
    return redirect(url_for("account.profile"))


# ---------- UC-06 / UC-07 ----------
@account_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    message, dev_link, error, status = None, None, None, 200
    email = ""
    if request.method == "POST":
        email = request.form.get("email", "")
        try:
            message, link = _service().request_password_reset(email, _reset_link)
        except ValidationException as failure:
            error, status = failure.message, 422
        else:
            dev_link = link if show_dev_links() else None
    return render_template("forgot_password.html", email=email, message=message, dev_link=dev_link,
                           error=error), status


@account_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    service = _service()
    if request.method == "GET":
        try:
            service.check_reset_token(token)
        except ValidationException as failure:
            flash(failure.message, "error")
            return redirect(url_for("account.forgot_password"))
        return render_template("reset_password.html", token=token, error=None)
    try:
        service.reset_password(token, request.form.get("password"), request.form.get("confirm_password"))
    except ValidationException as failure:
        return render_template("reset_password.html", token=token, error=failure.message), 422
    flash("Your password was changed. You can log in now.", "success")
    return redirect(url_for("auth.login"))


# ---------- UC-17 / UC-24 ----------
@account_bp.route("/profile", methods=["GET", "POST"])
@role_required(*ALL_ROLES)
def profile():
    actor = require_actor()
    service = _service()
    error, status = None, 200
    if request.method == "POST":
        try:
            service.update_profile(actor, request.form)
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            flash("Your profile was saved.", "success")
            return redirect(url_for("account.profile"))
    return render_template("profile.html", profile=service.profile(actor), error=error), status


@account_bp.post("/profile/password")
@role_required(*ALL_ROLES)
def change_password():
    try:
        _service().change_password(require_actor(), request.form.get("current_password"),
                                   request.form.get("new_password"), request.form.get("confirm_password"))
    except ValidationException as failure:
        flash(failure.message, "error")
    else:
        flash("Your password was changed.", "success")
    return redirect(url_for("account.profile"))


# ---------- UC-16 ----------
@account_bp.get("/my/notifications")
@role_required(*ALL_ROLES)
def my_notifications():
    return render_template("my_notifications.html", notifications=_service().notifications(require_actor()))


# ---------- UC-17 / UC-23 ----------
@account_bp.get("/records")
@role_required(Role.PATIENT, Role.DOCTOR)
def records():
    return render_template("records.html", records=RecordService(database()).records_for(require_actor()))


# ---------- JSON API ----------
@account_api_bp.get("/profile")
@role_required(*ALL_ROLES)
def api_profile():
    return json_ok(_service().profile(require_actor()))


@account_api_bp.put("/profile")
@role_required(*ALL_ROLES)
def api_update_profile():
    return json_ok(_service().update_profile(require_actor(), json_body()))


@account_api_bp.post("/password")
@role_required(*ALL_ROLES)
def api_change_password():
    body = json_body()
    _service().change_password(require_actor(), body.get("current_password"), body.get("new_password"),
                               body.get("confirm_password"))
    return json_ok({"changed": True})


@account_api_bp.get("/notifications")
@role_required(*ALL_ROLES)
def api_notifications():
    return json_ok(_service().notifications(require_actor()))


@account_api_bp.get("/records")
@role_required(Role.PATIENT, Role.DOCTOR)
def api_records():
    return json_ok(RecordService(database()).records_for(require_actor()))


@auth_extra_api_bp.post("/forgot-password")
def api_forgot_password():
    message, link = _service().request_password_reset(json_body().get("email"), _reset_link)
    body = {"message": message}
    if link and show_dev_links():
        body["dev_link"] = link
    return json_ok(body, 202)


@auth_extra_api_bp.post("/reset-password")
def api_reset_password():
    body = json_body()
    return json_ok(_service().reset_password(body.get("token"), body.get("password"), body.get("confirm_password")))


@auth_extra_api_bp.post("/verify-email")
def api_verify_email():
    return json_ok(_service().verify_email(json_body().get("token")))
