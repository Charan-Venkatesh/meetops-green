"""Typed domain errors. REST maps them to HTTP codes, MCP maps them to tool errors."""


class DomainError(Exception):
    """Base class for expected failures; carries an error code and HTTP status."""
    code = "domain_error"
    http_status = 400

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.message = message
        self.details = details

    def as_dict(self) -> dict:
        """JSON body returned to API and MCP clients for this error."""
        return {"error": self.code, "message": self.message, **({"details": self.details} if self.details else {})}


class ValidationError(DomainError):
    """The input is malformed or out of range (HTTP 422)."""
    code, http_status = "validation_error", 422


class NotFoundError(DomainError):
    """The record does not exist or is not visible to the caller (HTTP 404)."""
    code, http_status = "not_found", 404


class ConflictError(DomainError):
    """The request clashes with existing state, such as an overlap or a stale version (HTTP 409)."""
    code, http_status = "conflict", 409


class PermissionDeniedError(DomainError):
    """The caller lacks the required scope or role (HTTP 403)."""
    code, http_status = "permission_denied", 403


class AuthError(DomainError):
    """The bearer token is missing or invalid (HTTP 401)."""
    code, http_status = "unauthenticated", 401


class GuardrailError(DomainError):
    """A database guardrail rejected a query."""
    code, http_status = "guardrail_blocked", 400
