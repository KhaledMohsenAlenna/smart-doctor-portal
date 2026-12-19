"""Optional Gemini client. Without GEMINI_API_KEY (or without the google-genai package) the
assistant falls back to an extractive answer built from the retrieved clinic text."""
import logging

from ..models.exceptions import LlmUnavailableException

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are the assistant of a medical clinic. Answer ONLY from the numbered clinic sources below. "
    "If the sources do not contain the answer, reply exactly: NOT_IN_SOURCES. "
    "Never give a diagnosis, dosage or treatment advice. Keep the answer short and polite, "
    "in the same language as the question."
)


class GeminiClient:
    def __init__(self, api_key, model, timeout_seconds):
        from google import genai  # imported here so the app runs without the package

        self._client = genai.Client(api_key=api_key)
        self._model = model
        self._timeout = timeout_seconds

    def answer(self, question, sources):
        context = "\n\n".join(f"[{index}] {text}" for index, text in enumerate(sources, start=1))
        prompt = f"{SYSTEM_PROMPT}\n\nSources:\n{context}\n\nQuestion: {question}"
        try:
            response = self._client.models.generate_content(model=self._model, contents=prompt)
        except Exception as error:  # network, quota, bad key
            logger.warning("gemini_failed %s", error)
            raise LlmUnavailableException() from error
        return (response.text or "").strip()


def build_llm_client(config):
    api_key = config.get("GEMINI_API_KEY")
    if not api_key:
        return None
    try:
        return GeminiClient(api_key, config.get("GEMINI_MODEL"), config.get("LLM_TIMEOUT_SECONDS", 20))
    except ImportError:
        logger.warning("google-genai is not installed; using extractive answers")
        return None
