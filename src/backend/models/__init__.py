from .account import AuthToken, ConfirmationNonce, Session, User
from .actor import Actor
from .appointment import Appointment, Notification
from .audit_event import AuditEvent
from .base import Base, utcnow
from .chat import ChatMessage, ChatSession, HandoffRequest
from .clinic import BookingPolicy, Clinic, Specialty
from .conflict import ScheduleConflict
from .enums import (
    DOMAIN_ENUMS,
    AccountStatus,
    AppointmentStatus,
    Channel,
    ChatStatus,
    ConflictCause,
    ConflictStatus,
    DeliveryStatus,
    HandoffStatus,
    NotificationType,
    PublicationStatus,
    RecordAccessPolicy,
    Role,
    Sender,
    SlotStatus,
    TokenType,
)
from .knowledge import EMBEDDING_DIMENSIONS, KnowledgeChunk, KnowledgeDocument
from .profiles import ClinicAdmin, Doctor, Patient
from .record_reference import RecordReference
from .schedule import AvailabilitySlot, TimeOff, WorkingHours

ENTITY_CLASSES = (
    User,
    Session,
    AuthToken,
    Patient,
    Doctor,
    ClinicAdmin,
    Clinic,
    Specialty,
    BookingPolicy,
    WorkingHours,
    TimeOff,
    AvailabilitySlot,
    Appointment,
    Notification,
    RecordReference,
    KnowledgeDocument,
    KnowledgeChunk,
    ChatSession,
    ChatMessage,
    HandoffRequest,
    AuditEvent,
    ConfirmationNonce,
    ScheduleConflict,
)

__all__ = [
    "Actor",
    "Base",
    "utcnow",
    "ENTITY_CLASSES",
    "DOMAIN_ENUMS",
    "EMBEDDING_DIMENSIONS",
    "User",
    "Session",
    "AuthToken",
    "Patient",
    "Doctor",
    "ClinicAdmin",
    "Clinic",
    "Specialty",
    "BookingPolicy",
    "WorkingHours",
    "TimeOff",
    "AvailabilitySlot",
    "Appointment",
    "Notification",
    "RecordReference",
    "KnowledgeDocument",
    "KnowledgeChunk",
    "ChatSession",
    "ChatMessage",
    "HandoffRequest",
    "AuditEvent",
    "ConfirmationNonce",
    "ScheduleConflict",
    "ConflictCause",
    "ConflictStatus",
    "Role",
    "AccountStatus",
    "SlotStatus",
    "AppointmentStatus",
    "NotificationType",
    "DeliveryStatus",
    "PublicationStatus",
    "ChatStatus",
    "Sender",
    "HandoffStatus",
    "TokenType",
    "Channel",
    "RecordAccessPolicy",
]
