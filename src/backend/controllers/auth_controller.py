"""AuthController: S1 login / register, e-mail verification, password reset and /api/v1/auth (UC-01, UC-03, UC-04).

Phone-first: sign in with e-mail or mobile + password, or with a one-time code sent to the mobile (/login/code; the
first code sign-in claims a record made at the reception desk). /verify-phone confirms the mobile after
registration; /account/password lets a code-only account choose a password.
Abuse protection: login is rate-limited per IP and per account (on top of the account lockout), registration and
password-reset requests per IP, verification re-sends per user, codes per IP and per number (services/otp_service).
"""
import hashlib

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for

from ..adapters.notify import senders_for
from ..i18n import current_language
from ..middleware import rate_limit
from ..middleware.auth import (SESSION_ID, clear_actor_from_session, current_actor, login_required, require_actor,
                               store_actor_in_session)
from ..models.exceptions import DomainException, ValidationException
from ..services.account_service import AccountService, SessionService
from ..services.auth_service import AuthService
from ..services.otp_service import (OtpDeliveryException, OtpService, check_send_limits, check_verify_limits,
                                    phone_key)
from ..services.phone import mask_phone, normalize_phone
from ..models import OtpPurpose
from .responses import database, json_body, json_ok

auth_bp = Blueprint("auth", __name__)
auth_api_bp = Blueprint("auth_api", __name__, url_prefix="/api/v1/auth")

LOGIN_ACCOUNT = rate_limit.Rule("login_account", 10, 900)
PASSWORD_RESET_ACCOUNT = rate_limit.Rule("password_reset_account", 3, 3600)
RESET_SENT = ("If an account uses this e-mail, a link to choose a new password is on its way. "
              "Check your inbox (and spam folder) within a few minutes.")


def _service():
    return AuthService(database(), current_app.config)


def _accounts():
    return AccountService(database(), current_app.config, senders_for(current_app))


def _sessions():
    return SessionService(database(), current_app.config)


def _otp():
    return OtpService(database(), current_app.config, senders_for(current_app))


SESSION_OTP_PHONE = "otp_phone"
CODE_SENT = "If this number has an account, a 6-digit code is on its way by SMS or WhatsApp. It works for 5 minutes."


def _send_login_code(phone):
    """Sends a LOGIN code only to a number that has an active account; the answer is the same either way."""
    user = _service().find_by_identifier(phone)
    if user is None or not user.is_active():
        return
    try:
        _otp().issue(phone, OtpPurpose.LOGIN, user=user, ip_address=rate_limit.client_ip())
    except OtpDeliveryException:
        pass  # logged by the service; telling the visitor would reveal that the number is registered


def _account_key(identifier):
    """Rate-limit key for an e-mail address or mobile: a hash, so no identifier is kept in the limiter's memory."""
    phone = normalize_phone(identifier) if identifier and "@" not in identifier else None
    if phone:
        return phone_key(phone)
    return hashlib.sha256((identifier or "").strip().lower().encode()).hexdigest()[:32]


def _check_login_limits(email):
    rate_limit.check(rate_limit.LOGIN_IP)
    rate_limit.check(LOGIN_ACCOUNT, subject=_account_key(email))


def _start_session(identity):
    session_id = _sessions().start(identity["user_id"], rate_limit.client_ip(),
                                   request.headers.get("User-Agent", ""))
    store_actor_in_session(identity["user_id"], identity["role"], identity["clinic_id"], identity["display_name"],
                           session_id)


def _end_session():
    _service().record_logout(current_actor())
    _sessions().revoke(session.get(SESSION_ID))
    clear_actor_from_session()


