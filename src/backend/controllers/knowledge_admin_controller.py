from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from ..middleware.auth import require_actor, role_required
from ..models.enums import Role
from ..models.exceptions import BadRequestException, DomainException, ValidationException
from ..services.knowledge_admin_copilot_service import KnowledgeAdminCopilotService
from ..services.knowledge_governance_service import KnowledgeGovernanceService
from ..services.support_service import SupportService

knowledge_admin_bp = Blueprint("knowledge_admin", __name__)

GOVERNANCE_KEY = "knowledge_governance_service"
COPILOT_KEY = "knowledge_admin_copilot_service"
SUPPORT_KEY = "support_service"
PROPOSAL_KEY = "copilot_proposal"
HISTORY_KEY = "copilot_history"
HISTORY_LIMIT = 8
STATUS_TITLES = {403: "Access denied", 404: "Not found", 409: "Conflict", 422: "Validation error",
                 503: "Service unavailable"}


def _request_id():
    return g.get("request_id", "no-request-id")


def governance_service():
    if GOVERNANCE_KEY not in current_app.extensions:
        current_app.extensions[GOVERNANCE_KEY] = KnowledgeGovernanceService.build(
            current_app.extensions["database"], current_app.config, _request_id
        )
    return current_app.extensions[GOVERNANCE_KEY]


def copilot_service():
    if COPILOT_KEY not in current_app.extensions:
        current_app.extensions[COPILOT_KEY] = KnowledgeAdminCopilotService.build(
            current_app.extensions["database"], current_app.config, _request_id, governance_service()
        )
    return current_app.extensions[COPILOT_KEY]


def support_service():
    if SUPPORT_KEY not in current_app.extensions:
        current_app.extensions[SUPPORT_KEY] = SupportService.build(
            current_app.extensions["database"], request_id_provider=lambda: g.get("request_id", "no-request-id")
        )
    return current_app.extensions[SUPPORT_KEY]


def _flash_error(error, draft_status_message=None):
    if error.status_code == 503 and error.error_code == "INDEX_UNAVAILABLE":
        error.message = draft_status_message or (
            "The knowledge index is unavailable. Nothing was changed and the document keeps its status."
        )
    flash(f"{STATUS_TITLES.get(error.status_code, 'Error')} ({error.status_code}): {error.message}", "error")


def _back():
    return redirect(url_for("knowledge_admin.admin_page"))


def _copilot_back():
    return redirect(url_for("knowledge_admin.copilot_page") + "#latest")


def _support_back():
    status = "RESOLVED" if request.form.get("status") == "RESOLVED" else "OPEN"
    return redirect(url_for("knowledge_admin.support_page", status=status))


def _append_history(role, text):
    history = list(session.get(HISTORY_KEY, []))
    history.append({"role": role, "text": text})
    session[HISTORY_KEY] = history[-HISTORY_LIMIT:]


def _render(form=None, errors=None, editing=None, status=200):
    actor = require_actor()
    documents = governance_service().list_documents(actor)
    return render_template(
        "knowledge_admin.html",
        documents=documents,
        published_count=sum(1 for document in documents if document.is_published and not document.is_expired),
        draft_count=sum(1 for document in documents if not document.is_published),
        expired_count=sum(1 for document in documents if document.is_expired),
        support_open_count=len(support_service().open_threads(actor)),
        form=form or {},
        errors=errors or {},
        editing=editing,
    ), status


def _render_copilot(one_time_token=None, status=200):
    actor = require_actor()
    service = copilot_service()
    snapshot = service.snapshot(actor)
    return render_template(
        "admin_copilot.html",
        doctors=snapshot["doctors"],
        appointment_counts=snapshot["appointments_by_status"],
        documents=snapshot["documents"],
        support_threads=snapshot["support_threads"],
        copilot_history=session.get(HISTORY_KEY, []),
        proposal=session.get(PROPOSAL_KEY),
        copilot_mode=service.llm_mode,
        one_time_token=one_time_token,
    ), status


@knowledge_admin_bp.get("/admin/copilot")
@role_required(Role.CLINIC_ADMIN)
def copilot_page():
    return _render_copilot()


@knowledge_admin_bp.get("/admin/support")
@role_required(Role.CLINIC_ADMIN)
def support_page():
    actor = require_actor()
    status = "RESOLVED" if request.args.get("status", "OPEN").upper() == "RESOLVED" else "OPEN"
    open_threads = support_service().open_threads(actor)
    threads = open_threads if status == "OPEN" else copilot_service().support_threads(actor, "RESOLVED")
    return render_template(
        "admin_support.html",
        threads=threads,
        status=status,
        open_count=len(open_threads),
    )


