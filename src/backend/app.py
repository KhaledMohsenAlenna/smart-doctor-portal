import importlib
import logging
import os
import pkgutil
import re
import uuid
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from urllib.parse import urlparse

from flask import (Blueprint, Flask, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.exceptions import HTTPException

from .daos.database import Database
from .middleware.auth import csrf_token, current_actor, verify_csrf
from .models import Role
from .models.exceptions import DomainException, UnauthenticatedException

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ROOT = PROJECT_ROOT / "src" / "frontend"
REQUEST_ID_HEADER = "X-Request-ID"
VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9\-_.]{8,40}$")
# First endpoint that exists wins, so every branch still runs before all slices are merged.
ROLE_HOME_ENDPOINTS = {
    Role.PATIENT: ("chat.dashboard", "booking.doctor_search"),
    Role.DOCTOR: ("doctor.workspace",),
    Role.CLINIC_ADMIN: ("knowledge_admin.admin_page", "clinic_admin.setup"),
}
NAVIGATION = {
    Role.PATIENT: (("chat.dashboard", "My dashboard"), ("booking.doctor_search", "Find a doctor"),
                   ("booking.my_appointments", "My appointments")),
    Role.DOCTOR: (("doctor.workspace", "My workspace"),),
    Role.CLINIC_ADMIN: (("knowledge_admin.admin_page", "Knowledge base"), ("clinic_admin.setup", "Clinics & doctors")),
}
ANONYMOUS_NAVIGATION = (("booking.doctor_search", "Find a doctor"),)

logger = logging.getLogger("backend.app")


def _env(name, default=None):
    value = os.environ.get(name)
    return default if value in (None, "") else value


def _env_bool(name, default):
    value = os.environ.get(name)
    return default if value in (None, "") else value.strip().lower() in {"1", "true", "yes", "on"}


