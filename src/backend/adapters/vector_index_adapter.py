import hashlib
import importlib.util
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from ..models.base import utcnow
from ..models.exceptions import DomainException, IndexUnavailableException, ValidationException
from ..models.knowledge import EMBEDDING_DIMENSIONS, KnowledgeChunk

logger = logging.getLogger("backend.embeddings")
TOKEN_PATTERN = re.compile(r"[0-9A-Za-z\u0621-\u064a\u066e-\u06d3\u06fa-\u06fc]+", re.UNICODE)
SENTENCE_PATTERN = re.compile(r"(?<=[.!?؟])\s+|\n+")

STOPWORDS = frozenset(
    """
    a an and are as at be been being but by can could did do does doing for from had has have having
    how i if in into is it its just me my of on or our ours please should so than that the their them
    then there these they this those to too us was we were what when where which who whom why will with
    would you your yours about any also am more most much may might must not no nor only other own same
    some such very s t don shall get got tell know want need
    """.split()
)

STEM_PREFIX_LENGTH = 6
ARABIC_QUERY_SYNONYMS = {
    "دكتور": "doctor",
    "دكاتره": "doctor",
    "دكاترة": "doctor",
    "داكاتره": "doctor",
    "طبيب": "doctor",
    "اطباء": "doctor",
    "أطباء": "doctor",
    "متاح": "available",
    "متاحه": "available",
    "متاحين": "available",
    "موجود": "available",
    "موجودين": "available",
    "موعد": "appointment",
    "مواعيد": "appointment",
    "تخصص": "specialty",
    "التخصصات": "specialty",
    # Cross-lingual bridge for clinic policy vocabulary (values match English stems).
    "الغاء": "cancel",
    "الغي": "cancel",
    "ألغي": "cancel",
    "إلغاء": "cancel",
    "سياسه": "policy",
    "سياسات": "policy",
    "ساعات": "hours",
    "عمل": "open",
    "مفتوح": "open",
    "تأجيل": "resche",
    "تاجيل": "resche",
    "موقف": "parkin",
    "مواقف": "parkin",
    "ركن": "parkin",
    "جراج": "garage",
    "تأمين": "insura",
    "تامين": "insura",
    "حجز": "book",
    "احجز": "book",
    "رمضان": "ramada",
    "مكان": "locati",
    "عنوان": "locati",
    "موقع": "locati",
    "رسوم": "fee",
    "غرامه": "fee",
    "استرداد": "refund",
    "كرسي": "wheelc",
    "متحرك": "wheelc",
}


SPECIALTY_ALIASES = {
    "Internal Medicine": ("internal medicine", "internal", "internist", "باطنه", "الباطنه", "باطني", "بطنه", "باطنيه"),
    "Cardiology": ("cardiology", "cardiologist", "cardiac", "heart", "قلب", "القلب"),
    "Dermatology": ("dermatology", "dermatologist", "skin", "جلديه", "الجلديه", "جلد"),
    "Pediatrics": ("pediatrics", "pediatric", "pediatrician", "paediatrics", "اطفال", "الاطفال"),
    "Orthopedics": ("orthopedics", "orthopedic", "orthopedist", "orthopaedics", "bones", "عظام", "العظام", "عضم"),
    "Dentistry": ("dentistry", "dentist", "dental", "اسنان", "الاسنان", "سنان"),
    "Neurology": ("neurology", "neurologist", "اعصاب", "الاعصاب"),
    "Ophthalmology": ("ophthalmology", "ophthalmologist", "eye", "eyes", "عيون", "العيون", "رمد"),
    "ENT": ("ent", "otolaryngology", "otolaryngologist", "انف واذن", "انف", "اذن", "حنجره"),
    "Gynecology": ("gynecology", "gynecologist", "gynaecology", "obstetrics", "نسا", "نساء", "توليد"),
    "Gastroenterology": ("gastroenterology", "gastroenterologist", "جهاز هضمي", "الجهاز الهضمي"),
    "Psychiatry": ("psychiatry", "psychiatrist", "نفسيه", "نفسي"),
    "Urology": ("urology", "urologist", "مسالك"),
    "General Practice": ("general practice", "general practitioner", "family medicine", "ممارس عام", "طب الاسره"),
}
ARABIC_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
# Specific policy vocabulary only: generic words (doctor, appointment) would match every document.
BILINGUAL_TERMS = (
    (("cancel", "cancellation"), ("إلغاء", "الغاء")),
    (("reschedule", "rescheduling"), ("تأجيل", "تغيير الموعد")),
    (("parking", "garage"), ("موقف", "مواقف", "جراج", "ركن")),
    (("insurance",), ("تأمين", "تامين")),
    (("hours",), ("ساعات", "مواعيد العمل")),
    (("refund",), ("استرداد",)),
    (("fee", "fees"), ("رسوم", "غرامة")),
    (("location", "address"), ("عنوان", "مكان", "موقع")),
    (("ramadan",), ("رمضان",)),
    (("wheelchair",), ("كرسي متحرك",)),
)


