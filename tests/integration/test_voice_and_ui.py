"""Voice endpoints (graceful degradation, RBAC, CSRF), typo-tolerant answers with honest badges, role UIs, RTL/LTR."""
import io

import pytest

from backend.adapters.speech_client import SpeechChain
from backend.controllers import voice_controller
from backend.models.exceptions import SpeechUnavailableException
from conftest import API_HEADERS, CSRF_TOKEN
from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "src" / "frontend"

POLICY = {"title": "Cancellation policy",
          "content": "You can cancel an appointment free of charge until 24 hours before its start time.\n\n"
                     "The clinic accepts AXA and Allianz insurance cards."}


def _publish(admin):
    created = admin.post("/api/v1/knowledge/documents", json=POLICY, headers=API_HEADERS).get_json()["data"]
    admin.post(f"/api/v1/knowledge/documents/{created['document_id']}/publish", headers=API_HEADERS)


def _audio(data=b"fake-webm-bytes", mime="audio/webm"):
    return {"audio": (io.BytesIO(data), "speech.webm", mime), "lang": "en"}


class FakeStt:
    provider = "groq"

    def transcribe(self, audio, filename="", mime="", language=None):
        assert language == "en" and audio == b"fake-webm-bytes"
        return "when do you open"


class FakeTts:
    provider = "elevenlabs"

    def synthesize(self, text, language=None):
        return b"ID3-mp3", "audio/mpeg"


class DownEngine:
    provider = "groq"

    def transcribe(self, *args, **kwargs):
        raise SpeechUnavailableException()

    def synthesize(self, *args, **kwargs):
        raise SpeechUnavailableException()


# ---------- voice API ----------
def test_voice_api_requires_login(app):
    client = app.test_client()
    assert client.get("/api/v1/voice/config").status_code == 401
    assert client.post("/api/v1/voice/transcribe", data=_audio(), headers=API_HEADERS).status_code == 401


@pytest.mark.parametrize("who", ["patient_user", "doctor_user", "admin"])
def test_voice_config_lists_engine_names_only(data, login, who):
    body = login(data[who]).get("/api/v1/voice/config").get_json()["data"]
    empty = lambda *names: [{"provider": name, "reason": "empty_key"} for name in names]  # noqa: E731
    assert body == {"stt": {"server": False, "providers": [], "skipped": empty("groq", "openai")},
                    "tts": {"server": False, "providers": [], "skipped": empty("elevenlabs", "openai")},
                    "browser_fallback": True, "local_only": False}


def test_transcribe_without_engine_degrades_to_browser(data, login):
    response = login(data["patient_user"]).post("/api/v1/voice/transcribe", data=_audio(), headers=API_HEADERS)
    error = response.get_json()["error"]
    assert response.status_code == 503 and error["code"] == "SPEECH_UNAVAILABLE"
    assert error["details"]["fallback"] == "browser"


def test_transcribe_checks_csrf_and_input(data, login):
    client = login(data["patient_user"])
    assert client.post("/api/v1/voice/transcribe", data=_audio()).status_code == 403  # no anti-CSRF header
    assert client.post("/api/v1/voice/transcribe", data={"lang": "en"}, headers=API_HEADERS).status_code == 400
    bad = client.post("/api/v1/voice/transcribe", data=_audio(mime="text/plain"), headers=API_HEADERS)
    assert bad.status_code == 422
    empty = client.post("/api/v1/voice/transcribe", data=_audio(data=b""), headers=API_HEADERS)
    assert empty.status_code == 422


def test_transcribe_and_speak_with_engines(data, login, monkeypatch):
    monkeypatch.setattr(voice_controller, "build_stt", lambda config: SpeechChain([DownEngine(), FakeStt()]))
    monkeypatch.setattr(voice_controller, "build_tts", lambda config: SpeechChain([FakeTts()]))
    client = login(data["doctor_user"])
    body = client.post("/api/v1/voice/transcribe", data=_audio(), headers=API_HEADERS).get_json()["data"]
    assert body == {"text": "when do you open", "provider": "groq"}  # the first engine failed, the second answered
    spoken = client.post("/api/v1/voice/speak", json={"text": "Hello", "lang": "en"}, headers=API_HEADERS)
    assert spoken.status_code == 200 and spoken.mimetype == "audio/mpeg" and spoken.data == b"ID3-mp3"
    assert spoken.headers["X-Speech-Provider"] == "elevenlabs"


