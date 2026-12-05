"""Unified JSON error shape: {"error": {"code", "message", "request_id"}}.
No stack traces ever reach the client (design Appendix G)."""
import logging

from flask import g, jsonify
from werkzeug.exceptions import HTTPException

from src.backend.exceptions import DomainError

log = logging.getLogger(__name__)

_HTTP_CODES = {400: "BAD_REQUEST", 401: "UNAUTHENTICATED", 403: "FORBIDDEN",
               404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 409: "CONFLICT",
               422: "VALIDATION_ERROR", 429: "TOO_MANY_REQUESTS"}


def _body(code, message, status, details=None):
    err = {"code": code, "message": message,
           "request_id": getattr(g, "request_id", None)}
    if details:
        err["details"] = details
    return jsonify({"error": err}), status


def register_error_handlers(app):
    @app.errorhandler(DomainError)
    def _domain(exc):
        return _body(exc.code, exc.message, exc.status, getattr(exc, "details", None))

    @app.errorhandler(HTTPException)
    def _http(exc):
        status = exc.code or 500
        return _body(_HTTP_CODES.get(status, "HTTP_ERROR"), exc.description, status)

    @app.errorhandler(Exception)
    def _unexpected(exc):
        log.exception("unhandled error (request_id=%s)", getattr(g, "request_id", None))
        return _body("INTERNAL_ERROR", "Unexpected error.", 500)
