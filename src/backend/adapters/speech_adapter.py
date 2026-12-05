import asyncio
import importlib.util
import io
import json
import uuid
import logging
import os
import re
import tempfile
import threading
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from dataclasses import dataclass

from ..models.exceptions import SpeechUnavailableException, ValidationException

logger = logging.getLogger("backend.speech")

ARABIC_PATTERN = re.compile(r"[؀-ۿ]")
AUDIO_MIME_TYPES = {
    ".webm": "audio/webm",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".mpeg": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
}
TRANSCRIBE_INSTRUCTION = (
    "Transcribe this short clinic voice recording exactly as spoken, word for word. The speaker may use English, "
    "Modern Standard Arabic or Egyptian Arabic, or mix them, including clinic and medical words such as "
    "appointment, doctor, specialty names, symptoms and body parts. Write Arabic speech in Arabic script and "
    "English speech in Latin script, keeping the speaker's own dialect and wording; do not translate, "
    "paraphrase or correct grammar. A short recording with only a greeting or a few words (for example "
    "\"hello\", \"السلام عليكم\" or \"احجز ميعاد\") still has speech: transcribe it even if it is brief or quiet. "
    "Reply with the transcript text only, without quotes, labels or translation. Reply with an empty string only "
    "if the recording is truly silent or has no intelligible speech at all."
)