def test_speak_degrades_when_all_engines_fail(data, login, monkeypatch):
    client = login(data["patient_user"])
    assert client.post("/api/v1/voice/speak", json={"text": "Hi"}, headers=API_HEADERS).status_code == 503
    monkeypatch.setattr(voice_controller, "build_tts", lambda config: SpeechChain([DownEngine()]))
    response = client.post("/api/v1/voice/speak", json={"text": "Hi"}, headers=API_HEADERS)
    assert response.status_code == 503 and response.get_json()["error"]["details"]["fallback"] == "browser"
    assert client.post("/api/v1/voice/speak", json={"text": " "}, headers=API_HEADERS).status_code == 422


# ---------- typo-tolerant assistant with honest badges ----------
def _ask(client, question):
    return client.post("/api/v1/chat/messages", json={"question": question}, headers=API_HEADERS).get_json()["data"]


def test_clean_question_is_verified_and_shows_extractive_mode(data, login):
    _publish(login(data["admin"]))
    reply = _ask(login(data["patient_user"]), "How can I cancel my appointment?")
    assert reply["kind"] == "answer" and reply["confidence"] == "verified"
    assert reply["mode"] == "extractive" and reply["mode_label"] == "Extractive Mode"
    assert reply["sources"] == ["Cancellation policy v1"] and reply["interpreted_as"] is None
    assert reply["suggested_action"]["url"].endswith("/appointments")  # a link only, nothing was changed


def test_typo_question_is_answered_but_marked_low_confidence(data, login):
    _publish(login(data["admin"]))
    reply = _ask(login(data["patient_user"]), "how can i cancle my apointment")
    assert reply["kind"] == "answer" and reply["confidence"] == "low"
    assert reply["interpreted_as"] == "how can i cancel my appointment"
    assert "24 hours" in reply["text"]


def test_noisy_arabic_question_still_meets_the_documents(data, login):
    _publish(login(data["admin"]))
    reply = _ask(login(data["patient_user"]), "ازاى  الغى المعاد بتاعى")
    assert reply["kind"] == "answer" and reply["sources"] == ["Cancellation policy v1"]


def test_question_below_min_score_is_unverified_not_invented(data, login):
    _publish(login(data["admin"]))
    reply = _ask(login(data["patient_user"]), "What is the wifi password?")  # in scope, but no document covers it
    assert reply["kind"] == "abstained" and reply["confidence"] == "unverified" and reply["sources"] == []
    assert reply["mode"] is None


def test_typo_cannot_slip_past_the_safety_gate(data, login):
    _publish(login(data["admin"]))
    patient = login(data["patient_user"])
    assert _ask(patient, "what dose shuold I take for my cancle pain")["kind"] == "refusal"
    assert _ask(patient, "Do you have a swimming pool?")["kind"] == "refusal"  # still out of scope after correction


def test_form_flow_shows_badges_after_redirect(data, login):
    _publish(login(data["admin"]))
    patient = login(data["patient_user"])
    page = patient.post("/assistant/ask", data={"csrf_token": CSRF_TOKEN, "question": "how can i cancle my apointment"},
                        follow_redirects=True).get_data(as_text=True)
    assert "Low confidence" in page and "Extractive Mode" in page and "Understood as:" in page


def test_admin_preview_shows_confidence_and_mode(data, login):
    admin = login(data["admin"])
    _publish(admin)
    page = admin.post("/admin/knowledge/preview", data={"csrf_token": CSRF_TOKEN, "question": "insurence cards"},
                      follow_redirects=True).get_data(as_text=True)
    assert "Extractive Mode" in page and "AXA" in page


# ---------- role UIs ----------
def test_patient_dashboard_has_voice_controls_and_chips(data, login):
    page = login(data["patient_user"]).get("/dashboard").get_data(as_text=True)
    assert 'id="voice-loop"' in page and "data-show-transcript" in page and "data-dictate" in page
    assert "/static/js/voice.js" in page and page.count('class="chip-button"') >= 5
    assert "ClinicCare2026" not in page and "test-password" not in page


def test_voice_script_is_served(app):
    response = app.test_client().get("/static/js/voice.js")
    assert response.status_code == 200 and b"SpeechRecognition" in response.data


def test_doctor_copilot_shows_scope_audit_and_dictation(data, login):
    page = login(data["doctor_user"]).get("/doctor/copilot").get_data(as_text=True)
    assert "RBAC Scoped" in page and "Audit Logged" in page and "Confirmation Required" in page
    assert 'name="q"' in page and "data-dictate" in page


