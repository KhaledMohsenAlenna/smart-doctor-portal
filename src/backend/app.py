import importlib
import logging
import os
import re
import uuid

import click
from datetime import timedelta
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # .env support is optional; real environment variables still work
    load_dotenv = None
from urllib.parse import urlparse

from flask import (Blueprint, Flask, flash, g, jsonify, make_response, redirect, render_template, request,
                   session, url_for)
from werkzeug.exceptions import HTTPException

from .adapters import provider_health
from .adapters.tls import ensure_trusted_certificates
from .daos.database import Database
from .i18n import LANGUAGES, SESSION_LANGUAGE, current_language, text_direction, translate
from .middleware.auth import csrf_token, current_actor, verify_csrf
from .middleware.rate_limit import FixedWindowRateLimiter, check_rate_limit
from .models import Role, passwords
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
}
NAVIGATION = {
    Role.PATIENT: (("chat.dashboard", "My dashboard"), ("booking.doctor_search", "Find a doctor"),
                   ("booking.my_appointments", "My appointments"), ("account.my_notifications", "Notifications"),
                   ("account.records", "Records"), ("account.profile", "Profile"),
                   ("support.contact_page", "Contact admin")),
    Role.DOCTOR: (("doctor.workspace", "My workspace"), ("availability.time_off", "Time off"),
                  ("account.records", "Records"), ("doctor_copilot.page", "AI copilot"),
                  ("ops.audit_log", "Audit log"), ("ops.notifications", "Notifications"),
                  ("account.profile", "Profile"), ("support.contact_page", "Contact admin")),
    Role.CLINIC_ADMIN: (("knowledge_admin.admin_page", "Knowledge base"), ("clinic_admin.setup", "Clinics & doctors"),
                        ("management.users", "Users"), ("management.policy", "Policy"),
                        ("management.exceptions", "Exceptions"), ("management.reports", "Reports"),
                        ("admin_ops.ops_page", "Operations"), ("admin_ops.copilot_page", "AI copilot"),
                        ("ops.audit_log", "Audit log"), ("ops.notifications", "Notifications"),
                        ("account.profile", "Profile"), ("support.contact_page", "Contact admin")),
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
            # Argon2id cost (models/passwords.py): 3 passes over 64 MiB with 4 lanes by default.
            "PASSWORD_HASH_TIME_COST": int(_env("PASSWORD_HASH_TIME_COST", 3)),
            "PASSWORD_HASH_MEMORY_KIB": int(_env("PASSWORD_HASH_MEMORY_KIB", 65536)),
            "PASSWORD_HASH_PARALLELISM": int(_env("PASSWORD_HASH_PARALLELISM", 4)),
            # Rate limits (middleware/rate_limit.py), "requests/seconds"; over the limit = 429.
            "RATE_LIMIT_ENABLED": _env_bool("RATE_LIMIT_ENABLED", True),
            "RATE_LIMIT_AUTH": _env("RATE_LIMIT_AUTH", "20/60"),            # per IP address
            "RATE_LIMIT_ASSISTANT": _env("RATE_LIMIT_ASSISTANT", "30/60"),  # per user (or IP address)
            # Outgoing e-mail (adapters/messaging.py). Empty SMTP_HOST = dev outbox (log + in-memory, links shown).
            "SMTP_HOST": _env("SMTP_HOST"),
            "SMTP_PORT": int(_env("SMTP_PORT", 587)),
            "SMTP_USERNAME": _env("SMTP_USERNAME"),
            "SMTP_PASSWORD": _env("SMTP_PASSWORD"),
            "SMTP_FROM": _env("SMTP_FROM"),
            "SMTP_USE_TLS": _env_bool("SMTP_USE_TLS", True),
            # Outgoing SMS. Empty SMS_GATEWAY_URL = SMS go to the dev outbox too.
            "SMS_GATEWAY_URL": _env("SMS_GATEWAY_URL"),
            "SMS_GATEWAY_TOKEN": _env("SMS_GATEWAY_TOKEN"),
            "SMS_SENDER_ID": _env("SMS_SENDER_ID", "ClinicCare"),
            # Length of one bookable slot; the data dictionary has no column for it.
            "SLOT_MINUTES": int(_env("SLOT_MINUTES", 30)),
            # LLM: "groq", "openai", "gemini" or "none"; empty = first provider with a key. LLM_MODEL = primary's model.
            "LLM_PROVIDER": _env("LLM_PROVIDER"),
            "LLM_FALLBACK_PROVIDER": _env("LLM_FALLBACK_PROVIDER"),
            "LLM_MODEL": _env("LLM_MODEL"),
            "LLM_AUTO_FALLBACK": _env_bool("LLM_AUTO_FALLBACK", True),
            "GROQ_API_KEY": _env("GROQ_API_KEY"),
            "OPENAI_API_KEY": _env("OPENAI_API_KEY"),
            "OPENAI_MODEL": _env("OPENAI_MODEL"),
            "GEMINI_API_KEY": _env("GEMINI_API_KEY"),
            "GEMINI_MODEL": _env("GEMINI_MODEL", "gemini-3.8-flash"),
            "LLM_TIMEOUT_SECONDS": int(_env("LLM_TIMEOUT_SECONDS", 20)),
            "EMBEDDING_BACKEND": _env("EMBEDDING_BACKEND", "hash"),
            "EMBEDDING_MODEL": _env("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
            "RAG_TOP_K": int(_env("RAG_TOP_K", 5)),
            "RAG_MIN_SCORE": float(_env("RAG_MIN_SCORE", 0.14)),
            "RAG_MIN_SCORE_DENSE": float(_env("RAG_MIN_SCORE_DENSE", 0.55)),  # threshold of semantic strategies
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
            "SPEECH_TIMEOUT_SECONDS": int(_env("SPEECH_TIMEOUT_SECONDS", 20)),
            "TTS_VOICE_EN": _env("TTS_VOICE_EN", "en-US-AriaNeural"),  # not read by any engine (legacy edge-tts names)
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
        # tests never call a real LLM or speech service, even with keys in .env
        for key in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY", "ELEVENLABS_API_KEY"):
            values[key] = None
        values["LLM_PROVIDER"] = "none"
        values["EMBEDDING_BACKEND"] = "hash"
        # cheap Argon2id parameters keep hundreds of test users fast; still the same algorithm and format
        values["PASSWORD_HASH_TIME_COST"], values["PASSWORD_HASH_MEMORY_KIB"] = 1, 1024
        values["PASSWORD_HASH_PARALLELISM"] = 1
        return values


class ProductionConfig(Config):
    NAME = "production"
    DEBUG = False
    SHOW_DEMO_CREDENTIALS = False

    @classmethod
    def load(cls):
        if not os.environ.get("SECRET_KEY"):
            raise RuntimeError("SECRET_KEY must be set in production.")
        if not os.environ.get(cls.DATABASE_URL_ENV):
            raise RuntimeError(f"{cls.DATABASE_URL_ENV} must be set in production (no built-in default database).")
        values = super().load()
        # Secure cookies need HTTPS; SESSION_COOKIE_SECURE=false allows a plain-HTTP demo (e.g. docker on a LAN IP).
        values["SESSION_COOKIE_SECURE"] = _env_bool("SESSION_COOKIE_SECURE", True)
        values["SHOW_DEMO_CREDENTIALS"] = _env_bool("SHOW_DEMO_CREDENTIALS", False)
        return values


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
        check_rate_limit(app)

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
            "ui_lang": current_language(),
            "ui_dir": text_direction(),
            "t": translate,
            "system_status": lambda: system_status(app),
            "welcome": lambda: _welcome(app),
        }


def _register_error_handlers(app):
    @app.errorhandler(DomainException)
    def _domain_error(error):
        if isinstance(error, TooManyRequestsException):
            return _too_many_requests(error)
        if _wants_json():
            return _error_json(error.status_code, error.error_code, error.message, error.details)
        if isinstance(error, UnauthenticatedException) and "auth.login" in app.view_functions:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("auth.login", next=request.path))
        flash(f"{error.message} ({error.status_code})", "error")
        return redirect(_safe_back_url())

    def _too_many_requests(error):
        if _wants_json():
            response = _error_json(429, error.error_code, error.message, error.details)
        else:
            response = make_response(render_template("error.html", request_id=get_request_id(),
                                                     message=error.message, status=429), 429)
        response.headers["Retry-After"] = str(error.retry_after)
        return response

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
    """Bonus 1A: one Blueprint per domain module, grouped in packages (controllers/auth, patient, doctor, ...)."""
    from .controllers import discover_blueprints

    packages = app.extensions.setdefault("blueprint_packages", {})
    for package, blueprint in discover_blueprints():
        if blueprint.name not in app.blueprints:
            app.register_blueprint(blueprint)
        packages[blueprint.name] = package


