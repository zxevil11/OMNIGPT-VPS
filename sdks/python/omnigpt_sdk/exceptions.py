"""Typed exceptions for the OmniGPT Python SDK."""

from __future__ import annotations

from typing import Optional


class OmniGPTError(Exception):
    """Base exception for all OmniGPT SDK errors."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        code: Optional[str] = None,
        request_id: Optional[str] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.request_id = request_id
        self.retry_after = retry_after


class AuthenticationError(OmniGPTError):
    """Raised on HTTP 401 (missing, invalid, disabled, or expired API key)."""


class RateLimitError(OmniGPTError):
    """Raised on HTTP 429 (per-key RPM/daily limit or gateway queue full)."""


class OverloadedError(OmniGPTError):
    """Raised on HTTP 503 (worker pool busy or browser restarting)."""


class APIError(OmniGPTError):
    """Raised on unexpected 4xx/5xx API or network errors."""