def test_admin_pages_show_kpis_storage_and_governance(database, data, login):
    admin = login(data["admin"])
    ops = admin.get("/admin/ops").get_data(as_text=True)
    assert "kpi-strip" in ops and "Occupancy (next 7 days)" in ops and "No-shows (30 days)" in ops
    storage = "SQLite Dev" if database.is_sqlite else "PostgreSQL pgvector"
    assert storage in ops and "Hash-384" in ops and "AI: Extractive" in ops
    copilot = admin.get("/admin/copilot").get_data(as_text=True)
    assert "Open support requests" in copilot and "Document flags" in copilot and "RBAC Scoped" in copilot


@pytest.mark.parametrize("who,path,arabic", [
    ("patient_user", "/dashboard", "مساعد العيادة"),
    ("doctor_user", "/doctor/copilot", "صلاحيات محددة"),
    ("admin", "/admin/copilot", "طلبات الدعم المفتوحة"),
    ("admin", "/admin/ops", "أرقام رئيسية"),
])
def test_rtl_and_ltr_rendering(data, login, who, path, arabic):
    client = login(data[who])
    english = client.get(path).get_data(as_text=True)
    assert 'dir="ltr"' in english and 'lang="en"' in english and arabic not in english
    client.get("/lang/ar")
    page = client.get(path).get_data(as_text=True)
    assert 'dir="rtl"' in page and 'lang="ar"' in page and arabic in page


@pytest.mark.parametrize("who,path", [("patient_user", "/doctor/copilot"), ("patient_user", "/admin/copilot"),
                                      ("doctor_user", "/admin/ops"), ("admin", "/doctor/copilot")])
def test_role_pages_stay_scoped(data, login, who, path):
    assert login(data[who]).get(path).status_code == 403


# ---------- voice stability (provider health) and greeting autoplay ----------
def test_voice_config_names_skipped_providers_and_reasons_without_keys(app, data, login):
    app.config.update({"STT_ENGINE": "groq", "STT_FALLBACK_ENGINE": "openai", "GROQ_API_KEY": "gsk_replace_with_key",
                       "OPENAI_API_KEY": "sk-proj-SECRETVALUE0123456789abcdef", "TTS_ENGINE": "elevenlabs",
                       "TTS_FALLBACK_ENGINE": "browser", "ELEVENLABS_API_KEY": None})
    body = login(data["patient_user"]).get("/api/v1/voice/config").get_json()["data"]
    assert body["stt"]["server"] is True and body["stt"]["providers"] == ["openai"]
    assert body["stt"]["skipped"] == [{"provider": "groq", "reason": "placeholder_key"}]
    assert body["tts"] == {"server": False, "providers": [], "skipped": [{"provider": "elevenlabs", "reason": "empty_key"}]}
    raw = login(data["patient_user"]).get("/api/v1/voice/config").get_data(as_text=True)
    assert "SECRETVALUE" not in raw and "replace_with" not in raw


def test_text_chat_works_while_every_speech_provider_is_down(app, data, login):
    app.config.update({"STT_ENGINE": "groq", "GROQ_API_KEY": "gsk_replace_me", "TTS_ENGINE": "elevenlabs",
                       "ELEVENLABS_API_KEY": "sk_replace_me"})
    client = login(data["patient_user"])
    assert client.post("/api/v1/voice/speak", json={"text": "hi"}, headers=API_HEADERS).status_code == 503
    reply = client.post("/api/v1/chat/messages", json={"question": "What are the opening hours?"}, headers=API_HEADERS)
    assert reply.status_code in (200, 201) and reply.get_json()["data"]["text"]
    assert client.post("/assistant/ask", data={"csrf_token": CSRF_TOKEN, "question": "Where is the clinic?"}).status_code == 302


def test_voice_only_mode_keeps_the_typed_question_box_visible():
    css = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
    rule = [line for line in css.splitlines() if line.startswith(".voice-only .chat-log")][0]
    assert ".ask-row" not in rule


def test_greeting_script_autoplays_and_retries_once_on_the_first_gesture():
    js = (STATIC / "js" / "voice.js").read_text(encoding="utf-8")
    assert "play('auto')" in js and "'pointerdown', 'pointerup', 'keydown'" in js
    assert "NotAllowedError" in js and "armGestureRetry" in js and "disarm()" in js
    assert "cc-greeted:" in js and "sessionStorage" in js
