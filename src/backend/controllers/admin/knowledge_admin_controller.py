"""KnowledgeAdminController: S6 knowledge base of the clinic (UC-31, UC-32) and /api/v1/knowledge."""
from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for

from ...middleware.auth import require_actor, role_required
from ...models import Role
from ...services.assistant_service import AssistantService
from ..patient.chat_controller import mode_label
from ...services.knowledge_governance_service import KnowledgeGovernanceService
from ..common.responses import database, json_body, json_ok

knowledge_admin_bp = Blueprint("knowledge_admin", __name__, url_prefix="/admin/knowledge")
knowledge_api_bp = Blueprint("knowledge_api", __name__, url_prefix="/api/v1/knowledge")

FORM_FIELDS = ("title", "content", "expires_on")


def _service():
    return KnowledgeGovernanceService(database(), current_app.config)


def _form():
    return {field: request.form.get(field, "") for field in FORM_FIELDS}


# ---------- pages (View: knowledge_admin.html) ----------
@knowledge_admin_bp.get("")
@role_required(Role.CLINIC_ADMIN)
def admin_page():
    service, actor = _service(), require_actor()
    documents = service.list_documents(actor)
    editing = request.args.get("edit", type=int)
    counts = {state: sum(1 for d in documents if d["status"] == state) for state in ("PUBLISHED", "DRAFT", "EXPIRED")}
    return render_template("knowledge_admin.html", documents=documents, counts=counts,
                           editing=service.get_document(actor, editing) if editing else None)


@knowledge_admin_bp.post("")
@role_required(Role.CLINIC_ADMIN)
def create_document():
    document = _service().ingest_document(require_actor(), _form())
    flash(f"Draft '{document.title}' saved. Publish it to let the assistant use it.", "success")
    return redirect(url_for("knowledge_admin.admin_page"))


@knowledge_admin_bp.post("/<int:document_id>")
@role_required(Role.CLINIC_ADMIN)
def update_document(document_id):
    document = _service().update_draft(require_actor(), document_id, _form())
    flash(f"Draft '{document.title}' updated (version {document.version}).", "success")
    return redirect(url_for("knowledge_admin.admin_page"))


@knowledge_admin_bp.post("/<int:document_id>/publish")
@role_required(Role.CLINIC_ADMIN)
def publish(document_id):
    document = _service().publish_document(require_actor(), document_id)
    flash(f"'{document.title}' is published. The assistant can now answer from it.", "success")
    return redirect(url_for("knowledge_admin.admin_page"))


@knowledge_admin_bp.post("/<int:document_id>/unpublish")
@role_required(Role.CLINIC_ADMIN)
def unpublish(document_id):
    document = _service().unpublish_document(require_actor(), document_id)
    flash(f"'{document.title}' moved back to draft. The assistant no longer uses it.", "success")
    return redirect(url_for("knowledge_admin.admin_page"))


@knowledge_admin_bp.post("/<int:document_id>/delete")
@role_required(Role.CLINIC_ADMIN)
def delete(document_id):
    _service().delete_draft(require_actor(), document_id)
    flash("Draft deleted.", "success")
    return redirect(url_for("knowledge_admin.admin_page"))


@knowledge_admin_bp.post("/preview")
@role_required(Role.CLINIC_ADMIN)
def preview():
    actor = require_actor()
    question = request.form.get("question", "")
    result = AssistantService(database(), current_app.config).preview(actor, question)
    result["mode_label"] = mode_label(result.get("mode"))
    if result.get("kind") == "admin_action":  # the admin testing the assistant gets the real workflow links
        result["admin_links"] = [{"label": "Clinics & doctors", "url": url_for("clinic_admin.setup")},
                                 {"label": "Operations", "url": url_for("admin_ops.ops_page")}]
    service = _service()
    documents = service.list_documents(actor)
    counts = {state: sum(1 for d in documents if d["status"] == state) for state in ("PUBLISHED", "DRAFT", "EXPIRED")}
    return render_template("knowledge_admin.html", documents=documents, counts=counts, editing=None,
                           preview=result, question=question)


# ---------- JSON API ----------
@knowledge_api_bp.get("/documents")
@role_required(Role.CLINIC_ADMIN)
def api_list():
    return json_ok(_service().list_documents(require_actor()))


@knowledge_api_bp.post("/documents")
@role_required(Role.CLINIC_ADMIN)
def api_create():
    service = _service()
    document = service.ingest_document(require_actor(), json_body())
    return json_ok(service.document_view(document), 201)


@knowledge_api_bp.get("/documents/<int:document_id>")
@role_required(Role.CLINIC_ADMIN)
def api_get(document_id):
    return json_ok(_service().get_document(require_actor(), document_id))


@knowledge_api_bp.put("/documents/<int:document_id>")
@role_required(Role.CLINIC_ADMIN)
def api_update(document_id):
    service = _service()
    return json_ok(service.document_view(service.update_draft(require_actor(), document_id, json_body())))


@knowledge_api_bp.delete("/documents/<int:document_id>")
@role_required(Role.CLINIC_ADMIN)
def api_delete(document_id):
    _service().delete_draft(require_actor(), document_id)
    return json_ok({"deleted": document_id})


@knowledge_api_bp.post("/documents/<int:document_id>/publish")
@role_required(Role.CLINIC_ADMIN)
def api_publish(document_id):
    service = _service()
    return json_ok(service.document_view(service.publish_document(require_actor(), document_id)))


@knowledge_api_bp.post("/documents/<int:document_id>/unpublish")
@role_required(Role.CLINIC_ADMIN)
def api_unpublish(document_id):
    service = _service()
    return json_ok(service.document_view(service.unpublish_document(require_actor(), document_id)))
