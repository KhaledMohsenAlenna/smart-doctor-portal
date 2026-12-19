"""Checks an LLM answer against the retrieved sources before a patient sees it (SD-4).

Returns (text, used_source_indexes), or None when the answer must be thrown away. A rejected
answer is replaced by sentences quoted from the sources, so a failure never shows invented text.
"""
import re

from ..adapters.text_normalizer import is_arabic, normalize, tokens
from .safety_rules import CRISIS, EMERGENCY, MEDICAL, classify

_CITATION = re.compile(r"\[\s*(\d+)\s*\]")
MIN_SUPPORTED_SHARE = 0.5


def _numbers(text):
    return {str(int(number)) for number in re.findall(r"\d+", normalize(text))}


def check_answer(answer, sources):
    cited = {int(number) - 1 for number in _CITATION.findall(normalize_digits(answer))}
    if not cited or not all(0 <= index < len(sources) for index in cited):
        return None                                        # no source, or a source we never sent
    text = re.sub(r"\s+([.,!?؟،])", r"\1", _CITATION.sub("", normalize_digits(answer))).strip()
    if not text or classify(text) in (CRISIS, EMERGENCY, MEDICAL):
        return None                                        # the model drifted into medical content
    evidence = " ".join(sources[index] for index in cited)
    if not _numbers(text) <= _numbers(evidence):
        return None                                        # invented time, price or limit
    said, known = set(tokens(text)), set(tokens(evidence))
    shared = said & known
    same_language = is_arabic(text) == is_arabic(evidence)
    if not shared or (same_language and len(shared) / len(said) < MIN_SUPPORTED_SHARE):
        return None
    return " ".join(text.split()), cited


def normalize_digits(text):
    return (text or "").translate({0x660 + digit: str(digit) for digit in range(10)})