@knowledge_admin_bp.get("/admin/knowledge")
@role_required(Role.CLINIC_ADMIN)
def admin_page():
    edit_id = request.args.get("edit", "")
    if edit_id.isdigit():
        try:
            view, content = governance_service().get_document(require_actor(), int(edit_id))
            if view.is_published:
                flash("Unpublish this document before editing it.", "error")
                return _back()
            form = {"title": view.title, "content": content,
                    "expires_at": view.expires_at.strftime("%Y-%m-%d") if view.expires_at else ""}
            return _render(form=form, editing=view)
        except DomainException as error:
            _flash_error(error)
            return _back()
    return _render()


@knowledge_admin_bp.post("/admin/knowledge")
@role_required(Role.CLINIC_ADMIN)
def upload_form():
    form = {key: request.form.get(key, "") for key in ("title", "content", "expires_at")}
    try:
        document = governance_service().ingest_document(require_actor(), form)
    except ValidationException as error:
        _flash_error(error)
        return _render(form=form, errors=error.details, status=422)
    except DomainException as error:
        _flash_error(error)
        return _back()
    flash(f"Draft saved: {document.label} is ready to publish.", "success")
    return _back()


@knowledge_admin_bp.post("/admin/knowledge/<int:document_id>/edit")
@role_required(Role.CLINIC_ADMIN)
def edit_form(document_id):
    form = {key: request.form.get(key, "") for key in ("title", "content", "expires_at")}
    try:
        document = governance_service().update_draft(require_actor(), document_id, form)
    except DomainException as error:
        _flash_error(error)
        return redirect(url_for("knowledge_admin.admin_page", edit=document_id))
    flash(f"Draft updated: {document.label}.", "success")
    return _back()


@knowledge_admin_bp.post("/admin/knowledge/<int:document_id>/publish")
@role_required(Role.CLINIC_ADMIN)
def publish_form(document_id):
    try:
        document = governance_service().publish_document(require_actor(), document_id)
        flash(f"Published: {document.label} is now indexed and used by the assistant.", "success")
    except DomainException as error:
        _flash_error(
            error,
            "The knowledge index is unavailable. Nothing was changed; this document is still a DRAFT.",
        )
    return _back()


@knowledge_admin_bp.post("/admin/knowledge/<int:document_id>/unpublish")
@role_required(Role.CLINIC_ADMIN)
def unpublish_form(document_id):
    try:
        document = governance_service().unpublish(require_actor(), document_id)
        flash(f"Unpublished: {document.label} is back to DRAFT and no longer used.", "success")
    except DomainException as error:
        _flash_error(error)
    return _back()


@knowledge_admin_bp.post("/admin/doctors/<int:doctor_id>/active")
@role_required(Role.CLINIC_ADMIN)
def toggle_doctor(doctor_id):
    active = request.form.get("active") == "true"
    try:
        doctor = copilot_service().set_doctor_active(require_actor(), doctor_id, active)
        flash(f"{doctor.full_name} is now {'active' if doctor.is_active else 'inactive'}.", "success")
    except DomainException as error:
        _flash_error(error)
    return redirect(url_for("knowledge_admin.copilot_page") + "#care-team")


@knowledge_admin_bp.post("/admin/copilot/ask")
@role_required(Role.CLINIC_ADMIN)
def copilot_ask():
    text = request.form.get("text", "")
    try:
        reply = copilot_service().ask(require_actor(), text, session.get(HISTORY_KEY, []))
    except DomainException as error:
        _flash_error(error)
        return _copilot_back()
    _append_history("admin", " ".join(text.split()))
    _append_history("copilot", reply.reply)
    if reply.proposal is not None:
        session[PROPOSAL_KEY] = reply.proposal.to_dict()
    else:
        session.pop(PROPOSAL_KEY, None)
    return _copilot_back()


