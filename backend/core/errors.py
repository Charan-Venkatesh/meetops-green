"""Typed domain errors. REST maps them to HTTP codes, MCP maps them to tool errors."""


class DomainError(Exception):
    code = "domain_error"
    http_status = 400

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.message = message
        self.details = details

    def as_dict(self) -> dict:
        return {"error": self.code, "message": self.message, **({"details": self.details} if self.details else {})}


class ValidationError(DomainError):
    code, http_status = "validation_error", 422


class NotFoundError(DomainError):
    code, http_status = "not_found", 404


class ConflictError(DomainError):
    code, http_status = "conflict", 409


class PermissionDeniedError(DomainError):
    code, http_status = "permission_denied", 403


class AuthError(DomainError):
    code, http_status = "unauthenticated", 401


class GuardrailError(DomainError):
    """A database guardrail rejected a query."""
    code, http_status = "guardrail_blocked", 400