class GroqWhisperClient:
    """Groq hosted Whisper; used when Gemini STT returns 429/5xx or times out."""

    ENDPOINT = "https://api.groq.com/openai/v1/audio/transcriptions"

    def __init__(self, api_key, model="whisper-large-v3-turbo", timeout_seconds=20, opener=urlopen):
        self._api_key = api_key
        self.model = model
        self._timeout_seconds = timeout_seconds
        self._opener = opener

    def transcribe(self, audio_bytes, filename, mime_type):
        boundary = uuid.uuid4().hex
        parts = []
        for name, value in (("model", self.model), ("response_format", "json"), ("temperature", "0")):
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
            )
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
             f"Content-Type: {mime_type}\r\n\r\n").encode() + audio_bytes + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        request = Request(
            self.ENDPOINT,
            data=b"".join(parts),
            headers={"Authorization": f"Bearer {self._api_key}",
                     "Content-Type": f"multipart/form-data; boundary={boundary}",
                     "User-Agent": "DoctorPortal/1.0 (+https://localhost)"},
            method="POST",
        )
        try:
            with self._opener(request, timeout=self._timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            logger.warning("groq_stt_failed status=%s", error.code)
            return None
        except (URLError, TimeoutError, OSError, ValueError) as error:
            logger.warning("groq_stt_failed error=%s", type(error).__name__)
            return None
        text = body.get("text") if isinstance(body, dict) else None
        return text if isinstance(text, str) else None


@dataclass(frozen=True)
class SpeechAudio:
    data: bytes
    mimetype: str
    engine: str


def _module_available(name):
    return importlib.util.find_spec(name) is not None


def is_arabic(text):
    return bool(ARABIC_PATTERN.search(text or ""))


class SpeechAdapter:
    MAX_AUDIO_BYTES = 8 * 1024 * 1024
    MAX_TTS_CHARACTERS = 1500

    def __init__(self, gemini_client=None, stt_engine="gemini", stt_model="tiny", tts_engine="edge-tts",
                 voice_en="en-US-AriaNeural", voice_ar="ar-EG-SalmaNeural",
                 whisper_factory=None, edge_tts_module=None, pyttsx3_module=None, groq_stt_client=None):
        self._gemini = gemini_client
        self._groq_stt = groq_stt_client
        self._stt_engine = stt_engine
        self._stt_model_name = stt_model
        self._tts_engine = tts_engine
        self._voice_en = voice_en
        self._voice_ar = voice_ar
        self._whisper_factory = whisper_factory
        self._edge_tts = edge_tts_module
        self._pyttsx3 = pyttsx3_module
        self._whisper_model = None
        self._whisper_failed = False
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, config):
        from .llm_adapter import build_gemini_client

        return cls(
            gemini_client=build_gemini_client(config),
            groq_stt_client=(
                GroqWhisperClient(config["GROQ_API_KEY"], timeout_seconds=config.get("LLM_TIMEOUT_SECONDS", 20))
                if config.get("GROQ_API_KEY") else None
            ),
            stt_engine=config.get("STT_ENGINE", "gemini"),
            stt_model=config.get("STT_MODEL", "tiny"),
            tts_engine=config.get("TTS_ENGINE", "edge-tts"),
            voice_en=config.get("TTS_VOICE_EN", "en-US-AriaNeural"),
            voice_ar=config.get("TTS_VOICE_AR", "ar-EG-SalmaNeural"),
        )

    def transcribe_audio(self, audio_bytes, filename):
        if not audio_bytes:
            raise ValidationException("The recording is empty.", {"audio": "Empty."})
        if len(audio_bytes) > self.MAX_AUDIO_BYTES:
            raise ValidationException("The recording is too long.", {"audio": "Too large."})
        extension = os.path.splitext(filename or "")[1].lower() or ".webm"
        if extension not in AUDIO_MIME_TYPES:
            raise ValidationException("Unsupported audio format.", {"audio": extension})
        if self._gemini is not None and self._stt_engine == "gemini":
            # A blank/failed Gemini attempt falls through to Groq Whisper and local Whisper below, instead of
            # failing outright, so a short or quiet phrase still gets a real transcript when another engine can.
            text = self._transcribe_with_gemini(audio_bytes, AUDIO_MIME_TYPES[extension])
            if text:
                return text
        if self._groq_stt is not None:
            text = " ".join((self._groq_stt.transcribe(audio_bytes, f"audio{extension}",
                                                       AUDIO_MIME_TYPES[extension]) or "").split())
            if text:
                return text
        model = self._load_whisper()
        if model is None:
            raise SpeechUnavailableException("Speech-to-text is not available on the server.")
        try:
            segments, _info = model.transcribe(io.BytesIO(audio_bytes), beam_size=1, vad_filter=True)
            text = " ".join(segment.text.strip() for segment in segments).strip()
        except Exception as error:
            logger.warning("stt_failed error=%s", type(error).__name__)
            raise SpeechUnavailableException("The recording could not be transcribed.") from error
        if not text:
            raise ValidationException("No speech was detected. Please try again.", {"audio": "Silent."})
        return text

    def transcribe(self, audio_bytes, filename="question.webm"):
        return self.transcribe_audio(audio_bytes, filename)

    def synthesize(self, text):
        return self.synthesize_speech(text)

    def synthesize_speech(self, text):
        clean = " ".join((text or "").split())
        if not clean:
            raise ValidationException("There is no text to read aloud.", {"text": "Required."})
        clean = clean[: self.MAX_TTS_CHARACTERS]
        voice = self._voice_ar if is_arabic(clean) else self._voice_en
        if self._tts_engine == "edge-tts":
            audio = self._synthesize_with_edge_tts(clean, voice)
            if audio is not None:
                return audio
        audio = self._synthesize_with_pyttsx3(clean)
        if audio is not None:
            return audio
        raise SpeechUnavailableException("Text-to-speech is not available on the server.")

    def _transcribe_with_gemini(self, audio_bytes, mime_type):
        try:
            text = self._gemini.transcribe(audio_bytes, mime_type, TRANSCRIBE_INSTRUCTION)
        except Exception as error:
            logger.warning("gemini_stt_failed error=%s", type(error).__name__)
            return ""
        return " ".join((text or "").split()).strip("\"' ")

    def _load_whisper(self):
        if self._stt_engine not in ("gemini", "faster-whisper") or self._whisper_failed:
            return None
        if self._whisper_model is not None:
            return self._whisper_model
        with self._lock:
            if self._whisper_model is not None or self._whisper_failed:
                return self._whisper_model
            factory = self._whisper_factory
            if factory is None:
                if not _module_available("faster_whisper"):
                    self._whisper_failed = True
                    return None
                from faster_whisper import WhisperModel

                factory = WhisperModel
            try:
                self._whisper_model = factory(self._stt_model_name, device="cpu", compute_type="int8")
            except Exception as error:
                logger.warning("stt_model_unavailable error=%s", type(error).__name__)
                self._whisper_failed = True
                return None
        return self._whisper_model

    def _synthesize_with_edge_tts(self, text, voice):
        module = self._edge_tts
        if module is None:
            if not _module_available("edge_tts"):
                return None
            import edge_tts as module

        async def collect():
            chunks = []
            async for chunk in module.Communicate(text, voice).stream():
                if chunk.get("type") == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        try:
            data = self._run_async(collect())
        except Exception as error:
            logger.warning("edge_tts_failed error=%s", type(error).__name__)
            return None
        return SpeechAudio(data, "audio/mpeg", "edge-tts") if data else None

    def _synthesize_with_pyttsx3(self, text):
        module = self._pyttsx3
        if module is None:
            if not _module_available("pyttsx3"):
                return None
            import pyttsx3 as module
        path = None
        try:
            handle, path = tempfile.mkstemp(suffix=".wav")
            os.close(handle)
            engine = module.init()
            engine.save_to_file(text, path)
            engine.runAndWait()
            with open(path, "rb") as audio_file:
                data = audio_file.read()
        except Exception as error:
            logger.warning("pyttsx3_failed error=%s", type(error).__name__)
            return None
        finally:
            if path and os.path.exists(path):
                os.remove(path)
        return SpeechAudio(data, "audio/wav", "pyttsx3") if data else None

    @staticmethod
    def _run_async(coroutine):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coroutine)
        result = {}

        def runner():
            result["value"] = asyncio.run(coroutine)

        thread = threading.Thread(target=runner)
        thread.start()
        thread.join()
        return result.get("value")
