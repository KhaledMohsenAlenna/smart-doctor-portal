import secrets
from functools import wraps

from flask import current_app, g, request, session

from ..models.actor import Actor
from ..models.enums import Role
from ..models.exceptions import ForbiddenException, UnauthenticatedException
from ..services.account_service import SessionService
from ..services.auth_service import AuthService

SESSION_ACTOR_ID = "actor_id"
SESSION_ROLE = "role"
SESSION_CLINIC_ID = "clinic_id"
SESSION_CSRF = "csrf_token"
SESSION_ID = "sid"  # random id of the server-side session row (services/account_service.SessionService)
CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "X-Requested-With"
CSRF_HEADER_VALUE = "fetch"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def store_actor_in_session(user_id, role, clinic_id, display_name=None, session_id=None):
    language = session.get("ui_lang")  # the chosen UI language survives the new login session
    session.clear()
    if language:
        session["ui_lang"] = language
    session.permanent = True
    session["display_name"] = display_name
    session[SESSION_ACTOR_ID] = int(user_id)
    session[SESSION_ROLE] = role.value if isinstance(role, Role) else str(role)
    session[SESSION_CLINIC_ID] = int(clinic_id) if clinic_id is not None else None
    session[SESSION_ID] = session_id


def clear_actor_from_session():
    session.clear()


def update_session_clinic(clinic_id):
    session[SESSION_CLINIC_ID] = int(clinic_id)
    g.pop("actor", None)


def current_actor():
    cached = getattr(g, "actor", None)
    if cached is not None:
        return cached
    actor_id = session.get(SESSION_ACTOR_ID)
    role = session.get(SESSION_ROLE)
    if actor_id is None or role is None:
        return None
    try:
        actor = Actor.of(actor_id, role, session.get(SESSION_CLINIC_ID))
    except (TypeError, ValueError):
        session.clear()
        return None
    database = current_app.extensions["database"]
    auth = AuthService(database, current_app.config)
    if not SessionService(database, current_app.config).validate(session.get(SESSION_ID), actor.user_id) \
            or not auth.is_session_user_valid(actor.user_id, actor.role):
        session.clear()  # logged out elsewhere, password reset, idle too long, or account disabled
        return None
    g.actor = actor
    return actor


def require_actor():
    actor = current_actor()
    if actor is None:
        raise UnauthenticatedException()
    return actor


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        require_actor()
        return view(*args, **kwargs)

    return wrapper


def role_required(*roles):
    allowed = {role if isinstance(role, Role) else Role(role) for role in roles}

    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if require_actor().role not in allowed:
                raise ForbiddenException("Your role is not allowed to use this endpoint.")
            return view(*args, **kwargs)

        return wrapper

    return decorator


def csrf_token():
    token = session.get(SESSION_CSRF)
    if not token:
        token = secrets.token_urlsafe(32)
        session[SESSION_CSRF] = token
    return token


def verify_csrf():
    if request.method in SAFE_METHODS:
        return
    if request.path.startswith("/webhooks/"):
        return  # provider webhooks carry no cookie; their HMAC signature is verified in webhook_controller
    if request.path.startswith("/api/"):
        if request.headers.get(CSRF_HEADER, "").lower() != CSRF_HEADER_VALUE:
            raise ForbiddenException("Missing anti-CSRF request header.")
        return
    submitted = request.form.get(CSRF_FORM_FIELD, "")
    expected = session.get(SESSION_CSRF, "")
    if not expected or not secrets.compare_digest(submitted, expected):
        raise ForbiddenException("The form expired. Reload the page and try again.")
