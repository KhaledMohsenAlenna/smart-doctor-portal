"""Helpers shared by the controllers: JSON success body, request body, service access."""
from flask import current_app, g, jsonify, request

from ...models.exceptions import BadRequestException


def json_ok(data, status=200):
    """Success body for /api/ endpoints: {"data": ..., "request_id": ...}.
    Errors use {"error": {...}} from the error handlers in app.py."""
    response = jsonify({"data": data, "request_id": getattr(g, "request_id", None)})
    response.status_code = status
    return response


def json_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequestException("The request body must be a JSON object.")
    return data


def database():
    return current_app.extensions["database"]
