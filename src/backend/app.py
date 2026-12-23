import importlib
import logging
import os
import pkgutil
import re
import uuid
from datetime import timedelta
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # .env support is optional; real environment variables still work
    load_dotenv = None
from urllib.parse import urlparse

from flask import (Blueprint, Flask, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.exceptions import HTTPException

from .adapters import provider_health
from .daos.database import Database
from .i18n import LANGUAGES, SESSION_LANGUAGE, current_language, text_direction, translate
from .middleware import rate_limit
from .middleware.auth import csrf_token, current_actor, verify_csrf
from .middleware.security import apply_security_headers
from .models import Role
from .models.exceptions import DomainException, TooManyRequestsException, UnauthenticatedException

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ROOT = PROJECT_ROOT / "src" / "frontend"
REQUEST_ID_HEADER = "X-Request-ID"
VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9\-_.]{8,40}$")
# First endpoint that exists wins, so every branch still runs before all slices are merged.
ROLE_HOME_ENDPOINTS = {
    Role.PATIENT: ("chat.dashboard", "booking.doctor_search"),
    Role.DOCTOR: ("doctor.workspace",),
    Role.CLINIC_ADMIN: ("knowledge_admin.admin_page", "clinic_admin.setup"),
    Role.SUPPORT: ("reception.console",),
}
NAVIGATION = {
    Role.PATIENT: (("chat.dashboard", "My dashboard"), ("booking.doctor_search", "Find a doctor"),
                   ("booking.my_appointments", "My appointments"), ("family.page", "Family & waitlist"),
                   ("privacy.account", "Privacy & data"), ("support.contact_page", "Contact admin")),
    Role.DOCTOR: (("doctor.workspace", "My workspace"), ("doctor_copilot.page", "AI copilot"),
                  ("ops.audit_log", "Audit log"), ("ops.notifications", "Notifications"),
                  ("support.contact_page", "Contact admin")),
    Role.CLINIC_ADMIN: (("knowledge_admin.admin_page", "Knowledge base"), ("clinic_admin.setup", "Clinics & doctors"),
                        ("admin_ops.ops_page", "Operations"), ("admin_ops.copilot_page", "AI copilot"),
                        ("ops.audit_log", "Audit log"), ("ops.notifications", "Notifications"),
                        ("insurance.admin_page", "Insurance"), ("privacy.admin_page", "Privacy & AI"),
                        ("support.contact_page", "Contact admin")),
    Role.SUPPORT: (("reception.console", "Reception"), ("reception.new_booking", "Book for a patient"),
                   ("support.contact_page", "Contact admin")),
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
            "SEED_DEFAULT_PASSWORD": _env("SEED_DEFAULT_PASSWORD", "ClinicCare2026"),
            # Length of one bookable slot; the data dictionary has no column for it.
            "SLOT_MINUTES": int(_env("SLOT_MINUTES", 30)),
            # LLM: "groq", "openai", "gemini" or "none"; empty = first provider with a key. LLM_MODEL = primary's model.
            "LLM_PROVIDER": _env("LLM_PROVIDER"),
            "LLM_FALLBACK_PROVIDER": _env("LLM_FALLBACK_PROVIDER"),
            "LLM_MODEL": _env("LLM_MODEL"),
            "GROQ_API_KEY": _env("GROQ_API_KEY"),
            "OPENAI_API_KEY": _env("OPENAI_API_KEY"),
            "OPENAI_MODEL": _env("OPENAI_MODEL"),
            "GEMINI_API_KEY": _env("GEMINI_API_KEY"),
            "GEMINI_MODEL": _env("GEMINI_MODEL", "gemini-3.8-flash"),
            "LLM_TIMEOUT_SECONDS": int(_env("LLM_TIMEOUT_SECONDS", 8)),
            # whole provider chain for one answer; past it the extractive answer is returned
            "LLM_TOTAL_BUDGET_SECONDS": float(_env("LLM_TOTAL_BUDGET_SECONDS", 12)),
            "EMBEDDING_BACKEND": _env("EMBEDDING_BACKEND", "hash"),
            "EMBEDDING_MODEL": _env("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
            "RAG_TOP_K": int(_env("RAG_TOP_K", 5)),
            "RAG_MIN_SCORE": float(_env("RAG_MIN_SCORE", 0.14)),
            "RAG_CHUNK_MAX_CHARS": int(_env("RAG_CHUNK_MAX_CHARS", 500)),
            "CHAT_RETENTION_HOURS": int(_env("CHAT_RETENTION_HOURS", 720)),
            # Speech (adapters/speech_client.py). No usable engine -> the browser's SpeechRecognition/speechSynthesis.
            "STT_ENGINE": _env("STT_ENGINE", "groq"),               # groq | openai | browser | none
            "STT_FALLBACK_ENGINE": _env("STT_FALLBACK_ENGINE", "openai"),
            "STT_MODEL": _env("STT_MODEL", "whisper-large-v3-turbo"),  # model of the primary STT engine
            "TTS_ENGINE": _env("TTS_ENGINE", "elevenlabs"),         # elevenlabs | openai | browser | none
            "TTS_FALLBACK_ENGINE": _env("TTS_FALLBACK_ENGINE", "openai"),
            "ELEVENLABS_API_KEY": _env("ELEVENLABS_API_KEY"),
            "ELEVENLABS_VOICE_ID": _env("ELEVENLABS_VOICE_ID"),
            "ELEVENLABS_MODEL": _env("ELEVENLABS_MODEL"),
            "OPENAI_TTS_MODEL": _env("OPENAI_TTS_MODEL"),
            "OPENAI_TTS_VOICE": _env("OPENAI_TTS_VOICE"),
            "SPEECH_TIMEOUT_SECONDS": int(_env("SPEECH_TIMEOUT_SECONDS", 10)),
            "SPEECH_TOTAL_BUDGET_SECONDS": float(_env("SPEECH_TOTAL_BUDGET_SECONDS", 15)),
            # security
            "PUBLIC_BASE_URL": _env("PUBLIC_BASE_URL", "http://localhost:5000"),
            "TRUSTED_PROXY_COUNT": int(_env("TRUSTED_PROXY_COUNT", 0)),
            "SESSION_IDLE_MINUTES": int(_env("SESSION_IDLE_MINUTES", 120)),
            "REQUIRE_EMAIL_VERIFICATION": _env_bool("REQUIRE_EMAIL_VERIFICATION", True),
            "RATE_LIMIT_ENABLED": _env_bool("RATE_LIMIT_ENABLED", True),
            "RATE_LIMIT_BACKEND": _env("RATE_LIMIT_BACKEND", "memory"),   # memory | redis
            "REDIS_URL": _env("REDIS_URL"),
            "RATE_LIMIT_ALLOW_MEMORY": _env_bool("RATE_LIMIT_ALLOW_MEMORY", False),  # production escape hatch
            # notifications (adapters/notify.py): console | smtp | none, console | twilio | none, console | twilio | meta | none
            "NOTIFY_EMAIL_BACKEND": _env("NOTIFY_EMAIL_BACKEND", "console"),
            "NOTIFY_SMS_BACKEND": _env("NOTIFY_SMS_BACKEND", "console"),
            "NOTIFY_WHATSAPP_BACKEND": _env("NOTIFY_WHATSAPP_BACKEND", "none"),
            "NOTIFY_DEFAULT_CHANNELS": _env("NOTIFY_DEFAULT_CHANNELS", "EMAIL"),  # comma list: EMAIL,SMS,WHATSAPP
            "SMTP_HOST": _env("SMTP_HOST"),
            "SMTP_PORT": int(_env("SMTP_PORT", 587)),
            "SMTP_USERNAME": _env("SMTP_USERNAME"),
            "SMTP_PASSWORD": _env("SMTP_PASSWORD"),
            "SMTP_FROM": _env("SMTP_FROM", "ClinicCare <no-reply@cliniccare.local>"),
            "SMTP_SECURITY": _env("SMTP_SECURITY", "starttls"),  # starttls | ssl | none
            "TWILIO_ACCOUNT_SID": _env("TWILIO_ACCOUNT_SID"),
            "TWILIO_AUTH_TOKEN": _env("TWILIO_AUTH_TOKEN"),
            "TWILIO_SMS_FROM": _env("TWILIO_SMS_FROM"),
            "TWILIO_WHATSAPP_FROM": _env("TWILIO_WHATSAPP_FROM"),
            "WHATSAPP_CLOUD_TOKEN": _env("WHATSAPP_CLOUD_TOKEN"),
            "WHATSAPP_PHONE_NUMBER_ID": _env("WHATSAPP_PHONE_NUMBER_ID"),
            "NOTIFY_TIMEOUT_SECONDS": int(_env("NOTIFY_TIMEOUT_SECONDS", 10)),
            # two-way WhatsApp (services/messaging.py, controllers/webhook_controller.py)
            "WHATSAPP_APP_SECRET": _env("WHATSAPP_APP_SECRET"),        # signs Meta webhooks (X-Hub-Signature-256)
            "WHATSAPP_VERIFY_TOKEN": _env("WHATSAPP_VERIFY_TOKEN"),    # Meta webhook subscription handshake
            "WHATSAPP_TEMPLATE_LANG_EN": _env("WHATSAPP_TEMPLATE_LANG_EN", "en"),
            "WHATSAPP_TEMPLATE_LANG_AR": _env("WHATSAPP_TEMPLATE_LANG_AR", "ar"),
            "TWILIO_WEBHOOK_URL": _env("TWILIO_WEBHOOK_URL"),          # the exact public URL Twilio posts to
            "PROMPT_TTL_HOURS": int(_env("PROMPT_TTL_HOURS", 72)),     # how long a "1" / "2" reply can answer
            # phone-first sign-in (services/otp_service.py)
            "OTP_CHANNELS": _env("OTP_CHANNELS", "SMS"),               # comma list, tried in order: SMS,WHATSAPP
            "OTP_TTL_SECONDS": int(_env("OTP_TTL_SECONDS", 300)),
            "OTP_MAX_ATTEMPTS": int(_env("OTP_MAX_ATTEMPTS", 5)),
            "WAITLIST_OFFER_MINUTES": int(_env("WAITLIST_OFFER_MINUTES", 30)),
            # PDPL 151/2020 (services/privacy_service.py)
            "EXTERNAL_AI_ENABLED": _env_bool("EXTERNAL_AI_ENABLED", True),   # false = no LLM/STT/TTS call at all
            "PRIVACY_NOTICE_VERSION": _env("PRIVACY_NOTICE_VERSION"),          # empty = the version in the code
            "PRIVACY_CONTROLLER_NAME": _env("PRIVACY_CONTROLLER_NAME", "ClinicCare"),
            "PRIVACY_CONTACT_EMAIL": _env("PRIVACY_CONTACT_EMAIL"),
            "TTS_VOICE_EN": _env("TTS_VOICE_EN", "en-US-AriaNeural"),  # not read by any engine (legacy edge-tts names)
            "TTS_VOICE_AR": _env("TTS_VOICE_AR", "ar-EG-SalmaNeural"),
        } | _template_settings()


def _template_settings():
    """WHATSAPP_TEMPLATE_<KIND> (approved Meta template name) and TWILIO_CONTENT_SID_<KIND> for every message kind."""
    from .services.messaging import TEMPLATE_KINDS

    values = {}
    for kind in TEMPLATE_KINDS:
        values[f"WHATSAPP_TEMPLATE_{kind}"] = _env(f"WHATSAPP_TEMPLATE_{kind}")
        values[f"TWILIO_CONTENT_SID_{kind}"] = _env(f"TWILIO_CONTENT_SID_{kind}")
    return values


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
        # tests never call a real LLM or speech service, even with keys in .env
        for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ELEVENLABS_API_KEY"):
            values[key] = None
        values["LLM_PROVIDER"] = "none"
        values["NOTIFY_EMAIL_BACKEND"] = values["NOTIFY_SMS_BACKEND"] = "console"
        values["NOTIFY_WHATSAPP_BACKEND"] = "none"
        values["RATE_LIMIT_BACKEND"] = "memory"
        values["EMBEDDING_BACKEND"] = "hash"
        return values


class ProductionConfig(Config):
    NAME = "production"
    DEBUG = False

    @classmethod
    def load(cls):
        secret = os.environ.get("SECRET_KEY") or ""
        if len(secret) < 32 or secret in INSECURE_SECRETS:
            raise RuntimeError("SECRET_KEY must be set to a random value of at least 32 characters in production.")
        values = super().load()
        values["SESSION_COOKIE_SECURE"] = _env_bool("SESSION_COOKIE_SECURE", True)
        values["SESSION_COOKIE_NAME"] = "__Host-session" if values["SESSION_COOKIE_SECURE"] else "session"
        if "portal_dev_password" in values["DATABASE_URL"]:
            logger.warning("config_insecure name=DATABASE_URL problem=default_password")
        return values


INSECURE_SECRETS = {"dev-only-insecure-secret-key", "change-me-to-a-long-random-string"}

CONFIGS = {"development": DevelopmentConfig, "testing": TestingConfig, "production": ProductionConfig}


def load_config(config_name=None):
    name = (config_name or os.environ.get("FLASK_CONFIG") or "development").lower()
    if name not in CONFIGS:
        raise ValueError(f"Unknown configuration '{name}'.")
    return CONFIGS[name].load()


def load_environment():
    if load_dotenv is None:
        return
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
        return apply_security_headers(response, production=app.config["CONFIG_NAME"] == "production",
                                      signed_in=getattr(g, "actor", None) is not None)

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
            "ui_lang": current_language(),
            "ui_dir": text_direction(),
            "t": translate,
            "system_status": lambda: system_status(app),
            "welcome": lambda: _welcome(app),
            "needs_email_verification": lambda: _needs_email_verification(app, actor),
        }