def fold_text(text):
    return " ".join(TOKEN_PATTERN.findall((text or "").casefold().translate(ARABIC_FOLD)))


def detect_specialty(text):
    """Canonical English specialty named in Arabic/English text (incl. Egyptian spellings), or None."""
    padded = f" {fold_text(text)} "
    for canonical, aliases in SPECIALTY_ALIASES.items():
        for alias in aliases:
            folded = fold_text(alias)
            prefixes = ("", "و", "ال", "لل", "بال") if not folded.isascii() else ("",)
            if any(f" {prefix}{folded} " in padded for prefix in prefixes):
                return canonical
    return None


def expansion_terms(query):
    folded = f" {fold_text(query)} "
    extra = []
    for english, arabic in BILINGUAL_TERMS:
        if any(fold_text(word) in folded for word in (*english, *arabic)):
            extra.extend((*english, *arabic))
    return extra


def tokenize(text):
    tokens = []
    for raw in TOKEN_PATTERN.findall((text or "").lower()):
        if len(raw) < 2 or raw in STOPWORDS:
            continue
        tokens.append(raw)
    return tokens


def stem(token):
    if len(token) > STEM_PREFIX_LENGTH and token.isascii():
        return token[:STEM_PREFIX_LENGTH]
    normalized = token.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"}))
    if normalized.startswith("ال") and len(normalized) > 4:
        normalized = normalized[2:]
    return ARABIC_QUERY_SYNONYMS.get(normalized, ARABIC_QUERY_SYNONYMS.get(token, normalized))


def stemmed_terms(text):
    return {stem(token) for token in tokenize(text)}


def split_sentences(text):
    return [part.strip() for part in SENTENCE_PATTERN.split(text or "") if part and part.strip()]


class HashingEmbedder:
    name = "hash-projection-v1"
    tag = "hash1"

    @property
    def last_tag(self):
        return self.tag

    def __init__(self, dimensions=EMBEDDING_DIMENSIONS, char_ngram=4, word_weight=1.0, ngram_weight=0.35):
        self.dimensions = dimensions
        self._char_ngram = char_ngram
        self._word_weight = word_weight
        self._ngram_weight = ngram_weight

    def _features(self, text):
        features = []
        for token in tokenize(text):
            features.append(("w:" + stem(token), self._word_weight))
            padded = f"#{token}#"
            if len(padded) > self._char_ngram:
                for start in range(len(padded) - self._char_ngram + 1):
                    features.append(("c:" + padded[start:start + self._char_ngram], self._ngram_weight))
        return features

    def _bucket(self, feature):
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        index = value % self.dimensions
        sign = 1.0 if (value >> 40) & 1 else -1.0
        return index, sign

    def embed(self, text):
        vector = [0.0] * self.dimensions
        features = self._features(text)
        if not features:
            return vector
        for feature, weight in features:
            index, sign = self._bucket(feature)
            vector[index] += sign * weight
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0.0:
            return vector
        return [value / norm for value in vector]

    def embed_many(self, texts):
        return [self.embed(text) for text in texts]