@knowledge_admin_bp.post("/admin/copilot/confirm")
@role_required(Role.CLINIC_ADMIN)
def copilot_confirm():
    proposal = session.pop(PROPOSAL_KEY, None)
    if proposal is None:
        flash("There is no pending copilot action.", "error")
        return _copilot_back()
    try:
        result = copilot_service().execute(require_actor(), proposal)
        if isinstance(result, dict) and result.get("one_time_token"):
            _append_history("copilot", result.get("message", "Doctor account created."))
            flash("Doctor account created. Copy the one-time setup token now; it will not be shown again.", "success")
            response, status = _render_copilot(one_time_token=result["one_time_token"])
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            return response, status
        _append_history("copilot", f"Executed: {result}")
        flash(f"Copilot action executed and audited: {result}", "success")
    except DomainException as error:
        _flash_error(error)
    return _copilot_back()


@knowledge_admin_bp.post("/admin/copilot/discard")
@role_required(Role.CLINIC_ADMIN)
def copilot_discard():
    session.pop(PROPOSAL_KEY, None)
    _append_history("copilot", "Proposal discarded. Nothing was changed.")
    return _copilot_back()


@knowledge_admin_bp.post("/admin/support/<int:thread_id>/reply")
@role_required(Role.CLINIC_ADMIN)
def support_reply(thread_id):
    try:
        support_service().reply_as_admin(require_actor(), thread_id, request.form.get("body", ""))
        flash("Reply sent to the patient.", "success")
    except DomainException as error:
        _flash_error(error)
    return _support_back()


@knowledge_admin_bp.post("/admin/support/<int:thread_id>/resolve")
@role_required(Role.CLINIC_ADMIN)
def support_resolve(thread_id):
    try:
        support_service().resolve(require_actor(), thread_id)
        flash("Support thread marked resolved.", "success")
    except DomainException as error:
        _flash_error(error)
    return _support_back()


@knowledge_admin_bp.get("/api/v1/admin/knowledge")
@role_required(Role.CLINIC_ADMIN)
def list_documents_api():
    return jsonify({"documents": [document.to_dict() for document in governance_service().list_documents(require_actor())]})


@knowledge_admin_bp.post("/api/v1/admin/knowledge")
@role_required(Role.CLINIC_ADMIN)
def upload_document_api():
    data = request.get_json(silent=True)
    document = governance_service().ingest_document(require_actor(), data if isinstance(data, dict) else {})
    return jsonify({"document": document.to_dict()}), 201


@knowledge_admin_bp.put("/api/v1/admin/knowledge/<int:document_id>")
@role_required(Role.CLINIC_ADMIN)
def update_document_api(document_id):
    data = request.get_json(silent=True)
    document = governance_service().update_draft(require_actor(), document_id, data if isinstance(data, dict) else {})
    return jsonify({"document": document.to_dict()})


@knowledge_admin_bp.post("/admin/knowledge/reindex")
@role_required(Role.CLINIC_ADMIN)
def reindex_form():
    try:
        count = governance_service().reindex_published(require_actor(), force=True)
        flash(f"Re-indexed {count} published document(s) with the active embedding backend.", "success")
    except DomainException as error:
        _flash_error(error, "The knowledge index is unavailable. Nothing was changed.")
    return _back()


@knowledge_admin_bp.post("/api/v1/admin/knowledge/reindex")
@role_required(Role.CLINIC_ADMIN)
def reindex_api():
    return jsonify({"reindexed": governance_service().reindex_published(require_actor(), force=True)})


@knowledge_admin_bp.post("/api/v1/admin/knowledge/<int:document_id>/publish")
@role_required(Role.CLINIC_ADMIN)
def publish_document_api(document_id):
    return jsonify({"document": governance_service().publish_document(require_actor(), document_id).to_dict()})


@knowledge_admin_bp.post("/api/v1/admin/knowledge/<int:document_id>/unpublish")
@role_required(Role.CLINIC_ADMIN)
def unpublish_document_api(document_id):
    return jsonify({"document": governance_service().unpublish(require_actor(), document_id).to_dict()})


@knowledge_admin_bp.post("/api/v1/admin/copilot")
@role_required(Role.CLINIC_ADMIN)
def copilot_ask_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequestException("Send a JSON object with a 'text' field.")
    reply = copilot_service().ask(require_actor(), data.get("text"))
    return jsonify({"reply": reply.reply, "mode": reply.mode,
                    "proposal": reply.proposal.to_dict() if reply.proposal else None})


@knowledge_admin_bp.post("/api/v1/admin/copilot/execute")
@role_required(Role.CLINIC_ADMIN)
def copilot_execute_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("proposal"), dict):
        raise BadRequestException("Send the proposal returned by /api/v1/admin/copilot.")
    return jsonify({"result": copilot_service().execute(require_actor(), data["proposal"])})