class Config:
    NAME = "development"
    DEBUG = True
    TESTING = False
    SHOW_DEMO_CREDENTIALS = True
    DATABASE_URL_ENV = "DATABASE_URL"
    DEFAULT_DATABASE_URL = "postgresql+psycopg://portal:portal_dev_password@localhost:5432/portal"

    @classmethod
    def load(cls):
        return {
            "CONFIG_NAME": cls.NAME,
            "DEBUG": cls.DEBUG,
            "TESTING": cls.TESTING,
            "SECRET_KEY": _env("SECRET_KEY", "dev-only-insecure-secret-key"),
            "DATABASE_URL": _env(cls.DATABASE_URL_ENV, cls.DEFAULT_DATABASE_URL),
            "SESSION_COOKIE_HTTPONLY": True,
            "SESSION_COOKIE_SAMESITE": "Lax",
            "SESSION_COOKIE_SECURE": False,
            "PERMANENT_SESSION_LIFETIME": timedelta(hours=8),
            "MAX_CONTENT_LENGTH": 10 * 1024 * 1024,
            "DEFAULT_CLINIC_ID": int(_env("DEFAULT_CLINIC_ID", 1)),
            "SHOW_DEMO_CREDENTIALS": _env_bool("SHOW_DEMO_CREDENTIALS", cls.SHOW_DEMO_CREDENTIALS),
            "SEED_DEFAULT_PASSWORD": _env("SEED_DEFAULT_PASSWORD", "ClinicCare2026"),
            # Length of one bookable slot; the data dictionary has no column for it.
            "SLOT_MINUTES": int(_env("SLOT_MINUTES", 30)),
            "GEMINI_API_KEY": _env("GEMINI_API_KEY"),
            "GEMINI_MODEL": _env("GEMINI_MODEL", "gemini-2.5-flash"),
            "LLM_TIMEOUT_SECONDS": int(_env("LLM_TIMEOUT_SECONDS", 20)),
            "EMBEDDING_BACKEND": _env("EMBEDDING_BACKEND", "hash"),
            "EMBEDDING_MODEL": _env("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
            "RAG_TOP_K": int(_env("RAG_TOP_K", 5)),
            "RAG_MIN_SCORE": float(_env("RAG_MIN_SCORE", 0.14)),
            "RAG_CHUNK_MAX_CHARS": int(_env("RAG_CHUNK_MAX_CHARS", 500)),
            "CHAT_RETENTION_HOURS": int(_env("CHAT_RETENTION_HOURS", 720)),
            "STT_ENGINE": _env("STT_ENGINE", "gemini"),
            "STT_MODEL": _env("STT_MODEL", "tiny"),
            "TTS_ENGINE": _env("TTS_ENGINE", "edge-tts"),
            "TTS_VOICE_EN": _env("TTS_VOICE_EN", "en-US-AriaNeural"),
            "TTS_VOICE_AR": _env("TTS_VOICE_AR", "ar-EG-SalmaNeural"),
        }


class DevelopmentConfig(Config):
    pass


class TestingConfig(Config):
    NAME = "testing"
    DEBUG = False
    TESTING = True
    DATABASE_URL_ENV = "TEST_DATABASE_URL"
    DEFAULT_DATABASE_URL = "postgresql+psycopg://portal:portal_dev_password@localhost:5432/portal_test"

    @classmethod
    def load(cls):
        values = super().load()
        values["GEMINI_API_KEY"] = None
        values["EMBEDDING_BACKEND"] = "hash"
        return values


class ProductionConfig(Config):
    NAME = "production"
    DEBUG = False
    SHOW_DEMO_CREDENTIALS = False

    @classmethod
    def load(cls):
        if not os.environ.get("SECRET_KEY"):
            raise RuntimeError("SECRET_KEY must be set in production.")
        values = super().load()
        values["SESSION_COOKIE_SECURE"] = True
        values["SHOW_DEMO_CREDENTIALS"] = False
        return values


CONFIGS = {"development": DevelopmentConfig, "testing": TestingConfig, "production": ProductionConfig}


def load_config(config_name=None):
    name = (config_name or os.environ.get("FLASK_CONFIG") or "development").lower()
    if name not in CONFIGS:
        raise ValueError(f"Unknown configuration '{name}'.")
    return CONFIGS[name].load()


def load_environment():
    for candidate in (PROJECT_ROOT / ".env", PROJECT_ROOT / "deployment" / ".env"):
        if candidate.exists():
            load_dotenv(candidate, override=False)


def get_request_id():
    try:
        request_id = getattr(g, "request_id", None)
    except RuntimeError:
        return "no-request-context"
    if request_id is None:
        request_id = uuid.uuid4().hex
        g.request_id = request_id
    return request_id


def _error_json(status_code, code, message, details=None):
    body = {"error": {"code": code, "message": message, "status": status_code, "request_id": get_request_id()}}
    if details:
        body["error"]["details"] = details
    response = jsonify(body)
    response.status_code = status_code
    return response


def _wants_json():
    return request.path.startswith("/api/")


def _safe_back_url():
    """The page the user came from, but only if it is on this site (no open redirect)."""
    referrer = request.referrer
    if referrer:
        parsed = urlparse(referrer)
        if parsed.netloc == request.host and parsed.path.startswith("/"):
            return parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return "/"


def _register_request_hooks(app):
    @app.before_request
    def _assign_request_id_and_check_csrf():
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        g.request_id = incoming if VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        verify_csrf()

    @app.after_request
    def _expose_request_id(response):
        response.headers[REQUEST_ID_HEADER] = get_request_id()
        return response

    @app.context_processor
    def _template_globals():
        actor = current_actor()
        links = NAVIGATION.get(actor.role, ()) if actor else ANONYMOUS_NAVIGATION
        return {
            "csrf_token": csrf_token,
            "current_actor": actor,
            "display_name": session_display_name(),
            "has_endpoint": lambda name: name in app.view_functions,
            "nav_links": [(endpoint, label) for endpoint, label in links if endpoint in app.view_functions],
            "show_demo_credentials": app.config["SHOW_DEMO_CREDENTIALS"],
        }


def _register_error_handlers(app):
    @app.errorhandler(DomainException)
    def _domain_error(error):
        if _wants_json():
            return _error_json(error.status_code, error.error_code, error.message, error.details)
        if isinstance(error, UnauthenticatedException) and "auth.login" in app.view_functions:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("auth.login", next=request.path))
        flash(f"{error.message} ({error.status_code})", "error")
        return redirect(_safe_back_url())

    @app.errorhandler(HTTPException)
    def _http_error(error):
        if _wants_json():
            return _error_json(error.code or 500, error.name.upper().replace(" ", "_"), error.description)
        return error

    @app.errorhandler(Exception)
    def _unexpected_error(error):
        logger.exception("unexpected_error request_id=%s", get_request_id())
        if _wants_json():
            return _error_json(500, "INTERNAL_ERROR", "An unexpected error occurred.")
        # Pages get an HTML error page with the reference id, never a stack trace.
        return render_template("error.html", request_id=get_request_id()), 500


def _register_controller_blueprints(app):
    package = importlib.import_module(f"{__package__}.controllers")
    for module_info in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module(f"{package.__name__}.{module_info.name}")
        for value in vars(module).values():
            if isinstance(value, Blueprint) and value.name not in app.blueprints:
                app.register_blueprint(value)


def session_display_name():
    return session.get("display_name")


def home_url_for(actor, app):
    if actor is None:
        return url_for("auth.login") if "auth.login" in app.view_functions else None
    for endpoint in ROLE_HOME_ENDPOINTS.get(actor.role, ()):
        if endpoint in app.view_functions:
            return url_for(endpoint)
    return None


def _register_core_routes(app):
    @app.get("/")
    def index():
        target = home_url_for(current_actor(), app)
        if target:
            return redirect(target)
        return jsonify({"service": "Doctor Appointment & Patient Portal", "status": "ok"})

    @app.get("/api/v1/health")
    def health():
        return jsonify({"status": "ok", "config": app.config["CONFIG_NAME"]})

def create_app(config_name=None, overrides=None):
    load_environment()
    app = Flask(
        __name__,
        template_folder=str(FRONTEND_ROOT / "views"),
        static_folder=str(FRONTEND_ROOT / "css"),
        static_url_path="/static/css",
    )
    app.config.update(load_config(config_name))
    if overrides:
        app.config.update(overrides)
    logging.basicConfig(level=logging.DEBUG if app.config["DEBUG"] else logging.INFO)
    database = Database().init_app(app)
    if database.is_sqlite:
        database.create_tables()  # PostgreSQL tables come from deployment/schema.sql
    _register_request_hooks(app)
    _register_error_handlers(app)
    _register_core_routes(app)
    _register_controller_blueprints(app)
    return app