class SentenceTransformerEmbedder:
    tag = "st1"

    def __init__(self, model_name, dimensions=EMBEDDING_DIMENSIONS):
        self.name = model_name
        self.last_tag = self.tag
        self.dimensions = dimensions
        self._model = None

    def _load(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(self.name)
            produced = model.get_sentence_embedding_dimension()
            if produced != self.dimensions:
                raise ValueError(
                    f"Embedding model {self.name} produces {produced} dimensions, expected {self.dimensions}."
                )
            self._model = model
        return self._model

    def embed(self, text):
        return self.embed_many([text])[0]

    def embed_many(self, texts):
        vectors = self._load().encode(list(texts), normalize_embeddings=True)
        return [list(map(float, vector)) for vector in vectors]


class GeminiEmbeddingEmbedder:
    name = "gemini-embedding-001"
    tag = "gem1"
    FAILURE_COOLDOWN_SECONDS = 60

    def __init__(self, api_key, dimensions=EMBEDDING_DIMENSIONS, timeout_seconds=20, sdk_client=None):
        self.dimensions = dimensions
        self._api_key = api_key
        self._timeout_ms = int(timeout_seconds * 1000)
        self._client = sdk_client
        self._fallback = HashingEmbedder(dimensions=dimensions)
        self.last_tag = self.tag
        self._down_until = 0.0

    def _cooling_down(self):
        return time.monotonic() < self._down_until

    def _sdk(self):
        if self._client is None:
            from google import genai
            from google.genai import types

            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=self._timeout_ms),
            )
        return self._client

    def embed(self, text):
        if self._cooling_down():
            self.last_tag = self._fallback.tag
            return self._fallback.embed(text)
        try:
            from google.genai import types

            response = self._sdk().models.embed_content(
                model=self.name,
                contents=text or "",
                config=types.EmbedContentConfig(
                    task_type="RETRIEVAL_QUERY",
                    output_dimensionality=self.dimensions,
                ),
            )
            vector = self._normalize(response.embeddings[0].values)
            self.last_tag = self.tag
            return vector
        except Exception as error:
            self._log_fallback(error)
            self.last_tag = self._fallback.tag
            return self._fallback.embed(text)

    def embed_many(self, texts):
        contents = list(texts)
        if not contents:
            return []
        if self._cooling_down():
            self.last_tag = self._fallback.tag
            return self._fallback.embed_many(contents)
        try:
            from google.genai import types

            response = self._sdk().models.embed_content(
                model=self.name,
                contents=contents,
                config=types.EmbedContentConfig(
                    task_type="RETRIEVAL_DOCUMENT",
                    output_dimensionality=self.dimensions,
                ),
            )
            embeddings = response.embeddings or []
            if len(embeddings) != len(contents):
                raise ValueError("Gemini returned a different number of embeddings than requested.")
            vectors = [self._normalize(item.values) for item in embeddings]
            self.last_tag = self.tag
            return vectors
        except Exception as error:
            self._log_fallback(error)
            self.last_tag = self._fallback.tag
            return self._fallback.embed_many(contents)

    def _log_fallback(self, error):
        # 429/5xx/timeouts/missing key: deterministic hash embeddings until the provider recovers.
        self._down_until = time.monotonic() + self.FAILURE_COOLDOWN_SECONDS
        status = getattr(error, "code", None)
        if not isinstance(status, int):
            status = getattr(error, "status_code", None)
        logger.warning(
            "gemini_embedding_failed_using_hash status=%s error=%s",
            status if isinstance(status, int) else None,
            type(error).__name__,
        )

    def _normalize(self, values):
        vector = list(map(float, values or []))
        if len(vector) != self.dimensions:
            raise ValueError(
                f"Gemini returned {len(vector)} embedding dimensions; expected {self.dimensions}."
            )
        norm = math.sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector] if norm else vector


