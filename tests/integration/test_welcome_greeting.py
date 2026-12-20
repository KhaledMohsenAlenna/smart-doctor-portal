"""Personal welcome on the AI pages, and the voice/model settings the speech adapters read."""
import pytest

from backend.adapters.speech_client import build_tts
from backend.services.greeting import first_name, name_from_email

PAGES = [("patient_user", "/dashboard", "Welcome, Pat. How can I help you today?", "أهلاً يا Pat، أقدر أساعدك إزاي النهاردة؟"),
         ("doctor_user", "/doctor/copilot", "Welcome, Dr. One. How can I help you today?",
          "أهلاً يا دكتور One، أقدر أساعدك إزاي النهاردة؟"),
         ("admin", "/admin/copilot", "Welcome, Admin. How can I help you today?", "أهلاً يا Admin، أقدر أساعدك إزاي النهاردة؟")]


@pytest.mark.parametrize("who,path,english,arabic", PAGES)
def test_greeting_uses_the_signed_in_users_name_in_both_languages(data, login, who, path, english, arabic):
    client = login(data[who])
    page = client.get(path).get_data(as_text=True)
    assert english in page and 'data-greeting-key="' in page and "Play greeting" in page
    assert "/static/js/voice.js" in page  # the once-per-visit guard and playback live there
    client.get("/lang/ar")
    page = client.get(path).get_data(as_text=True)
    assert arabic in page and "تشغيل الترحيب" in page and 'dir="rtl"' in page


def test_greeting_key_is_per_user_and_role(data, login):
    page = login(data["patient_user"]).get("/dashboard").get_data(as_text=True)
    assert f'data-greeting-key="{data["patient_user"][0]}:PATIENT"' in page


def test_no_greeting_on_other_pages_and_no_demo_names(data, login):
    admin = login(data["admin"])
    assert "data-greeting-key" not in admin.get("/admin/ops").get_data(as_text=True)
    page = login(data["patient_user"]).get("/dashboard").get_data(as_text=True)
    assert "Mona" not in page and "ClinicCare2026" not in page


def test_name_helpers():
    assert first_name("Dr. Yousef Hassan") == "Yousef" and first_name("د. منى حسن") == "منى"
    assert first_name("") is None and name_from_email("sara.ali92@clinic.test") == "Sara"


def test_voice_settings_are_read(app):
    config = dict(app.config, TTS_ENGINE="elevenlabs", TTS_FALLBACK_ENGINE="openai", ELEVENLABS_API_KEY="e",
                  OPENAI_API_KEY="o", ELEVENLABS_VOICE_ID="IES4nrmZdUBHByLBde0P", ELEVENLABS_MODEL="eleven_multilingual_v2",
                  OPENAI_TTS_MODEL="gpt-4o-mini-tts", OPENAI_TTS_VOICE="coral", SPEECH_TIMEOUT_SECONDS=20)
    eleven, openai = build_tts(config).engines
    assert eleven._url.endswith("/text-to-speech/IES4nrmZdUBHByLBde0P") and eleven.model == "eleven_multilingual_v2"
    assert (openai.model, openai.voice, openai._timeout) == ("gpt-4o-mini-tts", "coral", 20)
