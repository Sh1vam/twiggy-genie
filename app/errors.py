from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    """A business-rule failure with a stable machine-readable code.

    REST turns it into an HTTP error body; the MCP server turns it into an `isError` tool result whose
    text is the same JSON, so an LLM can read `code`, `message` and `next_step` and recover.
    """

    def __init__(self, code: str, message: str, *, status: int = 400, details: dict[str, Any] | None = None,
                 next_step: str | None = None):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.details, self.next_step = details or {}, next_step

    def payload(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            err["details"] = self.details
        if self.next_step:
            err["next_step"] = self.next_step
        return {"error": err}