def _register_error_handlers(app):
    @app.errorhandler(DomainException)
    def _domain_error(error):
        if isinstance(error, TooManyRequestsException):
            if _wants_json():
                response = _error_json(429, error.error_code, error.message, error.details)
            else:
                response = app.make_response((render_template("error.html", request_id=get_request_id(),
                                                              title="Too many requests", message=error.message), 429))
            response.headers["Retry-After"] = str(error.retry_after)
            return response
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


def _needs_email_verification(app, actor):
    """Patients with neither a confirmed e-mail nor a confirmed mobile see a banner (booking needs one of them):
    "email" (re-send the link) or "phone" (enter / re-send the code). False when nothing is needed."""
    if actor is None or actor.role != Role.PATIENT or not app.config.get("REQUIRE_EMAIL_VERIFICATION", True):
        return False
    from .daos.user_dao import UserDAO

    user = UserDAO(app.extensions["database"]).find_by_id(actor.user_id)
    if user is None or user.contact_verified:
        return False
    return "email" if user.email else "phone"


def _welcome(app):
    from .services.greeting import welcome

    return welcome(app.extensions["database"], current_actor(), current_language())


def system_status(app):
    """Names for the status badges (storage, embeddings, AI and voice chains). Never includes a key."""
    from .adapters.llm_client import FallbackLlmClient, build_llm_client
    from .adapters.speech_client import build_stt, build_tts
    from .models import EMBEDDING_DIMENSIONS

    names = {"groq": "Groq", "openai": "OpenAI", "gemini": "Gemini", "elevenlabs": "ElevenLabs"}
    llm = build_llm_client(app.config)
    providers = [client.provider for client in llm.clients] if isinstance(llm, FallbackLlmClient) else (
        [llm.provider] if llm else [])
    stt, tts = build_stt(app.config), build_tts(app.config)
    return {
        "storage": "SQLite Dev" if app.extensions["database"].is_sqlite else "PostgreSQL pgvector",
        "embedding": f"Hash-{EMBEDDING_DIMENSIONS}",
        "ai_chain": " → ".join([names.get(p, p) for p in providers] + ["Extractive"]),
        "stt_chain": " → ".join([names.get(p, p) for p in (stt.providers if stt else [])] + ["Browser"]),
        "tts_chain": " → ".join([names.get(p, p) for p in (tts.providers if tts else [])] + ["Browser"]),
    }


