"""Helpers shared by the Phase 5 controllers: the confirmation gate and real 403/404 pages.

Phase 4 pages turn domain errors into a flash message and a redirect. The Phase 5 blueprints
answer cross-role and cross-user access with a real 403 (and 404 for missing records) instead.
"""
from flask import current_app, flash, redirect, render_template, request

from ..middleware.auth import require_actor
from ..models.exceptions import ForbiddenException, NotFoundException
from ..services.confirmation import ConfirmationGate

CONFIRM_FIELD = "confirm_token"


def register_status_pages(blueprint):
    @blueprint.errorhandler(ForbiddenException)
    @blueprint.errorhandler(NotFoundException)
    def _status_page(error):
        return render_template("ops_error.html", status=error.status_code, message=error.message), error.status_code


def gate():
    return ConfirmationGate(current_app.config["SECRET_KEY"])


def confirm_then_apply(action, target, preview, apply, submit_url, back_url, success, payload=None, reply_field=None,
                       password_field=None):
    """Step 1 (no confirm_token in the form): render the preview with a signed token, write nothing.
    Step 2: verify the token for this user, action and target, then apply(payload) and redirect.

    preview: callable returning {"title", "summary", "warnings"[, "draft_text", "draft_sources"]}.
    apply:   callable(payload) doing the write; payload comes from the signed token, never the form.
    reply_field: name of an editable text field shown at step 1 and read at step 2 (support replies).
    password_field: name of a password input shown at step 1 and read from the form at step 2 only. Secrets are
                    never put in the signed token (which is readable in the page) and never echoed back.
    """
    actor = require_actor()
    token = request.form.get(CONFIRM_FIELD)
    if not token:
        details = preview()
        return render_template("confirm_action.html", preview=details, submit_url=submit_url, back_url=back_url,
                               token=gate().issue(actor, action, target, payload), reply_field=reply_field,
                               password_field=password_field)
    database = current_app.extensions["database"]
    with database.transaction():  # the nonce is stored with the write, or not at all
        apply(gate().verify_once(token, actor, action, target, database))
    flash(success, "success")
    return redirect(back_url)
