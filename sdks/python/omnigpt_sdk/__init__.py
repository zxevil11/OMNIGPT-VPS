"""Official Python SDK for OmniGPT VPS API Gateway."""

from .client import AsyncOmniGPT, Conversation, OmniGPT
from .exceptions import (
    APIError,
    AuthenticationError,
    OmniGPTError,
    OverloadedError,
    RateLimitError,
)
from .types import ChatCompletion, RateLimitInfo, UsageStats

__all__ = [
    "OmniGPT",
    "AsyncOmniGPT",
    "Conversation",
    "ChatCompletion",
    "RateLimitInfo",
    "UsageStats",
    "OmniGPTError",
    "AuthenticationError",
    "RateLimitError",
    "OverloadedError",
    "APIError",
]
__version__ = "1.0.0"
