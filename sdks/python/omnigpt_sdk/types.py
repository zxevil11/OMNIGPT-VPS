"""Response dataclasses for the OmniGPT Python SDK."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class RateLimitInfo:
    limit: Optional[int] = None
    remaining: Optional[int] = None
    reset: Optional[str] = None


@dataclass
class UsageStats:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class ChatCompletion:
    id: str
    model: str
    text: str
    finish_reason: str = "stop"
    usage: UsageStats = field(default_factory=UsageStats)
    request_id: Optional[str] = None
    worker: Optional[str] = None
    latency_ms: Optional[int] = None
    rate_limit: RateLimitInfo = field(default_factory=RateLimitInfo)
    raw: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return self.text
