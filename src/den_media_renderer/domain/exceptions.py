"""Pure domain exceptions mapped to HTTP / ProblemDetails statuses by adapters."""


class MediaDomainError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = "media_domain_error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class ValidationDomainError(MediaDomainError):
    def __init__(self, message: str, code: str = "validation_error") -> None:
        super().__init__(message, status_code=400, code=code)


class UnauthorizedDomainError(MediaDomainError):
    def __init__(self, message: str, status_code: int = 401, code: str = "unauthorized") -> None:
        super().__init__(message, status_code=status_code, code=code)


class ForbiddenDomainError(MediaDomainError):
    def __init__(self, message: str, code: str = "forbidden") -> None:
        super().__init__(message, status_code=403, code=code)


class NotFoundDomainError(MediaDomainError):
    def __init__(self, message: str, code: str = "not_found") -> None:
        super().__init__(message, status_code=404, code=code)


class ConflictDomainError(MediaDomainError):
    def __init__(self, message: str, code: str = "idempotency_conflict") -> None:
        super().__init__(message, status_code=409, code=code)


class SemanticValidationDomainError(MediaDomainError):
    def __init__(self, message: str, code: str = "unprocessable_entity") -> None:
        super().__init__(message, status_code=422, code=code)
