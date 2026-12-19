"""Text embeddings for the knowledge base (Strategy pattern).

EmbeddingStrategy is the common interface; the knowledge service only calls embed() / embed_query() and never knows
which algorithm is behind it. build_embedder(config) picks the concrete strategy from EMBEDDING_BACKEND:

  hash    HashEmbedder: dependency-free, offline. Each word is hashed into one of 384 dimensions (the size of
          all-MiniLM-L6-v2, so the pgvector column never changes). Lexical: matches shared words. Default.
  gemini  GeminiEmbedder: Google gemini-embedding-001, semantic, truncated to 384 dimensions (needs GEMINI_API_KEY).
  openai  OpenAIEmbedder: text-embedding-3-small with dimensions=384 (needs OPENAI_API_KEY).

A semantic strategy without a usable key falls back to HashEmbedder. Every stored chunk remembers the strategy that
produced its vector (see tag()/strategy_of()), so vectors of two different strategies are never compared.
Vectors are L2-normalised, so a dot product is the cosine.
"""
import hashlib
import json
import math
import urllib.request

from ..models import EMBEDDING_DIMENSIONS
from ..models.exceptions import LlmUnavailableException
from . import provider_health
from .text_normalizer import tokens

TAG_SEPARATOR = "@"
HASH_STRATEGY = "hash-384"


def normalise(vector):
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm else list(vector)


class EmbeddingStrategy:
    """Interface of every embedding algorithm."""
    name = "abstract"
    dimensions = EMBEDDING_DIMENSIONS
    semantic = False

    def embed(self, text):
        """Vector of a document chunk."""
        raise NotImplementedError

    def embed_query(self, text):
        """Vector of a user question (some models embed queries differently from documents)."""
        return self.embed(text)


class HashEmbedder(EmbeddingStrategy):
    name = HASH_STRATEGY

    def embed(self, text):
        vector = [0.0] * self.dimensions
        for word in tokens(text):
            digest = hashlib.md5(word.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "little") % self.dimensions
            vector[index] += 1.0 if digest[4] % 2 == 0 else -1.0
        return normalise(vector)


class _RemoteEmbedder(EmbeddingStrategy):
    """Shared HTTP plumbing of the API-based strategies (Adapter over each provider's REST API)."""
    semantic = True
    provider = None

    def __init__(self, api_key, model, timeout_seconds=20):
        self._api_key = api_key
        self.model = model
        self._timeout = timeout_seconds
        self.name = f"{self.provider}:{model}:{self.dimensions}"

    def _post(self, url, payload, headers):
        request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": "clinic-portal/1.0",
                                                  **headers})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as error:  # status + reason only, never the key
            provider_health.log_failure(self.provider, "embedding", error)
            raise LlmUnavailableException() from error

    def _checked(self, values):
        if not isinstance(values, list) or len(values) != self.dimensions:
            raise LlmUnavailableException()
        return normalise([float(value) for value in values])


class GeminiEmbedder(_RemoteEmbedder):
    provider = "gemini"
    base_url = "https://generativelanguage.googleapis.com/v1beta"

    def _embed(self, text, task):
        body = self._post(f"{self.base_url}/models/{self.model}:embedContent",
                          {"content": {"parts": [{"text": text}]}, "taskType": task,
                           "outputDimensionality": self.dimensions},
                          {"x-goog-api-key": self._api_key})
        try:
            return self._checked(body["embedding"]["values"])
        except (KeyError, TypeError) as error:
            raise LlmUnavailableException() from error

    def embed(self, text):
        return self._embed(text, "RETRIEVAL_DOCUMENT")

    def embed_query(self, text):
        return self._embed(text, "RETRIEVAL_QUERY")


class OpenAIEmbedder(_RemoteEmbedder):
    provider = "openai"
    base_url = "https://api.openai.com/v1"

    def embed(self, text):
        body = self._post(f"{self.base_url}/embeddings",
                          {"model": self.model, "input": text, "dimensions": self.dimensions},
                          {"Authorization": f"Bearer {self._api_key}"})
        try:
            return self._checked(body["data"][0]["embedding"])
        except (KeyError, IndexError, TypeError) as error:
            raise LlmUnavailableException() from error


REMOTE_STRATEGIES = {
    "gemini": (GeminiEmbedder, "GEMINI_API_KEY", "gemini-embedding-001"),
    "openai": (OpenAIEmbedder, "OPENAI_API_KEY", "text-embedding-3-small"),
}


def build_embedder(config):
    """Concrete strategy for EMBEDDING_BACKEND; HashEmbedder when the backend is unknown or has no usable key."""
    backend = (config.get("EMBEDDING_BACKEND") or "hash").strip().lower()
    if backend in REMOTE_STRATEGIES:
        strategy, key_name, default_model = REMOTE_STRATEGIES[backend]
        api_key = provider_health.usable_key(config.get(key_name))
        if api_key and not provider_health.is_suspended(backend):
            model = config.get("EMBEDDING_MODEL")
            if not model or "/" in model:  # "sentence-transformers/..." is a local model name, not an API model
                model = default_model
            return strategy(api_key, model, config.get("LLM_TIMEOUT_SECONDS", 20))
    return HashEmbedder()


def tag(reference, strategy_name):
    """embedding_ref with the name of the strategy that produced the vector."""
    return f"{reference}{TAG_SEPARATOR}{strategy_name}"


def strategy_of(reference):
    """Strategy name stored in an embedding_ref; untagged (older) rows were made by the hash strategy."""
    if reference and TAG_SEPARATOR in reference:
        return reference.split(TAG_SEPARATOR, 1)[1]
    return HASH_STRATEGY


def to_storage(vector, is_sqlite):
    """pgvector stores the list directly; SQLite keeps it as JSON text."""
    return json.dumps(vector) if is_sqlite else vector


def from_storage(value):
    if value is None:
        return None
    if isinstance(value, str):
        return json.loads(value)
    return [float(item) for item in value]


def cosine(first, second):
    return sum(a * b for a, b in zip(first, second))
