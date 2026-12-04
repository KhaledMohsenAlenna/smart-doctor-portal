from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Enum as SqlEnum
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def enum_column_type(enum_class, length=20):
    return SqlEnum(
        enum_class,
        native_enum=False,
        create_constraint=False,
        length=length,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )


def zone_or_utc(name):
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def to_local(value, timezone_name):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).astimezone(zone_or_utc(timezone_name))


def local_to_utc(local_value, timezone_name):
    return local_value.replace(tzinfo=zone_or_utc(timezone_name)).astimezone(timezone.utc).replace(tzinfo=None)
