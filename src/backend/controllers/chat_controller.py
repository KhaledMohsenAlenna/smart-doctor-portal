from flask import Blueprint, Response, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for

from ..adapters.speech_adapter import SpeechAdapter
from ..middleware.auth import login_required, require_actor, role_required, update_session_clinic
from ..models.enums import Role
from ..models.exceptions import BadRequestException, DomainException
from ..services.knowledge_assistant_service import KnowledgeAssistantService
from ..services.support_service import SupportService

chat_bp = Blueprint("chat", __name__)

ASSISTANT_KEY = "knowledge_assistant_service"
SPEECH_KEY = "speech_adapter"
SUPPORT_KEY = "support_service"
CHAT_SESSION_KEY = "chat_session_id"
STATUS_TITLES = {403: "Access denied", 404: "Not found", 409: "Conflict", 422: "Validation error",
                 503: "Service unavailable"}


def assistant_service():
    if ASSISTANT_KEY not in current_app.extensions:
        current_app.extensions[ASSISTANT_KEY] = KnowledgeAssistantService.build(
            current_app.extensions["database"], current_app.config, lambda: g.get("request_id", "no-request-id")
        )
    return current_app.extensions[ASSISTANT_KEY]


def speech_adapter():
    if SPEECH_KEY not in current_app.extensions:
        current_app.extensions[SPEECH_KEY] = SpeechAdapter.from_config(current_app.config)
    return current_app.extensions[SPEECH_KEY]


def support_service():
    if SUPPORT_KEY not in current_app.extensions:
        current_app.extensions[SUPPORT_KEY] = SupportService.build(
            current_app.extensions["database"], request_id_provider=lambda: g.get("request_id", "no-request-id")
        )
    return current_app.extensions[SUPPORT_KEY]


def _flash_error(error):
    flash(f"{STATUS_TITLES.get(error.status_code, 'Error')} ({error.status_code}): {error.message}", "error")


def _current_chat(actor):
    service = assistant_service()
    chat = service.find_open_session(actor, session.get(CHAT_SESSION_KEY))
    if chat is None:
        chat = service.start_session(actor)
        session[CHAT_SESSION_KEY] = chat.session_id
    return chat


def _back(fragment=""):
    target = "chat.dashboard" if request.form.get("next") == "dashboard" else "chat.assistant_page"
    return redirect(url_for(target) + fragment)


@chat_bp.get("/dashboard")
@role_required(Role.PATIENT)
def dashboard():
    actor = require_actor()
    data = assistant_service().dashboard(actor)
    support = support_service().patient_dashboard(actor)
    return render_template(
        "patient_dashboard.html",
        clinic_contact=support["clinic"],
        support_thread=support["thread"],
        **data,
    )


@chat_bp.get("/assistant")
@chat_bp.get("/chat")
@role_required(Role.PATIENT)
def assistant_page():
    actor = require_actor()
    service = assistant_service()
    data = service.dashboard(actor)
    chat = _current_chat(actor)
    messages = service.list_messages(actor, chat.session_id)
    support = support_service().patient_dashboard(actor)
    return render_template(
        "chat_widget.html",
        messages=messages,
        show_handoff=bool(messages) and messages[-1]["kind"] == "ABSTAINED",
        clinic_contact=support["clinic"],
        support_thread=support["thread"],
        selected_clinic_id=actor.clinic_id,
        chat_session_id=chat.session_id,
        assistant_engine=service.engine_badge,
        clinics=data["clinics"],
        patient_name=data["patient_name"],
    )


@chat_bp.post("/dashboard/clinic")
@role_required(Role.PATIENT)
def select_clinic():
    try:
        clinic_id = assistant_service().select_clinic(require_actor(), int(request.form.get("clinic_id", "0") or 0))
        update_session_clinic(clinic_id)
        session.pop(CHAT_SESSION_KEY, None)
    except (DomainException, ValueError) as error:
        flash(getattr(error, "message", "Choose an active clinic."), "error")
    return _back()


@chat_bp.post("/chat/ask")
@role_required(Role.PATIENT)
def ask_form():
    actor = require_actor()
    try:
        assistant_service().answer_patient_question(actor, _current_chat(actor).session_id, request.form.get("text", ""))
    except DomainException as error:
        _flash_error(error)
    return redirect(url_for("chat.assistant_page") + "#latest")


@chat_bp.post("/chat/handoff")
@role_required(Role.PATIENT)
def handoff_form():
    actor = require_actor()
    try:
        chat = _current_chat(actor)
        support_service().send_patient_message(
            actor,
            request.form.get("body", ""),
            chat_session_id=chat.session_id,
        )
        flash("Your message was sent to the clinic admin.", "success")
    except DomainException as error:
        _flash_error(error)
    return _back("#support")


@chat_bp.post("/chat/new")
@role_required(Role.PATIENT)
def new_chat_form():
    session[CHAT_SESSION_KEY] = assistant_service().start_session(require_actor()).session_id
    return redirect(url_for("chat.assistant_page"))


@chat_bp.post("/api/v1/chat/sessions")
@role_required(Role.PATIENT)
def start_session_api():
    chat = assistant_service().start_session(require_actor())
    session[CHAT_SESSION_KEY] = chat.session_id
    return jsonify({"session": {"session_id": chat.session_id, "status": chat.status.value,
                                "mode": "PATIENT_READ_ONLY"}}), 201


@chat_bp.get("/api/v1/chat/sessions/<int:session_id>/messages")
@role_required(Role.PATIENT)
def list_messages_api(session_id):
    return jsonify({"session_id": session_id,
                    "messages": assistant_service().list_messages(require_actor(), session_id)})


@chat_bp.post("/api/v1/chat/messages")
@role_required(Role.PATIENT)
def ask_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or isinstance(data.get("session_id"), bool):
        raise BadRequestException("Send a JSON object with session_id and text.")
    try:
        session_id = int(data.get("session_id"))
    except (TypeError, ValueError) as error:
        raise BadRequestException("'session_id' must be an integer.") from error
    answer = assistant_service().answer_patient_question(require_actor(), session_id, data.get("text"))
    return jsonify({"session_id": session_id, "reply": answer.to_dict()}), 201


@chat_bp.post("/api/v1/chat/stt")
@chat_bp.post("/api/v1/speech/transcribe")
@login_required
def speech_to_text_api():
    upload = request.files.get("audio")
    if upload is None:
        raise BadRequestException("Send the recording as multipart field 'audio'.")
    return jsonify({"text": speech_adapter().transcribe_audio(upload.read(), upload.filename or "question.webm")})


@chat_bp.post("/api/v1/chat/tts")
@chat_bp.post("/api/v1/speech/synthesize")
@login_required
def text_to_speech_api():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequestException("Send a JSON object with a 'text' field.")
    audio = speech_adapter().synthesize_speech(data.get("text"))
    return Response(audio.data, mimetype=audio.mimetype,
                    headers={"X-Speech-Engine": audio.engine, "Cache-Control": "no-store"})
