"""AuthController (thin): validates request shape, calls AuthService, maps result."""
from flask import Blueprint, current_app, g, jsonify, request

from src.backend.exceptions import BadRequestException
from src.backend.middleware import (CSRF_COOKIE, SESSION_COOKIE, csrf_exempt,
                                    get_auth_service, login_required)
from src.backend.services import crypto

auth_bp = Blueprint("auth", __name__, url_prefix="/api/v1/auth")


def _json_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequestException("A JSON object body is required.")
    return data


class AuthController:
    def register(self):
        # only whitelisted fields are forwarded: a client can never set `role`
        data = _json_body()
        dto = {k: data.get(k) for k in
               ("email", "password", "full_name", "phone", "date_of_birth")}
        user = get_auth_service().register(dto)
        return jsonify({"user": user}), 201

    def login(self):
        data = _json_body()
        user, raw_token = get_auth_service().authenticate(
            data.get("email"), data.get("password"))
        resp = jsonify({"user": user})
        self._set_cookies(resp, raw_token)
        return resp, 200

    def logout(self):
        get_auth_service().logout(g.auth_session.session_id)
        resp = jsonify({"message": "Logged out."})
        resp.delete_cookie(SESSION_COOKIE)
        resp.delete_cookie(CSRF_COOKIE)
        return resp, 200

    def me(self):
        return jsonify({"user": get_auth_service().describe_user(g.current_user)}), 200

    @staticmethod
    def _set_cookies(resp, raw_token):
        cfg = current_app.config
        max_age = int(cfg["SESSION_TTL_HOURS"]) * 3600
        resp.set_cookie(SESSION_COOKIE, raw_token, max_age=max_age, httponly=True,
                        secure=cfg["COOKIE_SECURE"], samesite="Lax", path="/")
        # readable by JS on purpose: the front-end echoes it in X-CSRF-Token
        resp.set_cookie(CSRF_COOKIE, crypto.csrf_token_for(raw_token, cfg["SECRET_KEY"]),
                        max_age=max_age, httponly=False,
                        secure=cfg["COOKIE_SECURE"], samesite="Lax", path="/")


_c = AuthController()


@auth_bp.post("/register")
@csrf_exempt
def register():
    return _c.register()


@auth_bp.post("/login")
@csrf_exempt
def login():
    return _c.login()


@auth_bp.post("/logout")
@login_required
def logout():
    return _c.logout()


@auth_bp.get("/me")
@login_required
def me():
    return _c.me()
