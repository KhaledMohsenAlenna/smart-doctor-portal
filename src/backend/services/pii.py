"""Redaction of personal identifiers before text leaves the server (LLM providers).

Replaces e-mail addresses, phone numbers (Egyptian and international), Egyptian 14-digit national IDs and payment
card numbers with placeholders. Arabic-Indic digits are recognised too. Clinic operations questions never need
these values to be answered, and the assistant's database tools (which do need the patient's identity) run on the
server and use the signed-in account, never text typed in the chat.
"""
import re

_ARABIC_DIGITS = {0x660 + digit: str(digit) for digit in range(10)} | {0x6F0 + digit: str(digit) for digit in range(10)}

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Egyptian national ID: century digit 2/3, YYMMDD, governorate code, 5 more digits = 14 digits
_NATIONAL_ID = re.compile(r"(?<!\d)[23]\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{7}(?!\d)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
# +20 10 1234 5678, 01012345678, 00201012345678, (02) 2345 6789, +44 20 7946 0958 ...
_PHONE = re.compile(r"(?<![\w])(?:\+|00)?\d[\d\s().-]{6,18}\d(?![\w])")


def _luhn(digits):
    total, parity = 0, len(digits) % 2
    for index, char in enumerate(digits):
        value = int(char)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _card(match):
    digits = re.sub(r"\D", "", match.group(0))
    return "[CARD]" if 13 <= len(digits) <= 19 and _luhn(digits) else match.group(0)


_DATE = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}")


def _phone(match):
    if _DATE.fullmatch(match.group(0).strip()):
        return match.group(0)
    digits = re.sub(r"\D", "", match.group(0))
    # 7+ digits that are not a time / date / price pattern ("10:30", "2026-01-15", "350 EGP")
    return "[PHONE]" if len(digits) >= 8 else match.group(0)


def redact(text):
    if not text:
        return text or ""
    text = text.translate(_ARABIC_DIGITS)
    text = _EMAIL.sub("[EMAIL]", text)
    text = _NATIONAL_ID.sub("[NATIONAL_ID]", text)
    text = _CARD.sub(_card, text)
    text = _PHONE.sub(_phone, text)
    return text


def contains_pii(text):
    return redact(text) != (text or "").translate(_ARABIC_DIGITS)