def blueprint_table(app):
    """[(package, blueprint, url_prefix, route count)] of every registered controller Blueprint."""
    counts = {}
    for rule in app.url_map.iter_rules():
        owner = rule.endpoint.rpartition(".")[0]
        if owner:
            counts[owner] = counts.get(owner, 0) + 1
    packages = app.extensions.get("blueprint_packages", {})
    rows = [(package, name, app.blueprints[name].url_prefix or "/", counts.get(name, 0))
            for name, package in packages.items()]
    return sorted(rows)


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
        "embedding": _embedding_label(app.config, EMBEDDING_DIMENSIONS),
        "ai_chain": " → ".join([names.get(p, p) for p in providers] + ["Extractive"]),
        "stt_chain": " → ".join([names.get(p, p) for p in (stt.providers if stt else [])] + ["Browser"]),
        "tts_chain": " → ".join([names.get(p, p) for p in (tts.providers if tts else [])] + ["Browser"]),
    }


def _embedding_label(config, dimensions):
    from .adapters.embedding import build_embedder

    embedder = build_embedder(config)
    return f"{embedder.model} ({dimensions})" if embedder.semantic else f"Hash-{dimensions}"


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
        return jsonify({"status": "ok", "config": app.config["CONFIG_NAME"]})

def _register_cli(app):
    @app.cli.command("blueprints")
    def blueprints_command():
        """List the controller Blueprints by domain package, with their URL prefix and number of routes."""
        for package, name, prefix, routes in blueprint_table(app):
            click.echo(f"{package:<11} {name:<22} {prefix:<26} {routes:>3} routes")

    @app.cli.group("jobs")
    def jobs_group():
        """Background jobs (UC-37..41): notification dispatch, reminders, slot generation, expiry, retention."""

    @jobs_group.command("run")
    @click.argument("names", nargs=-1)
    def run_command(names):
        """Run the named jobs, or all of them: dispatch reminders expiry slots retention."""
        from .services.jobs import run_jobs

        for name, result in run_jobs(app.extensions["database"], app.config, list(names) or None).items():
            click.echo(f"{name}: {result}")


def create_app(config_name=None, overrides=None):
    load_environment()
    ensure_trusted_certificates()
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
    passwords.configure(app.config["PASSWORD_HASH_TIME_COST"], app.config["PASSWORD_HASH_MEMORY_KIB"],
                        app.config["PASSWORD_HASH_PARALLELISM"])
    for key_name, problem in provider_health.key_report(app.config).items():  # names only, never values
        logger.warning("config_key_unusable name=%s problem=%s (provider skipped; fallback used)", key_name, problem)
    app.extensions["rate_limiter"] = FixedWindowRateLimiter()
    database = Database().init_app(app)
    if database.is_sqlite:
        database.create_tables()  # PostgreSQL tables come from deployment/schema.sql
    _register_request_hooks(app)
    _register_error_handlers(app)
    _register_core_routes(app)
    _register_controller_blueprints(app)
    _register_cli(app)
    return app
