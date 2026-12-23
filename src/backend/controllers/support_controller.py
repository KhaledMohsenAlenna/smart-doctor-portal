"""SupportController: the Contact-admin page for every signed-in role, and /api/v1/support.

GET  /support/contact            form + the user's own requests and staff replies
POST /support/contact            create a ticket (CSRF form token), then redirect (PRG)
GET  /api/v1/support/tickets     the user's own requests
POST /api/v1/support/tickets     JSON {"category", "subject", "message"} -> 201

Tickets land in the admin AI operations copilot's support queue; replies go through its confirmation gate.
Roles: patient, doctor and clinic admin. Anonymous users are sent to sign in (401 on the API).
"""
from ..middleware import rate_limit
from ..middleware.rate_limit import rate_limited
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ..middleware.auth import require_actor, role_required
from ..models import Role
from ..models.exceptions import ValidationException
from ..services.support_ticket_service import (CATEGORIES, MAX_MESSAGE_CHARS, MAX_SUBJECT_CHARS,
                                               SupportTicketService)
from .phase5_support import register_status_pages
from .responses import database, json_body, json_ok

ROLES = (Role.PATIENT, Role.DOCTOR, Role.CLINIC_ADMIN, Role.SUPPORT)

support_bp = Blueprint("support", __name__)
support_api_bp = Blueprint("support_api", __name__, url_prefix="/api/v1/support")
register_status_pages(support_bp)


def _service():
    return SupportTicketService(database(), current_app.config)


def _page(form=None, errors=None, status=200):
    actor = require_actor()
    return render_template("support_contact.html", categories=CATEGORIES, tickets=_service().my_tickets(actor),
                           form=form or {}, errors=errors or {}, max_subject=MAX_SUBJECT_CHARS,
                           max_message=MAX_MESSAGE_CHARS), status


@support_bp.get("/support/contact")
@role_required(*ROLES)
def contact_page():
    return _page()


@support_bp.post("/support/contact")
@rate_limited(rate_limit.SUPPORT_TICKET_USER)
@role_required(*ROLES)
def contact_submit():
    form = {name: request.form.get(name, "") for name in ("category", "subject", "message")}
    try:
        ticket = _service().create_ticket(require_actor(), **form)
    except ValidationException as error:  # show the form again with what was typed
        return _page(form, error.details or {"message": error.message}, 422)
    flash(f"Request #{ticket['ticket_id']} was sent to the clinic admins. Their reply will appear on this page.",
          "success")
    return redirect(url_for("support.contact_page"))


@support_api_bp.get("/tickets")
@role_required(*ROLES)
def api_tickets():
    return json_ok(_service().my_tickets(require_actor()))


@support_api_bp.post("/tickets")
@rate_limited(rate_limit.SUPPORT_TICKET_USER)
@role_required(*ROLES)
def api_create_ticket():
    body = json_body()
    ticket = _service().create_ticket(require_actor(), body.get("category"), body.get("subject"), body.get("message"))
    return json_ok(ticket, 201)