def contextual_chunk_text(content, title=None, clinic_id=None):
    """Prepend document metadata so each chunk embeds with its document context."""
    if not title and clinic_id is None:
        return content or ""
    return f"[Doc: {title or 'Untitled'} | Clinic: {clinic_id if clinic_id is not None else '-'}]\n{content or ''}"


def embedder_tag(embedder):
    return getattr(embedder, "last_tag", None) or getattr(embedder, "tag", None) or "unk"


def expected_embedder_tag(embedder):
    return getattr(embedder, "tag", None) or "unk"


def keyword_terms(text, limit=12):
    terms = []
    for token in tokenize(text):
        for term in (token, stem(token)):
            if term and len(term) >= 2 and term not in terms:
                terms.append(term)
    return terms[:limit]


def is_zero_vector(vector):
    return not any(vector)


def build_embedder(backend="hash", model_name=None, dimensions=EMBEDDING_DIMENSIONS, api_key=None,
                   timeout_seconds=20):
    if backend != "sentence-transformers" and api_key:
        return GeminiEmbeddingEmbedder(api_key, dimensions=dimensions, timeout_seconds=timeout_seconds)
    if backend == "gemini":
        # Offline/test fallback: no GEMINI_API_KEY, keep a deterministic local embedder.
        return HashingEmbedder(dimensions=dimensions)
    if backend == "sentence-transformers":
        if importlib.util.find_spec("sentence_transformers") is None:
            return HashingEmbedder(dimensions=dimensions)
        return SentenceTransformerEmbedder(model_name or "sentence-transformers/all-MiniLM-L6-v2", dimensions)
    return HashingEmbedder(dimensions=dimensions)


@dataclass(frozen=True)
class SearchFilters:
    clinic_id: int
    now: Optional[datetime] = None
    top_k: Optional[int] = None

    @classmethod
    def from_value(cls, value):
        if isinstance(value, cls):
            return value
        values = dict(value or {})
        return cls(
            clinic_id=values.get("clinic_id"),
            now=values.get("now"),
            top_k=values.get("top_k"),
        )


@dataclass(frozen=True)
class SearchHit:
    chunk_id: int
    document_id: int
    chunk_index: int
    content: str
    title: str
    version: int
    score: float
    rrf_score: float = 0.0
    matched_by: str = "vector"


