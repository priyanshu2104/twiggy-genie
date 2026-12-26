"""Domain-level error hierarchy, mapped to HTTP status codes and structured MCP errors."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    code: str = "ERROR"
    http_status: int = 400

    def __init__(self, message: str, *, code: str | None = None, http_status: int | None = None, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.details = details or {}


class AuthError(AppError):
    code = "UNAUTHORIZED"
    http_status = 401


class ConflictError(AppError):
    code = "CONFLICT"
    http_status = 409


class NotFoundError(AppError):
    code = "NOT_FOUND"
    http_status = 404


class ValidationError(AppError):
    code = "VALIDATION_ERROR"
    http_status = 422


class GuardrailError(AppError):
    """Raised when a hard safety or commerce rule blocks an action."""
    code = "GUARDRAIL_VIOLATION"
    http_status = 400
