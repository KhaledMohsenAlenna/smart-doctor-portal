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
    WHATSAPP = "WHATSAPP"   # a waitlist offer accepted by replying "1"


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


class ConsentPurpose(str, Enum):
    PRIVACY_NOTICE = "PRIVACY_NOTICE"    # the privacy notice was shown and acknowledged
    HEALTH_DATA = "HEALTH_DATA"          # explicit consent to process sensitive (health) data
    EXTERNAL_AI = "EXTERNAL_AI"          # optional: third-party AI providers (possibly abroad) may process questions


class ConsentMethod(str, Enum):
    WEB = "WEB"
    VERBAL_STAFF = "VERBAL_STAFF"        # given by phone / at the desk, recorded by a receptionist
    WHATSAPP = "WHATSAPP"
    OTP = "OTP"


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


class OtpPurpose(str, Enum):
    LOGIN = "LOGIN"                  # sign in with a code (also claims a desk-registered record)
    VERIFY_PHONE = "VERIFY_PHONE"    # prove the mobile number after registration
    REAUTH = "REAUTH"                # re-check identity before export / deletion (accounts without a password)


class PromptKind(str, Enum):
    REMINDER = "REMINDER"            # 1 = confirm, 2 = cancel
    WAITLIST_OFFER = "WAITLIST_OFFER"  # 1 = book the held time, 2 = pass it to the next patient


class ReplyIntent(str, Enum):
    CONFIRM = "CONFIRM"
    CANCEL = "CANCEL"
    OTHER = "OTHER"
