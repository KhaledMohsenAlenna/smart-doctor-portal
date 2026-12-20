"""AuthController: S1 login / register screens and /api/v1/auth (UC-01, UC-03, UC-04)."""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ...middleware.auth import clear_actor_from_session, current_actor, require_actor, store_actor_in_session
from ...models.exceptions import DomainException
from ...services.auth_service import AuthService
from ..common.responses import database, json_body, json_ok

auth_bp = Blueprint("auth", __name__)
auth_api_bp = Blueprint("auth_api", __name__, url_prefix="/api/v1/auth")

DEMO_ACCOUNTS = (
    ("Patient", "mona.hassan@example.test"),
    ("Doctor", "dr.ahmed@cliniccare.test"),
    ("Clinic admin", "admin@cliniccare.test"),
)


def _service():
    return AuthService(database(), current_app.config)


def _send_verification(user_id):
    """UC-02: e-mail a confirmation link right after registration (never blocks the registration)."""
    from .account_controller import send_verification_for

    try:
        return send_verification_for(user_id)
    except DomainException:
        return None


def _start_session(identity):
    store_actor_in_session(identity["user_id"], identity["role"], identity["clinic_id"], identity["display_name"])


def _safe_next(value):
    """Only a path on this site ("/x"), never "//evil.com" or "https://...", so no open redirect."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


# ---------- pages (View: login.html, register.html) ----------
@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_actor() is not None:
        return redirect("/")
    email, error, status = "", None, 200
    if request.method == "POST":
        email = request.form.get("email", "")
        try:
            identity = _service().login(email, request.form.get("password", ""))
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            _start_session(identity)
            return redirect(_safe_next(request.args.get("next")))
    return render_template("login.html", email=email, error=error, demo_accounts=DEMO_ACCOUNTS,
                           demo_password=current_app.config["SEED_DEFAULT_PASSWORD"]), status


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    if current_actor() is not None:
        return redirect("/")
    form, error, status = {}, None, 200
    if request.method == "POST":
        form = {key: request.form.get(key, "") for key in ("full_name", "email", "phone", "password",
                                                            "confirm_password")}
        try:
            identity = _service().register_patient(form)
        except DomainException as failure:
            error, status = failure.message, failure.status_code
        else:
            _start_session(identity)
            flash(f"Welcome, {identity['display_name']}. Your account is ready.", "success")
            link = _send_verification(identity["user_id"])
            if link:
                flash(f"Please confirm your e-mail. Development link (no mail server): {link}", "info")
            return redirect("/")
    form.pop("password", None)
    form.pop("confirm_password", None)
    return render_template("register.html", form=form, error=error), status


@auth_bp.post("/logout")
def logout():
    _service().record_logout(current_actor())
    clear_actor_from_session()
    flash("You have been logged out.", "success")
    return redirect(url_for("auth.login"))


# ---------- JSON API ----------
@auth_api_bp.post("/register")
def api_register():
    identity = _service().register_patient(json_body())
    _start_session(identity)
    _send_verification(identity["user_id"])
    return json_ok(identity, 201)


@auth_api_bp.post("/login")
def api_login():
    body = json_body()
    identity = _service().login(body.get("email"), body.get("password"))
    _start_session(identity)
    return json_ok(identity)


@auth_api_bp.post("/logout")
def api_logout():
    _service().record_logout(current_actor())
    clear_actor_from_session()
    return json_ok({"logged_out": True})


@auth_api_bp.get("/me")
def api_me():
    actor = require_actor()
    return json_ok({"user_id": actor.user_id, "role": actor.role.value, "clinic_id": actor.clinic_id})
