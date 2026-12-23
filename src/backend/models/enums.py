from enum import Enum


class Role(str, Enum):
    PATIENT = "PATIENT"
    DOCTOR = "DOCTOR"
    CLINIC_ADMIN = "CLINIC_ADMIN"
    SUPPORT = "SUPPORT"


class AccountStatus(str, Enum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    DISABLED = "DISABLED"


class SlotStatus(str, Enum):
    OPEN = "OPEN"
    BOOKED = "BOOKED"
    BLOCKED = "BLOCKED"


class AppointmentStatus(str, Enum):
    BOOKED = "BOOKED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    NO_SHOW = "NO_SHOW"


class NotificationType(str, Enum):
    BOOKED = "BOOKED"
    CANCELLED = "CANCELLED"
    RESCHEDULED = "RESCHEDULED"
    REMINDER = "REMINDER"
    SCHEDULE_CHANGED = "SCHEDULE_CHANGED"


class DeliveryStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


class PublicationStatus(str, Enum):
    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"


class ChatStatus(str, Enum):
    ACTIVE = "ACTIVE"
    HANDOFF = "HANDOFF"
    CLOSED = "CLOSED"


class Sender(str, Enum):
    PATIENT = "PATIENT"
    DOCTOR = "DOCTOR"
    ASSISTANT = "ASSISTANT"
    STAFF = "STAFF"


class HandoffStatus(str, Enum):
    OPEN = "OPEN"
    ASSIGNED = "ASSIGNED"
    RESOLVED = "RESOLVED"


class TokenType(str, Enum):
    VERIFY_EMAIL = "VERIFY_EMAIL"
    RESET_PASSWORD = "RESET_PASSWORD"


class Channel(str, Enum):
    EMAIL = "EMAIL"
    SMS = "SMS"
    WHATSAPP = "WHATSAPP"


class ConflictCause(str, Enum):
    TIME_OFF = "TIME_OFF"
    SLOT_CLOSED = "SLOT_CLOSED"
    HOURS_CHANGED = "HOURS_CHANGED"


class ConflictStatus(str, Enum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"


class BookingChannel(str, Enum):
    ONLINE = "ONLINE"
    PHONE = "PHONE"
    WALK_IN = "WALK_IN"


class Relationship(str, Enum):
    CHILD = "CHILD"
    PARENT = "PARENT"
    SPOUSE = "SPOUSE"
    OTHER = "OTHER"


class WaitlistStatus(str, Enum):
    WAITING = "WAITING"
    OFFERED = "OFFERED"
    BOOKED = "BOOKED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class RecordAccessPolicy(str, Enum):
    PATIENT_AND_TREATING_DOCTOR = "PATIENT_AND_TREATING_DOCTOR"
    PATIENT_ONLY = "PATIENT_ONLY"
    TREATING_DOCTOR_ONLY = "TREATING_DOCTOR_ONLY"


DOMAIN_ENUMS = (
    Role,
    AccountStatus,
    SlotStatus,
    AppointmentStatus,
    NotificationType,
    DeliveryStatus,
    PublicationStatus,
    ChatStatus,
    Sender,
    HandoffStatus,
    TokenType,
    Channel,
)
