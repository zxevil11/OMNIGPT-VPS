"""
Zero-dependency sync & async clients for the OmniGPT VPS API Gateway.

Supports:
- One-line chat: `client.chat("Hello")`
- Full OpenAI-style chat completions with metadata (request_id, worker, rate limits)
- Real SSE streaming: `for chunk in client.chat_stream("Write a haiku"): ...`
- Stateful multi-turn `Conversation` helper
- True concurrent requests via `AsyncOmniGPT` + `asyncio.gather(...)`
- Automatic retry with exponential backoff on HTTP 429 / 503
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, AsyncIterator, Iterator, Optional

from .exceptions import (
    APIError,
    AuthenticationError,
    OverloadedError,
    RateLimitError,
)
from .types import ChatCompletion, RateLimitInfo, UsageStats


def _parse_headers(headers: Any) -> tuple[Optional[str], Optional[str], Optional[int], RateLimitInfo]:
    def _get(name: str) -> Optional[str]:
        val = headers.get(name) if headers is not None else None
        return str(val) if val is not None else None

    req_id = _get("X-Request-Id")
    worker = _get("X-OmniGPT-Worker")
    lat_raw = _get("X-OmniGPT-Latency-Ms")
    latency_ms = int(lat_raw) if (lat_raw and lat_raw.isdigit()) else None

    lim_raw = _get("X-RateLimit-Limit-Requests")
    rem_raw = _get("X-RateLimit-Remaining-Requests")
    rl = RateLimitInfo(
        limit=int(lim_raw) if (lim_raw and lim_raw.isdigit()) else None,
        remaining=int(rem_raw) if (rem_raw and rem_raw.isdigit()) else None,
        reset=_get("X-RateLimit-Reset-Requests"),
    )
    return req_id, worker, latency_ms, rl


def _raise_http_error(exc: urllib.error.HTTPError) -> None:
    status = exc.code
    req_id = exc.headers.get("X-Request-Id") if exc.headers else None
    retry_raw = exc.headers.get("Retry-After") if exc.headers else None
    retry_after = float(retry_raw) if (retry_raw and retry_raw.replace(".", "", 1).isdigit()) else None

    raw_body = ""
    code = None
    msg = str(exc)
    try:
        raw_body = exc.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw_body)
        if isinstance(parsed.get("error"), dict):
            msg = parsed["error"].get("message") or msg
            code = parsed["error"].get("code")
        elif "detail" in parsed:
            msg = str(parsed["detail"])
    except Exception:
        if raw_body:
            msg = raw_body[:300]

    kwargs = dict(status_code=status, code=code, request_id=req_id, retry_after=retry_after)
    if status == 401:
        raise AuthenticationError(msg, **kwargs) from exc
    if status == 429:
        raise RateLimitError(msg, **kwargs) from exc
    if status == 503:
        raise OverloadedError(msg, **kwargs) from exc
    raise APIError(msg, **kwargs) from exc


class Conversation:
    """Stateful multi-turn chat helper bound to an OmniGPT client."""

    def __init__(
        self,
        client: "OmniGPT",
        *,
        model: Optional[str] = None,
        system: Optional[str] = None,
    ) -> None:
        self._client = client
        self.model = model or client.default_model
        self.messages: list[dict[str, Any]] = []
        if system:
            self.messages.append({"role": "system", "content": system})

    def ask(self, message: str, **kwargs: Any) -> ChatCompletion:
        self.messages.append({"role": "user", "content": message})
        res = self._client.chat_completions(self.messages, model=self.model, **kwargs)
        self.messages.append({"role": "assistant", "content": res.text})
        return res

    def reset(self) -> None:
        self.messages = [m for m in self.messages if m.get("role") == "system"]


class OmniGPT:
    """Synchronous OmniGPT VPS API client (zero external dependencies)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        default_model: str = "omnigpt-browser",
        timeout: float = 180.0,
        max_retries: int = 2,
    ) -> None:
        raw_url = (base_url or os.getenv("OMNIGPT_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
        if raw_url.endswith("/v1"):
            raw_url = raw_url[:-3]
        self.base_url = raw_url
        self.api_key = api_key or os.getenv("OMNIGPT_API_KEY") or ""
        self.default_model = default_model
        self.timeout = float(timeout)
        self.max_retries = max(0, int(max_retries))

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        h = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "omnigpt-sdk-python/1.0.0",
        }
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            h.update(extra)
        return h

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> tuple[dict[str, Any], Any]:
        url = f"{self.base_url}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, data=body, headers=self._headers(), method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    return data, resp.headers
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < self.max_retries:
                    retry_raw = e.headers.get("Retry-After") if e.headers else None
                    delay = float(retry_raw) if (retry_raw and retry_raw.replace(".", "", 1).isdigit()) else (1.5 * (attempt + 1))
                    time.sleep(min(delay, 15.0))
                    continue
                _raise_http_error(e)
            except urllib.error.URLError as e:
                if attempt < self.max_retries:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raise APIError(f"Connection failed to {url}: {e.reason}") from e
        raise APIError("Request exhausted retries.")

    def health(self) -> dict[str, Any]:
        """Check gateway readiness and live multi-worker pool status."""
        data, _ = self._request_json("GET", "/healthz")
        return data

    def models(self) -> list[dict[str, Any]]:
        """List available model objects from /v1/models."""
        data, _ = self._request_json("GET", "/v1/models")
        return list(data.get("data") or [])

    def usage(self) -> dict[str, Any]:
        """Return API key quota, remaining RPM/daily limits, and worker pool stats."""
        data, _ = self._request_json("GET", "/v1/usage")
        return data

    def chat_completions(
        self,
        messages: list[dict[str, Any]],
        *,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        **extra: Any,
    ) -> ChatCompletion:
        """Send an OpenAI-compatible POST /v1/chat/completions request."""
        payload: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": messages,
            "stream": False,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        payload.update(extra)

        data, headers = self._request_json("POST", "/v1/chat/completions", payload)
        req_id, worker, latency_ms, rl = _parse_headers(headers)
        choices = data.get("choices") or []
        first = choices[0] if choices else {}
        text = ((first.get("message") or {}).get("content") or "").strip()
        u = data.get("usage") or {}
        return ChatCompletion(
            id=str(data.get("id") or ""),
            model=str(data.get("model") or payload["model"]),
            text=text,
            finish_reason=str(first.get("finish_reason") or "stop"),
            usage=UsageStats(
                prompt_tokens=int(u.get("prompt_tokens") or 0),
                completion_tokens=int(u.get("completion_tokens") or 0),
                total_tokens=int(u.get("total_tokens") or 0),
            ),
            request_id=req_id,
            worker=worker,
            latency_ms=latency_ms,
            rate_limit=rl,
            raw=data,
        )

    def chat(
        self,
        prompt: str,
        *,
        system: Optional[str] = None,
        model: Optional[str] = None,
        **extra: Any,
    ) -> ChatCompletion:
        """Convenience one-line chat call."""
        msgs: list[dict[str, Any]] = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        return self.chat_completions(msgs, model=model, **extra)

    def chat_stream(
        self,
        prompt: str | list[dict[str, Any]],
        *,
        system: Optional[str] = None,
        model: Optional[str] = None,
        **extra: Any,
    ) -> Iterator[str]:
        """Stream text chunks from POST /v1/chat/completions (stream=True)."""
        if isinstance(prompt, str):
            msgs: list[dict[str, Any]] = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
        else:
            msgs = prompt

        payload: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": msgs,
            "stream": True,
        }
        payload.update(extra)

        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers({"Accept": "text/event-stream"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data: "):
                        continue
                    chunk_str = line[6:].strip()
                    if chunk_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(chunk_str)
                    except json.JSONDecodeError:
                        continue
                    for ch in chunk.get("choices") or []:
                        delta = ch.get("delta") or {}
                        content = delta.get("content")
                        if content:
                            yield str(content)
        except urllib.error.HTTPError as e:
            _raise_http_error(e)
        except urllib.error.URLError as e:
            raise APIError(f"Stream connection failed: {e.reason}") from e

    def conversation(self, *, system: Optional[str] = None, model: Optional[str] = None) -> Conversation:
        """Create a stateful multi-turn conversation helper."""
        return Conversation(self, model=model, system=system)


class AsyncOmniGPT:
    """Async client for firing true concurrent requests against OmniGPT's multi-tab worker pool."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._sync = OmniGPT(*args, **kwargs)

    async def health(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._sync.health)

    async def models(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._sync.models)

    async def usage(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._sync.usage)

    async def chat_completions(self, messages: list[dict[str, Any]], **kwargs: Any) -> ChatCompletion:
        return await asyncio.to_thread(self._sync.chat_completions, messages, **kwargs)

    async def chat(self, prompt: str, **kwargs: Any) -> ChatCompletion:
        return await asyncio.to_thread(self._sync.chat, prompt, **kwargs)

    async def chat_stream(self, prompt: str | list[dict[str, Any]], **kwargs: Any) -> AsyncIterator[str]:
        chunks = await asyncio.to_thread(lambda: list(self._sync.chat_stream(prompt, **kwargs)))
        for c in chunks:
            yield c
