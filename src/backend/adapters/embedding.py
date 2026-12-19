"""Text embeddings for the knowledge base.

The default "hash" backend needs no model download: each word is hashed into one of 384
dimensions (the same size as all-MiniLM-L6-v2, so the pgvector column does not change when a
real model is plugged in later). Vectors are L2-normalised, so a dot product is the cosine.
"""
import hashlib
import json
import math

from ..models import EMBEDDING_DIMENSIONS
from .text_normalizer import tokens


class HashEmbedder:
    dimensions = EMBEDDING_DIMENSIONS

    def embed(self, text):
        vector = [0.0] * self.dimensions
        for word in tokens(text):
            digest = hashlib.md5(word.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "little") % self.dimensions
            vector[index] += 1.0 if digest[4] % 2 == 0 else -1.0
        norm = math.sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector] if norm else vector


def build_embedder(config):
    # Only the dependency-free backend ships in Phase 4; sentence-transformers is a Phase 5 option.
    return HashEmbedder()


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
