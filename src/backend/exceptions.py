"""Domain exceptions (design doc, Appendix D "Error rule").
Services raise them; the error handler maps them to HTTP status codes.
"""


class DomainError(Exception):
    status = 500
    code = "INTERNAL_ERROR"

    def __init__(self, message="", code=None):
        super().__init__(message or self.__class__.__name__)
        self.message = message or "Unexpected error"
        if code:
            self.code = code


class ValidationException(DomainError):      # 422 business/validation rule
    status = 422
    code = "VALIDATION_ERROR"


class BadRequestException(DomainError):      # 400 malformed request
    status = 400
    code = "BAD_REQUEST"


class UnauthenticatedException(DomainError):  # 401
    status = 401
    code = "UNAUTHENTICATED"


class ForbiddenException(DomainError):       # 403
    status = 403
    code = "FORBIDDEN"


class NotFoundException(DomainError):        # 404
    status = 404
    code = "NOT_FOUND"


class ConflictException(DomainError):        # 409
    status = 409
    code = "CONFLICT"


class TooManyRequestsException(DomainError):  # 429
    status = 429
    code = "TOO_MANY_REQUESTS"
