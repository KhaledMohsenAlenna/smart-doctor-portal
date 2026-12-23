"""VoiceController: server-side speech for dictation and the hands-free assistant loop.

GET  /api/v1/voice/config      which server engines are usable (names only, never keys)
POST /api/v1/voice/transcribe  multipart "audio" (+ "lang" ar|en) -> {"text", "provider"}
POST /api/v1/voice/speak       JSON {"text", "lang"} -> audio bytes, X-Speech-Provider header

Any signed-in role may use speech (dictation exists on patient, doctor and admin pages). Speech never writes
clinic data: a transcript only fills an input or becomes a normal assistant question, so every write still goes
through the page's own RBAC checks and the two-step confirmation gate.
When no engine is configured or all fail: 503 SPEECH_UNAVAILABLE with details.fallback = "browser"; the page then
uses the browser's SpeechRecognition / speechSynthesis, or tells the user to type.
Audio and text are neither stored nor logged.
PDPL kill switch: when outside AI is not allowed for this user (deployment, clinic or the patient's own choice),
/config says local_only and the server engines are never called (503 with details.fallback = "none"); voice.js then
skips the browser's cloud speech recognition too and reads aloud only with on-device voices.
"""
from pathlib import Path

from ..middleware import rate_limit
from ..middleware.rate_limit import rate_limited
from flask import Blueprint, Response, current_app, request

from ..adapters import provider_health
from ..adapters.speech_client import BROWSER_ENGINES, STT_ENGINES, TTS_ENGINES, build_stt, build_tts
from ..middleware.auth import login_required, require_actor
from ..models.exceptions import BadRequestException, SpeechUnavailableException, ValidationException
from ..services.privacy_service import PrivacyService
from .responses import database, json_body, json_ok

JS_ROOT = Path(__file__).resolve().parents[2] / "frontend" / "js"
MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_SPEAK_CHARS = 1500
AUDIO_TYPES = ("audio/", "video/webm")  # Chrome's MediaRecorder may label webm audio as video/webm
LANGUAGES = {"ar", "en"}

voice_assets_bp = Blueprint("voice_assets", __name__, static_folder=str(JS_ROOT), static_url_path="/static/js")
voice_api_bp = Blueprint("voice_api", __name__, url_prefix="/api/v1/voice")


def _language():
    value = (request.form.get("lang") or request.args.get("lang") or "").strip().lower()[:2]
    return value if value in LANGUAGES else None


def _unavailable(kind):
    return SpeechUnavailableException(f"Server {kind} is not available. Use the browser voice or type instead.",
                                      details={"fallback": "browser"})


def _skipped(primary_key, fallback_key, known):
    """[{"provider", "reason"}] for configured server engines that are not in use: reason codes only, never keys."""
    rows = []
    for key in (primary_key, fallback_key):
        name = (current_app.config.get(key) or "").strip().lower()
        if name in BROWSER_ENGINES or name not in known or any(row["provider"] == name for row in rows):
            continue
        problem = provider_health.key_problem(current_app.config.get(provider_health.KEY_NAMES[name]))
        if problem:
            rows.append({"provider": name, "reason": f"{problem}_key"})
        elif provider_health.is_suspended(name):
            rows.append({"provider": name, "reason": "auth_failed_recently"})
    return rows


def _external_allowed():
    return PrivacyService(database(), current_app.config).external_ai_allowed_for(require_actor())


def _blocked():
    return SpeechUnavailableException("Voice is turned off by the privacy settings. Please type instead.",
                                      details={"fallback": "none", "reason": "external_ai_disabled"})


@voice_api_bp.get("/config")
@login_required
def config():
    if not _external_allowed():
        return json_ok({"stt": {"server": False, "providers": [], "skipped": []},
                        "tts": {"server": False, "providers": [], "skipped": []},
                        "browser_fallback": False, "local_only": True})
    stt, tts = build_stt(current_app.config), build_tts(current_app.config)
    return json_ok({
        "stt": {"server": stt is not None, "providers": stt.providers if stt else [],
                "skipped": _skipped("STT_ENGINE", "STT_FALLBACK_ENGINE", STT_ENGINES)},
        "tts": {"server": tts is not None, "providers": tts.providers if tts else [],
                "skipped": _skipped("TTS_ENGINE", "TTS_FALLBACK_ENGINE", TTS_ENGINES)},
        "browser_fallback": True,
        "local_only": False,
    })


@voice_api_bp.post("/transcribe")
@rate_limited(rate_limit.STT_USER)
@login_required
def transcribe():
    if not _external_allowed():
        raise _blocked()
    upload = request.files.get("audio")
    if upload is None:
        raise BadRequestException("Send the recording in the 'audio' field.")
    mime = (upload.mimetype or "").lower()
    if not mime.startswith(AUDIO_TYPES):
        raise ValidationException("The recording must be an audio file.")
    audio = upload.read(MAX_AUDIO_BYTES + 1)
    if not audio:
        raise ValidationException("The recording is empty.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise ValidationException("The recording is too long. Keep it under about one minute.")
    stt = build_stt(current_app.config)
    if stt is None:
        raise _unavailable("speech recognition")
    try:
        text = stt.transcribe(audio, filename=upload.filename or "speech.webm", mime=mime, language=_language())
    except SpeechUnavailableException:
        raise _unavailable("speech recognition")
    return json_ok({"text": text, "provider": stt.last_provider})


@voice_api_bp.post("/speak")
@rate_limited(rate_limit.TTS_USER)
@login_required
def speak():
    if not _external_allowed():
        raise _blocked()
    body = json_body()
    text = str(body.get("text") or "").strip()
    if not text:
        raise ValidationException("Nothing to read aloud.")
    text = text[:MAX_SPEAK_CHARS]
    rate_limit.check(rate_limit.TTS_CHARS_DAY, weight=len(text))  # paid per character: a daily quota per user
    tts = build_tts(current_app.config)
    if tts is None:
        raise _unavailable("speech")
    language = str(body.get("lang") or "")[:2].lower()
    try:
        audio, mime = tts.synthesize(text, language=language if language in LANGUAGES else None)
    except SpeechUnavailableException:
        raise _unavailable("speech")
    response = Response(audio, mimetype=mime.split(";")[0] or "audio/mpeg")
    response.headers["X-Speech-Provider"] = tts.last_provider or ""
    response.headers["Cache-Control"] = "no-store"
    return response
