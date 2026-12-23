"""Mobile numbers as E.164 (+201001234567), the form every provider (WhatsApp, Twilio) and the users table use.

Accepted input: Egyptian local numbers (01001234567, 1001234567), 0020 / 0020-prefixed and +20 numbers, any other
international number with + or 00, spaces, dashes, dots and brackets, and Arabic-Indic or Persian digits.
"""
import re

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")
_EG_MOBILE = re.compile(r"^1[0125][0-9]{8}$")   # Egyptian mobile without the trunk 0 / country code
DEFAULT_COUNTRY_CODE = "20"


def normalize_phone(raw, default_country_code=DEFAULT_COUNTRY_CODE):
    """E.164 string, or None when the input is not a plausible mobile number."""
    if raw is None:
        return None
    value = str(raw).translate(_DIGITS).strip()
    value = re.sub(r"[\s\-().\u200f\u200e]", "", value)
    if value.lower().startswith("whatsapp:"):
        value = value[9:]
    if not value or not re.fullmatch(r"\+?[0-9]+", value):
        return None
    if value.startswith("+"):
        candidate = value
    elif value.startswith("00"):
        candidate = "+" + value[2:]
    elif default_country_code == "20" and value.startswith("0") and _EG_MOBILE.match(value[1:]):
        candidate = "+20" + value[1:]
    elif default_country_code == "20" and _EG_MOBILE.match(value):
        candidate = "+20" + value
    elif default_country_code == "20" and value.startswith("20") and _EG_MOBILE.match(value[2:]):
        candidate = "+" + value
    else:
        return None
    if candidate.startswith("+20") and not _EG_MOBILE.match(candidate[3:]):
        return None  # Egyptian numbers must be mobiles (WhatsApp / SMS)
    return candidate if _E164.match(candidate) else None


def looks_like_phone(value):
    return bool(value) and "@" not in value and normalize_phone(value) is not None


def mask_phone(phone):
    """For pages and logs: +20100****567."""
    phone = phone or ""
    return f"{phone[:6]}****{phone[-3:]}" if len(phone) > 9 else "****"
