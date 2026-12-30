"""
API routes — FastAPI router for ChatGPT interaction.

Endpoints:
  POST /chat              Send a message in the current/new thread
  POST /thread/{id}/chat  Send a message in a specific thread
  POST /thread/new        Start a new conversation
  GET  /threads           List recent threads
  GET  /status            Health check + login status
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from src.api.schemas import (
    ChatRequest,
    ChatResponse,
    ImageInfoResponse,
    StatusResponse,
    ThreadInfo,
    ThreadListResponse,
)
try:
    from src.browser.manager import BrowserManager
    from src.chatgpt.client import ChatGPTClient
    from src.claude.client import ClaudeClient
except (ImportError, OSError):
    BrowserManager = None  # type: ignore
    ChatGPTClient = None  # type: ignore
    ClaudeClient = None  # type: ignore
from src.log import setup_logging

log = setup_logging("api_routes")

from src.api.openai_routes import _get_lock as _get_shared_lock

router = APIRouter()

# Global reference — set by the server on startup
_client = None
_browser = None


def set_client(client: ChatGPTClient | ClaudeClient, browser: BrowserManager) -> None:
    """Called by server.py to inject the client instance."""
    global _client, _browser
    _client = client
    _browser = browser


async def _get_client_async():
    global _client
    if _client is None:
        log.info("Client not ready yet — waiting up to 25s for browser initialization...")
        for _ in range(50):
            if _client is not None:
                return _client
            await asyncio.sleep(0.5)
    if _client is None:
        raise HTTPException(status_code=503, detail="Client not initialized. Check server logs.")
    return _client


def _build_response(result) -> ChatResponse:
    """Convert internal ChatResponse to API ChatResponse with image data."""
    images = [
        ImageInfoResponse(
            url=img.url,
            alt=img.alt,
            local_path=img.local_path,
            prompt_title=img.prompt_title,
        )
        for img in (result.images or [])
    ]
    return ChatResponse(
        message=result.message,
        thread_id=result.thread_id,
        response_time_ms=result.response_time_ms,
        images=images,
        has_images=result.has_images,
    )


# ── Chat ────────────────────────────────────────────────────────


@router.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest) -> ChatResponse:
    """Send a message in the current conversation."""
    client = await _get_client_async()
    log.info(f"POST /chat — {len(req.message)} chars")

    async with _get_shared_lock():
        try:
            result = await client.send_message(req.message)
            return _build_response(result)
        except Exception as e:
            log.error(f"Chat error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


@router.post("/thread/{thread_id}/chat", response_model=ChatResponse)
async def chat_in_thread(thread_id: str, req: ChatRequest) -> ChatResponse:
    """Send a message in a specific thread. Navigates to it first."""
    client = await _get_client_async()
    log.info(f"POST /thread/{thread_id}/chat — {len(req.message)} chars")

    async with _get_shared_lock():
        try:
            # Navigate to the thread if not already there
            current_tid = client._extract_thread_id()
            if current_tid != thread_id:
                await client.navigate_to_thread(thread_id)

            result = await client.send_message(req.message)
            return _build_response(result)
        except Exception as e:
            log.error(f"Thread chat error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


@router.post("/thread/new", response_model=ChatResponse)
async def new_thread(req: ChatRequest) -> ChatResponse:
    """Start a new conversation and send the first message."""
    client = await _get_client_async()
    log.info(f"POST /thread/new — {len(req.message)} chars")

    async with _get_shared_lock():
        try:
            await client.new_chat()
            result = await client.send_message(req.message)
            return _build_response(result)
        except Exception as e:
            log.error(f"New thread error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


# ── Threads ─────────────────────────────────────────────────────


@router.get("/threads", response_model=ThreadListResponse)
async def list_threads() -> ThreadListResponse:
    """List recent conversation threads from the sidebar."""
    client = await _get_client_async()
    log.info("GET /threads")

    async with _get_shared_lock():
        try:
            raw_threads = await client.list_threads()
            threads = [
                ThreadInfo(id=t["id"], title=t["title"], url=t["url"])
                for t in raw_threads
            ]
            return ThreadListResponse(threads=threads)
        except Exception as e:
            log.error(f"Threads list error: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


# ── Status ──────────────────────────────────────────────────────


@router.get("/status", response_model=StatusResponse)
async def status() -> StatusResponse:
    """Instant non-blocking health check — returns cached login status and current thread."""
    try:
        from src.api.server import get_gateway_state
        st = get_gateway_state()
        tid = _client._extract_thread_id() if (_client and hasattr(_client, "_extract_thread_id")) else ""
        return StatusResponse(
            status="ok" if st.get("state") == "ready" else str(st.get("state") or "starting"),
            logged_in=bool(st.get("logged_in", False)),
            current_thread=tid or "",
        )
    except Exception:
        return StatusResponse(status="ok", logged_in=False, current_thread="")
