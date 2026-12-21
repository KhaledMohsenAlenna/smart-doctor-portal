"""Small input checks shared by services. They all raise ValidationException (422)."""
from datetime import date, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..models.exceptions import ValidationException


def required_text(data, field, max_len):
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValidationException(f"'{field}' is required.")
    value = value.strip()
    if len(value) > max_len:
        raise ValidationException(f"'{field}' must be at most {max_len} characters.")
    return value


def optional_text(data, field, max_len):
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationException(f"'{field}' must be text.")
    value = value.strip()
    if len(value) > max_len:
        raise ValidationException(f"'{field}' must be at most {max_len} characters.")
    return value or None


def required_int(data, field):
    value = data.get(field)
    if isinstance(value, bool):
        raise ValidationException(f"'{field}' must be a whole number.")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValidationException(f"'{field}' must be a whole number.")


def as_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def valid_timezone(name):
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationException(f"Unknown time zone '{name}'. Use a name like Africa/Cairo.")
    return name


def parse_hhmm(value, field="time"):
    try:
        hours, minutes = str(value).strip().split(":")[:2]
        return time(int(hours), int(minutes))
    except (TypeError, ValueError):
        raise ValidationException(f"'{field}' must look like HH:MM.")


def parse_iso_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationException("'date' must look like YYYY-MM-DD.")
