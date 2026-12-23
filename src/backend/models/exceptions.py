class DomainException(Exception):
    status_code = 500
    error_code = "INTERNAL_ERROR"
    default_message = "Unexpected error."

    def __init__(self, message=None, details=None):
        self.message = message or self.default_message
        self.details = details or {}
        super().__init__(self.message)


class BadRequestException(DomainException):
    status_code = 400
    error_code = "BAD_REQUEST"
    default_message = "The request is malformed."


class UnauthenticatedException(DomainException):
    status_code = 401
    error_code = "UNAUTHENTICATED"
    default_message = "Authentication is required."


class ForbiddenException(DomainException):
    status_code = 403
    error_code = "FORBIDDEN"
    default_message = "You are not allowed to perform this action."


class AccountLockedException(DomainException):
    status_code = 423
    error_code = "ACCOUNT_LOCKED"
    default_message = "Too many failed attempts. The account is locked for a few minutes."


class NotFoundException(DomainException):
    status_code = 404
    error_code = "NOT_FOUND"
    default_message = "The requested resource was not found."


class ConflictException(DomainException):
    status_code = 409
    error_code = "CONFLICT"
    default_message = "The request conflicts with the current state."


class InvalidStateException(ConflictException):
    error_code = "INVALID_STATE"
    default_message = "The resource is not in a state that allows this action."


class SlotUnavailableException(ConflictException):
    error_code = "SLOT_UNAVAILABLE"
    default_message = "This slot is no longer available."


class AppendOnlyViolationException(ConflictException):
    error_code = "APPEND_ONLY"
    default_message = "Audit events are append-only and cannot be changed or deleted."


class ValidationException(DomainException):
    status_code = 422
    error_code = "VALIDATION_FAILED"
    default_message = "The request data is not valid."


class PolicyViolationException(DomainException):
    status_code = 422
    error_code = "POLICY_VIOLATION"
    default_message = "The request violates a clinic policy."


class ServiceUnavailableException(DomainException):
    status_code = 503
    error_code = "SERVICE_UNAVAILABLE"
    default_message = "A dependent service is temporarily unavailable."


class IndexUnavailableException(ServiceUnavailableException):
    error_code = "INDEX_UNAVAILABLE"
    default_message = "The knowledge index is temporarily unavailable."


class LlmUnavailableException(ServiceUnavailableException):
    error_code = "LLM_UNAVAILABLE"
    default_message = "The assistant model is temporarily unavailable."


class SpeechUnavailableException(ServiceUnavailableException):
    error_code = "SPEECH_UNAVAILABLE"
    default_message = "Voice processing is temporarily unavailable."


class TooManyRequestsException(DomainException):
    status_code = 429
    error_code = "RATE_LIMITED"
    default_message = "Too many requests. Please wait a moment and try again."

    def __init__(self, message=None, retry_after=60):
        self.retry_after = max(1, int(retry_after))
        super().__init__(message, details={"retry_after_seconds": self.retry_after})


class ConsentRequiredException(ForbiddenException):
    error_code = "CONSENT_REQUIRED"
    default_message = "Please review and accept the privacy notice first."