def _safe_next(value):
    """Only a path on this site ("/x"), never "//evil.com" or "https://...", so no open redirect."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


# ---------- pages (View: login.html, register.html, forgot_password.html, reset_password.html) ----------
@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_actor() is not None:
        return redirect("/")
    email, error, status = "", None, 200
    if request.method == "POST":
        email = (request.form.get("identifier") or request.form.get("email") or "")[:255]
        try:
            _check_login_limits(email)
            identity = _service().login(email, request.form.get("password", ""))
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            _start_session(identity)
            return redirect(_safe_next(request.args.get("next")))
    return render_template("login.html", email=email, error=error), status


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if current_actor() is not None:
        return redirect("/")
    form, error, status = {}, None, 200
    if request.method == "POST":
        form = {key: request.form.get(key, "") for key in ("full_name", "email", "phone", "password",
                                                            "confirm_password", "accept_privacy",
                                                            "accept_health_data", "accept_external_ai")}
        claim = False
        try:
            rate_limit.check(rate_limit.REGISTER_IP)
            identity = _service().register_patient({**form, "language": current_language()})
        except DomainException as failure:
            error, status = failure.message, failure.status_code
            claim = bool(failure.details.get("claim_url"))
        else:
            _start_session(identity)
            if identity.get("phone") and not identity.get("email"):
                try:
                    _otp().issue(identity["phone"], OtpPurpose.VERIFY_PHONE, user=_user(identity["user_id"]),
                                 ip_address=rate_limit.client_ip())
                    flash(f"Welcome, {identity['display_name']}. Enter the code we sent to your mobile to confirm "
                          "it before booking.", "success")
                except OtpDeliveryException:
                    flash(f"Welcome, {identity['display_name']}. We could not send the code yet: use 'Send a new "
                          "code' below.", "info")
                return redirect(url_for("auth.verify_phone"))
            sent = _accounts().send_verification(identity["user_id"])
            flash(f"Welcome, {identity['display_name']}. " + (
                "We sent you an e-mail: open the link in it to confirm your address before booking." if sent else
                "Confirm your e-mail before booking: use 'Send the link again' on your dashboard."), "success")
            return redirect("/")
        form.pop("password", None)
        form.pop("confirm_password", None)
        return render_template("register.html", form=form, error=error, claim=claim), status
    return render_template("register.html", form=form, error=error, claim=False), status


def _user(user_id):
    from ..daos.user_dao import UserDAO

    return UserDAO(database()).find_by_id(user_id)


# ---------- sign in with a code (phone-first; claims desk-registered records) ----------
@auth_bp.route("/login/code", methods=["GET", "POST"])
def login_code():
    if current_actor() is not None:
        return redirect("/")
    error, status = None, 200
    if request.method == "POST":
        phone = normalize_phone(request.form.get("phone", ""))
        if phone is None:
            error, status = "Enter a valid mobile number, e.g. 01001234567.", 422
        else:
            try:
                check_send_limits(phone)
            except DomainException as failure:
                error, status = failure.message, failure.status_code
            else:
                _send_login_code(phone)
                session[SESSION_OTP_PHONE] = phone
                flash(CODE_SENT, "info")
                return redirect(url_for("auth.login_code_verify", next=request.args.get("next")))
    return render_template("login_code.html", error=error), status


@auth_bp.route("/login/code/verify", methods=["GET", "POST"])
def login_code_verify():
    phone = session.get(SESSION_OTP_PHONE)
    if not phone:
        return redirect(url_for("auth.login_code"))
    error, status = None, 200
    if request.method == "POST":
        try:
            check_verify_limits(phone)
            otp = _otp().verify(phone, OtpPurpose.LOGIN, request.form.get("code", ""))
            identity = _service().login_with_code(otp)
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            _start_session(identity)
            if identity.get("claimed"):
                flash("Welcome! Your clinic record is now your account. You can choose a password in Account → "
                      "Password, or keep signing in with a code.", "success")
            return redirect(_safe_next(request.args.get("next")))
    return render_template("login_code_verify.html", masked=mask_phone(phone), error=error), status


# ---------- confirm the mobile number ----------
@auth_bp.route("/verify-phone", methods=["GET", "POST"])
@login_required
def verify_phone():
    actor = require_actor()
    user = _user(actor.user_id)
    if user is None or not user.phone_e164:
        flash("Add a mobile number to your profile first.", "info")
        return redirect("/")
    if user.phone_verified_at is not None:
        flash("Your mobile number is already confirmed.", "info")
        return redirect("/")
    error, status = None, 200
    if request.method == "POST":
        try:
            check_verify_limits(user.phone_e164)
            otp = _otp().verify(user.phone_e164, OtpPurpose.VERIFY_PHONE, request.form.get("code", ""))
            _service().verify_phone(user.user_id, otp)
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            flash("Thank you, your mobile number is confirmed. You can book appointments now.", "success")
            return redirect("/")
    return render_template("verify_phone.html", masked=mask_phone(user.phone_e164), error=error), status


@auth_bp.post("/verify-phone/send")
@login_required
def send_phone_code():
    user = _user(require_actor().user_id)
    if user is None or not user.phone_e164 or user.phone_verified_at is not None:
        return redirect("/")
    check_send_limits(user.phone_e164)
    try:
        _otp().issue(user.phone_e164, OtpPurpose.VERIFY_PHONE, user=user, ip_address=rate_limit.client_ip())
        flash("A new code is on its way.", "success")
    except OtpDeliveryException as failure:
        flash(failure.message, "error")
    return redirect(url_for("auth.verify_phone"))


# ---------- choose / change the password ----------
@auth_bp.route("/account/password", methods=["GET", "POST"])
@login_required
def account_password():
    user = _user(require_actor().user_id)
    error, status = None, 200
    if request.method == "POST":
        try:
            rate_limit.check(rate_limit.PASSWORD_RESET_IP)
            _service().set_password(user.user_id, request.form.get("current_password", ""),
                                    request.form.get("password", ""), request.form.get("confirm_password", ""))
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            flash("Your password is saved. You can sign in with it or with a code.", "success")
            return redirect("/")
    return render_template("account_password.html", needs_current=user.has_usable_password, error=error), status


@auth_bp.post("/logout")
def logout():
    _end_session()
    flash("You have been logged out.", "success")
    return redirect(url_for("auth.login"))


@auth_bp.get("/verify-email")
def verify_email_link():
    """Links carry the token in the query string, so it never appears in access logs (gunicorn logs the path only)."""
    return verify_email(request.args.get("token", "")[:128])


@auth_bp.get("/verify-email/<token>")
def verify_email(token):  # links mailed by older versions
    try:
        _accounts().verify_email(token)
    except DomainException as failure:
        flash(failure.message, "error")
    else:
        flash("Thank you, your e-mail is confirmed. You can book appointments now.", "success")
    return redirect("/" if current_actor() else url_for("auth.login"))


@auth_bp.post("/verify-email/resend")
@login_required
def resend_verification():
    rate_limit.check(rate_limit.VERIFY_RESEND_USER)
    if _accounts().send_verification(require_actor().user_id):
        flash("A new confirmation link is on its way to your inbox.", "success")
    else:
        flash("Your e-mail is already confirmed, or the e-mail could not be sent. Try again later.", "info")
    return redirect(request.referrer if request.referrer and request.referrer.startswith(request.host_url) else "/")


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    email, error, status, sent = "", None, 200, False
    if request.method == "POST":
        email = request.form.get("email", "")[:255]
        try:
            rate_limit.check(rate_limit.PASSWORD_RESET_IP)
            rate_limit.check(PASSWORD_RESET_ACCOUNT, subject=_account_key(email))
            _accounts().request_password_reset(email)
        except DomainException as failure:
            if failure.status_code == 429:
                error, status = failure.message, failure.status_code
            elif isinstance(failure, ValidationException):
                error, status = failure.message, failure.status_code
            else:
                sent = True
        else:
            sent = True
    return render_template("forgot_password.html", email=email, error=error, sent=sent,
                           sent_message=RESET_SENT), status


@auth_bp.route("/reset-password", methods=["GET", "POST"])
def reset_password_link():
    """Token in the query string (kept out of access logs); the form posts back to the same URL."""
    return reset_password(request.args.get("token", "")[:128])


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):  # links mailed by older versions
    accounts = _accounts()
    if request.method == "GET":
        valid = accounts.reset_token_is_valid(token)
        return render_template("reset_password.html", valid=valid, error=None), 200 if valid else 410
    try:
        rate_limit.check(rate_limit.PASSWORD_RESET_IP)
        accounts.reset_password(token, request.form.get("password", ""), request.form.get("confirm_password", ""))
    except DomainException as failure:
        valid = accounts.reset_token_is_valid(token)
        return render_template("reset_password.html", valid=valid, error=failure.message), failure.status_code
    clear_actor_from_session()
    flash("Your password was changed and every device was signed out. Log in with the new password.", "success")
    return redirect(url_for("auth.login"))


# ---------- JSON API ----------
@auth_api_bp.post("/register")
def api_register():
    rate_limit.check(rate_limit.REGISTER_IP)
    identity = _service().register_patient({**json_body(), "language": current_language()})
    _start_session(identity)
    _accounts().send_verification(identity["user_id"])
    return json_ok(identity, 201)


@auth_api_bp.post("/login")
def api_login():
    body = json_body()
    identifier = str(body.get("identifier") or body.get("email") or "")[:255]
    _check_login_limits(identifier)
    identity = _service().login(identifier, body.get("password"))
    _start_session(identity)
    return json_ok(identity)


@auth_api_bp.post("/otp/request")
def api_otp_request():
    phone = normalize_phone(str(json_body().get("phone") or ""))
    if phone is None:
        raise ValidationException("Enter a valid mobile number, e.g. 01001234567.")
    check_send_limits(phone)
    _send_login_code(phone)
    return json_ok({"message": CODE_SENT}, 202)


@auth_api_bp.post("/otp/verify")
def api_otp_verify():
    body = json_body()
    phone = normalize_phone(str(body.get("phone") or ""))
    if phone is None:
        raise ValidationException("Enter a valid mobile number, e.g. 01001234567.")
    check_verify_limits(phone)
    otp = _otp().verify(phone, OtpPurpose.LOGIN, body.get("code"))
    identity = _service().login_with_code(otp)
    _start_session(identity)
    return json_ok(identity)


@auth_api_bp.post("/logout")
def api_logout():
    _end_session()
    return json_ok({"logged_out": True})


@auth_api_bp.post("/password/forgot")
def api_forgot_password():
    email = str(json_body().get("email") or "")[:255]
    rate_limit.check(rate_limit.PASSWORD_RESET_IP)
    rate_limit.check(PASSWORD_RESET_ACCOUNT, subject=_account_key(email))
    _accounts().request_password_reset(email)
    return json_ok({"message": RESET_SENT}, 202)


@auth_api_bp.get("/me")
def api_me():
    actor = require_actor()
    return json_ok({"user_id": actor.user_id, "role": actor.role.value, "clinic_id": actor.clinic_id})
