"""Domain errors raised by services; routers/handlers map them to the API error envelope (architecture §10)."""

from __future__ import annotations

from typing import ClassVar


class DomainError(Exception):
    code: ClassVar[str] = "internal"
    http_status: ClassVar[int] = 500

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidIdError(DomainError):
    code = "invalid_id"
    http_status = 422


class AlreadyTrackedError(DomainError):
    code = "already_tracked"
    http_status = 409


class NotFoundError(DomainError):
    code = "not_found"
    http_status = 404


class InvalidCursorError(DomainError):
    code = "validation_error"
    http_status = 422