def _worker_state(app):
    from .services.worker_health import WorkerHealth

    try:
        return WorkerHealth(app.extensions["database"]).status()
    except Exception:  # noqa: BLE001 - the health route itself must answer
        logger.exception("worker_health_failed")
        return {"state": "unknown", "workers": []}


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

    @app.get("/lang/<code>")
    def set_language(code):
        """Bilingual toggle without JavaScript: remembers the language and returns to the same page."""
        if code in LANGUAGES:
            session[SESSION_LANGUAGE] = code
        return redirect(_safe_back_url())

    @app.get("/api/v1/health")
    def health():
        """Liveness of the web process (always 200 while it serves) plus the worker's state, for dashboards."""
        return jsonify({"status": "ok", "config": app.config["CONFIG_NAME"], "worker": _worker_state(app)["state"]})

    @app.get("/api/v1/health/worker")
    def health_worker():
        """200 when a background worker beat recently and its passes succeed; 503 (stale/failing/missing) otherwise.
        Point an uptime monitor here: reminders and notifications stop silently when the worker dies."""
        status = _worker_state(app)
        body = {"status": status["state"], "workers": [
            {key: worker[key] for key in ("state", "seconds_since_beat", "seconds_since_success", "passes",
                                           "failures")} for worker in status["workers"]]}
        response = jsonify(body)
        response.status_code = 200 if status["state"] == "ok" else 503
        response.headers["Cache-Control"] = "no-store"
        return response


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
    for key_name, problem in provider_health.key_report(app.config).items():  # names only, never values
        logger.warning("config_key_unusable name=%s problem=%s (provider skipped; fallback used)", key_name, problem)
    if app.config["TRUSTED_PROXY_COUNT"]:
        from werkzeug.middleware.proxy_fix import ProxyFix

        count = app.config["TRUSTED_PROXY_COUNT"]  # real client IP for rate limits and the audit log
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=count, x_proto=count, x_host=count)
    database = Database().init_app(app)
    if database.is_sqlite:
        database.create_tables()  # PostgreSQL tables come from deployment/migrate.py
    rate_limit.init_app(app)
    _register_request_hooks(app)
    _register_error_handlers(app)
    _register_core_routes(app)
    _register_controller_blueprints(app)
    return app
