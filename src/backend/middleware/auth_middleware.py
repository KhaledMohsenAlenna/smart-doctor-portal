"""Authentication, role checks, CSRF and request ids (design: middleware layer).

Integration (one call in create_app):
    from src.backend.middleware import init_auth_middleware
    init_auth_middleware(app)           # after db.init_app(app)

Then protect any route of the system with:
    @login_required
    @roles_required("DOCTOR")
"""
import uuid
from functools import wraps

from flask import current_app, g, request

from src.backend.exceptions import ForbiddenException, UnauthenticatedException
from src.backend.services import crypto
from src.backend.services.auth_service import AuthService

SESSION_COOKIE = "session_token"
CSRF_COOKIE = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

DEFAULTS = {
    "SESSION_TTL_HOURS": 8,
    "MAX_FAILED_LOGINS": 5,
    "LOCK_MINUTES": 15,
    "BCRYPT_ROUNDS": 12,
    "VERIFY_TOKEN_TTL_HOURS": 24,
    "COOKIE_SECURE": False,   # set True behind HTTPS in production
}


def get_auth_service() -> AuthService:
    return current_app.extensions["auth_service"]


def csrf_exempt(view):
    """Pre-login endpoints (register, login) have no session to protect."""
    view._csrf_exempt = True
    return view


def current_user():
    return getattr(g, "current_user", None)


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            raise UnauthenticatedException("Login required.")
        return view(*args, **kwargs)
    return wrapper


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                raise UnauthenticatedException("Login required.")
            if user.role not in roles:
                raise ForbiddenException("You are not allowed to do this.")
            return view(*args, **kwargs)
        return wrapper
    return decorator


def init_auth_middleware(app, notifier=None):
    for key, value in DEFAULTS.items():
        app.config.setdefault(key, value)
    settings = {k: app.config[k] for k in DEFAULTS}
    app.extensions["auth_service"] = AuthService(settings, notifier=notifier)

    @app.before_request
    def _request_id_and_session():
        g.request_id = uuid.uuid4().hex[:16]
        g.current_user = None
        g.auth_session = None
        raw = request.cookies.get(SESSION_COOKIE)
        resolved = get_auth_service().resolve_session(raw)
        if resolved:
            g.current_user, g.auth_session = resolved
            g.session_token = raw

        # CSRF: only for authenticated, state-changing requests
        if g.current_user and request.method not in SAFE_METHODS:
            view = current_app.view_functions.get(request.endpoint)
            if not getattr(view, "_csrf_exempt", False):
                expected = crypto.csrf_token_for(raw, current_app.config["SECRET_KEY"])
                sent = request.headers.get(CSRF_HEADER, "")
                if not sent or not crypto.safe_equal(sent, expected):
                    raise ForbiddenException("Invalid CSRF token.", code="CSRF_FAILED")

    @app.after_request
    def _add_request_id_header(response):
        rid = getattr(g, "request_id", None)
        if rid:
            response.headers["X-Request-ID"] = rid
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cache-Control", "no-store")
        return response