class VectorIndexAdapter:
    MAX_TOP_K = 20
    RRF_K = 60
    CANDIDATE_MULTIPLIER = 3
    INDEX_VERSION = "ctx1"

    def __init__(self, chunk_dao, embedder, default_top_k=5):
        self._chunks = chunk_dao
        self._embedder = embedder
        self._default_top_k = default_top_k

    @property
    def expected_ref_suffix(self):
        return f"#{expected_embedder_tag(self._embedder)}:{self.INDEX_VERSION}"

    def upsert(self, chunks, document_id, version, title=None, clinic_id=None):
        chunk_list = list(chunks or [])
        if not chunk_list:
            raise ValidationException("A document must contain text before it can be indexed.")
        try:
            vectors = self._embedder.embed_many(
                [contextual_chunk_text(chunk.content, title, clinic_id) for chunk in chunk_list]
            )
            suffix = f"#{embedder_tag(self._embedder)}:{self.INDEX_VERSION}"
            entries = [
                (
                    chunk.chunk_id,
                    KnowledgeChunk.build_embedding_ref(document_id, version, chunk.chunk_index) + suffix,
                    vector,
                )
                for chunk, vector in zip(chunk_list, vectors)
            ]
            return self._chunks.set_embeddings(entries)
        except DomainException:
            raise
        except Exception as error:
            raise IndexUnavailableException() from error

    def delete_document(self, document_id):
        try:
            return self._chunks.clear_embeddings(document_id)
        except DomainException:
            raise
        except Exception as error:
            raise IndexUnavailableException() from error

    def search(self, query, filters):
        """Hybrid retrieval: pgvector cosine + PostgreSQL keyword ranking fused with RRF."""
        criteria = SearchFilters.from_value(filters)
        if criteria.clinic_id is None:
            raise ValidationException("Knowledge search must be scoped to a clinic.")
        top_k = max(1, min(int(criteria.top_k or self._default_top_k), self.MAX_TOP_K))
        candidates = min(top_k * self.CANDIDATE_MULTIPLIER, 60)
        now = criteria.now or utcnow()
        vector_rows, keyword_rows = [], []
        vector_error = keyword_error = None
        try:
            vector = self._embedder.embed(query or "")
            if not is_zero_vector(vector):
                suffix = f"#{embedder_tag(self._embedder)}:{self.INDEX_VERSION}"
                try:
                    vector_rows = self._chunks.vector_search(vector, criteria.clinic_id, now, candidates,
                                                             ref_suffix=suffix)
                except TypeError:
                    vector_rows = self._chunks.vector_search(vector, criteria.clinic_id, now, candidates)
        except DomainException:
            raise
        except Exception as error:
            vector_error = error
            logger.warning("vector_search_failed error=%s", type(error).__name__)
            self._rollback_quietly()
        keyword_search = getattr(self._chunks, "keyword_search", None)
        terms = keyword_terms(query)
        if terms:  # cross-lingual expansion for the keyword leg of RRF
            terms += [term for term in expansion_terms(query) if term not in terms][:12]
        if callable(keyword_search) and terms:
            try:
                keyword_rows = list(keyword_search(terms, criteria.clinic_id, now, candidates) or [])
            except DomainException:
                raise
            except Exception as error:
                keyword_error = error
                logger.warning("keyword_search_failed error=%s", type(error).__name__)
                self._rollback_quietly()
        if vector_error is not None and (keyword_error is not None or not callable(keyword_search)):
            raise IndexUnavailableException() from vector_error
        return self._fuse(vector_rows, keyword_rows, top_k, len(terms))

    def _rollback_quietly(self):
        try:
            self._chunks.session.rollback()
        except Exception:
            pass

    def _fuse(self, vector_rows, keyword_rows, top_k, term_count):
        fused = {}
        for rank, row in enumerate(vector_rows, start=1):
            entry = fused.setdefault(row.chunk_id, {"row": row, "rrf": 0.0, "score": 0.0, "by": set()})
            entry["rrf"] += 1.0 / (self.RRF_K + rank)
            entry["score"] = max(entry["score"], float(row.score))
            entry["by"].add("vector")
        for rank, row in enumerate(keyword_rows, start=1):
            entry = fused.setdefault(row.chunk_id, {"row": row, "rrf": 0.0, "score": 0.0, "by": set()})
            entry["rrf"] += 1.0 / (self.RRF_K + rank)
            coverage = min(1.0, float(getattr(row, "matched_terms", 1)) / max(1, min(term_count, 4)))
            entry["score"] = max(entry["score"], 0.15 + 0.6 * coverage)
            entry["by"].add("keyword")
        ordered = sorted(fused.values(), key=lambda item: (-item["rrf"], -item["score"], item["row"].chunk_id))
        return [
            SearchHit(
                chunk_id=item["row"].chunk_id,
                document_id=item["row"].document_id,
                chunk_index=item["row"].chunk_index,
                content=item["row"].content,
                title=item["row"].title,
                version=item["row"].version,
                score=round(item["score"], 4),
                rrf_score=round(item["rrf"], 6),
                matched_by="+".join(sorted(item["by"])),
            )
            for item in ordered[:top_k]
        ]
