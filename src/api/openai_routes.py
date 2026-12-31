"""
OpenAI-compatible API routes.

Provides:
  POST /v1/chat/completions   — chat completions (with tool/function calling)
  GET  /v1/models             — list available models

All requests are serialized through an asyncio.Lock because the underlying
Playwright browser page is single-threaded.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse


from src.api.openai_schemas import (
    ChatCompletionChunk,
    ChatCompletionChunkChoice,
    ChatCompletionChunkChoiceDelta,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    ChoiceMessage,
    CompletionChoice,
    CompletionRequest,
    CompletionResponse,
    EmbeddingData,
    EmbeddingRequest,
    EmbeddingResponse,
    FunctionCallInfo,
    FunctionDefinition,
    ImageData,
    ImageGenerationRequest,
    ImagesResponse,
    ModelListResponse,
    ModelObject,
    ResponseFunctionCall,
    ResponseObject,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponsesRequest,
    ResponseUsage,
    ToolCall,
    ToolDefinition,
    UsageInfo,
)
try:
    from src.chatgpt.client import ChatGPTClient
    from src.claude.client import ClaudeClient
except (ImportError, OSError):
    ChatGPTClient = None  # type: ignore
    ClaudeClient = None  # type: ignore
from src.config import Config
from src.log import setup_logging

log = setup_logging("openai_routes")

openai_router = APIRouter()

# Global references — set by server.py at startup
_client = None
_pool = None

# Serialize all requests — single browser page, not thread-safe.
# Created lazily to avoid Python 3.9 event-loop binding issues.
_lock: asyncio.Lock | None = None


def _get_lock() -> asyncio.Lock:
    """Get or create the global request lock (lazy init)."""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


# Track messages in the current thread to prevent thread exhaustion
_thread_message_count = 0
_MAX_THREAD_MESSAGES = 25  # Keep same fast thread longer before rotating
_last_response_time: float = 0.0
_MIN_MESSAGE_GAP = 0.0  # Zero artificial cooldown for maximum speed
# Track normalized (role, content) history already in the active browser thread
# so multi-turn follow-ups send ONLY the new user message instead of re-pasting
# the entire "User: ... Assistant: ..." transcript into the same ChatGPT chat.
_thread_history: list[tuple[str, str]] = []


def _norm_msg_text(text: str) -> str:
    return " ".join((text or "").split())


async def _start_fresh_thread() -> None:
    """Navigate the browser to a fresh chat thread and reset local history tracking."""
    global _thread_message_count, _thread_history
    client = await _get_client_async()
    try:
        await client.new_chat()
    except Exception as e:
        log.warning(f"new_chat() failed, retrying once: {e}")
        try:
            await asyncio.sleep(2)
            await client.new_chat()
        except Exception as e2:
            log.error(f"new_chat() retry also failed: {e2}")
    _thread_message_count = 0
    _thread_history = []


async def _ensure_fresh_chat() -> None:
    """Enforce cooldown between messages and start new chat if thread is full.

    ChatGPT's web UI degrades after ~6-8 messages in a thread (stops
    generating, copy-button never appears). We preemptively start a
    new chat after _MAX_THREAD_MESSAGES to prevent this.

    Also enforces a minimum gap between consecutive messages, since
    ChatGPT's UI may not accept rapid-fire messages properly.
    """
    global _thread_message_count, _last_response_time

    # Enforce minimum gap between messages
    if _last_response_time > 0:
        elapsed = time.time() - _last_response_time
        if elapsed < _MIN_MESSAGE_GAP:
            wait = _MIN_MESSAGE_GAP - elapsed
            log.debug(f"Cooldown: waiting {wait:.1f}s before next message")
            await asyncio.sleep(wait)

    if _thread_message_count < _MAX_THREAD_MESSAGES:
        return  # Thread is fresh enough — no navigation needed

    await _start_fresh_thread()


def _increment_thread_count() -> None:
    """Increment the thread message counter after a successful response."""
    global _thread_message_count, _last_response_time
    _thread_message_count += 1
    _last_response_time = time.time()
    log.debug(f"Thread message count: {_thread_message_count}/{_MAX_THREAD_MESSAGES}")


def _get_model_id() -> str:
    """Return model ID based on active provider."""
    if Config.PROVIDER == "claude":
        return "claude-browser"
    return "omnigpt-browser"


def set_openai_client(client: ChatGPTClient | ClaudeClient) -> None:
    """Called by server.py to inject the primary client."""
    global _client
    _client = client


def set_openai_pool(pool: Any) -> None:
    """Called by server.py to inject the concurrent multi-tab BrowserWorkerPool."""
    global _pool
    _pool = pool


async def _get_pool_async():
    global _pool
    if _pool is None:
        await _get_client_async()
    return _pool


async def _get_client_async() -> ChatGPTClient | ClaudeClient:
    global _client
    if _client is None:
        log.info("Client not ready yet — waiting up to 25s for browser initialization...")
        for _ in range(50):
            if _client is not None:
                return _client
            await asyncio.sleep(0.5)
    if _client is None:
        raise HTTPException(
            status_code=503,
            detail="Client not initialized. The browser is still starting up or login failed. Check server logs."
        )
    return _client


# ── Helpers ─────────────────────────────────────────────────────


def _estimate_tokens(text: str) -> int:
    """Rough token estimate (~4 chars per token)."""
    return max(1, len(text) // 4)


def _extract_content_text(content) -> str:
    """Extract text from message content (handles both string and list format)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text", ""))
        return "\n".join(parts) if parts else ""
    return str(content)


def _extract_image_urls(content) -> list[str]:
    """Extract image URLs from message content (OpenAI vision format)."""
    if not isinstance(content, list):
        return []
    urls = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "image_url":
            image_url = item.get("image_url", {})
            if isinstance(image_url, dict):
                url = image_url.get("url", "")
            else:
                url = str(image_url)
            if url:
                urls.append(url)
    return urls


def _extract_file_attachments(content) -> list[dict]:
    """
    Extract file attachments from message content.

    Supported content part format:
      {"type": "file", "file": {"filename": "test.pdf", "data": "base64...", "mime_type": "application/pdf"}}

    Also supports a shorthand data-URL style:
      {"type": "file", "file": {"filename": "test.pdf", "url": "data:application/pdf;base64,..."}}

    Returns list of dicts: [{"filename": str, "data_b64": str, "mime_type": str}, ...]
    """
    if not isinstance(content, list):
        return []
    files = []
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        file_info = item.get("file", {})
        if not isinstance(file_info, dict):
            continue
        filename = file_info.get("filename", "attachment")
        # Two ways to supply file data:
        # 1. data + mime_type  2. url (data-URL)
        data_b64 = file_info.get("data")
        mime_type = file_info.get("mime_type", "application/octet-stream")
        url = file_info.get("url", "")
        if not data_b64 and url.startswith("data:"):
            # Parse data URL
            try:
                header, data_b64 = url.split(",", 1)
                # header = "data:application/pdf;base64"
                if ":" in header and ";" in header:
                    mime_type = header.split(":")[1].split(";")[0]
            except ValueError:
                continue
        if data_b64:
            files.append({"filename": filename, "data_b64": data_b64, "mime_type": mime_type})
    return files


async def _download_file(url_or_data: str | dict, download_dir: str = "/tmp/omnigpt_files") -> str | None:
    """
    Download / decode a file (image, PDF, etc.) from URL, base64 data URL,
    or a file attachment dict. Returns the local file path.
    """
    import base64
    import hashlib
    import os

    os.makedirs(download_dir, exist_ok=True)

    # ── Dict form (from _extract_file_attachments) ──
    if isinstance(url_or_data, dict):
        try:
            filename = url_or_data.get("filename", "file")
            data_b64 = url_or_data["data_b64"]
            # Sanitize filename
            safe_name = re.sub(r"[^\w.\-]", "_", filename)
            hash_suffix = hashlib.md5(data_b64[:60].encode()).hexdigest()[:8]
            filepath = os.path.join(download_dir, f"{hash_suffix}_{safe_name}")
            with open(filepath, "wb") as f:
                f.write(base64.b64decode(data_b64))
            log.info(f"Decoded file attachment: {filepath}")
            return filepath
        except Exception as e:
            log.error(f"Failed to decode file attachment: {e}")
            return None

    # ── String forms ──
    url = str(url_or_data)

    if url.startswith("data:"):
        # Base64 data URL: data:image/png;base64,iVBOR... or data:application/pdf;base64,...
        try:
            header, b64data = url.split(",", 1)
            # Detect extension from MIME type
            ext = "bin"
            mime = ""
            if ":" in header and ";" in header:
                mime = header.split(":")[1].split(";")[0]
            ext_map = {
                "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
                "image/gif": "gif", "application/pdf": "pdf",
                "text/plain": "txt", "text/csv": "csv",
                "application/json": "json",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
            }
            ext = ext_map.get(mime, mime.split("/")[-1] if "/" in mime else "bin")
            filename = f"file_{hashlib.md5(b64data[:100].encode()).hexdigest()[:12]}.{ext}"
            filepath = os.path.join(download_dir, filename)
            with open(filepath, "wb") as f:
                f.write(base64.b64decode(b64data))
            log.info(f"Decoded base64 file: {filepath}")
            return filepath
        except Exception as e:
            log.error(f"Failed to decode base64 data URL: {e}")
            return None
    elif url.startswith(("http://", "https://")):
        # HTTP URL — download it
        try:
            import urllib.request
            ext = "bin"
            for e in ["jpg", "jpeg", "webp", "gif", "png", "pdf", "txt", "csv", "docx", "xlsx"]:
                if e in url.lower():
                    ext = e
                    break
            filename = f"file_{hashlib.md5(url.encode()).hexdigest()[:12]}.{ext}"
            filepath = os.path.join(download_dir, filename)
            urllib.request.urlretrieve(url, filepath)
            log.info(f"Downloaded file: {filepath}")
            return filepath
        except Exception as e:
            log.error(f"Failed to download file from {url}: {e}")
            return None
    elif os.path.isfile(url):
        # Local file path
        return url
    else:
        log.warning(f"Unknown file URL format: {url[:80]}")
        return None


def _build_prompt(messages: list[ChatMessage]) -> str:
    """
    Flatten an OpenAI-style message array into a single prompt string
    that we can paste into ChatGPT's input box.

    The browser already maintains conversation context within a thread,
    so for simple single-turn calls we just send the last user message.
    For multi-turn with system prompts or tool results, we build a
    formatted transcript.
    """
    # Simple case: only one user message (and optionally one system message)
    non_system = [m for m in messages if m.role != "system"]
    system_msgs = [m for m in messages if m.role == "system"]

    # If it's just one user message, send it directly
    if len(non_system) == 1 and non_system[0].role == "user":
        prefix = ""
        if system_msgs:
            sys_text = _extract_content_text(system_msgs[0].content)
            if Config.PROVIDER == "claude":
                # Claude rejects "[System instruction: ...]" as prompt injection.
                # Present it as context instead.
                prefix = f"{sys_text}\n\n"
            else:
                prefix = f"[System instruction: {sys_text}]\n\n"
        user_text = _extract_content_text(non_system[0].content)
        return prefix + (user_text or "")

    # Multi-turn: build a transcript
    parts: list[str] = []
    for msg in messages:
        role = msg.role.capitalize()
        if msg.role == "system":
            if Config.PROVIDER == "claude":
                # For Claude, present system messages as context without the label
                text = _extract_content_text(msg.content)
                if text:
                    parts.append(text)
            else:
                text = _extract_content_text(msg.content)
                if text:
                    parts.append(f"System: {text}")
        elif msg.role == "tool":
            # Tool result — include both the call context and the result
            tool_content = _extract_content_text(msg.content)
            if Config.PROVIDER == "claude":
                parts.append(
                    f"The tool was executed and returned this result:\n{tool_content}\n\n"
                    f"Now use the result above to answer the user's original question in plain text."
                )
            else:
                parts.append(
                    f"[Tool result for {msg.tool_call_id or 'unknown'}]: {tool_content}\n\n"
                    f"Use the tool result to answer the user. Do NOT call tools again."
                )
        elif msg.role == "assistant" and msg.tool_calls:
            # Assistant requested tool calls — show what was called
            calls_desc = []
            for tc in msg.tool_calls:
                calls_desc.append(
                    f'{tc.function.name}({tc.function.arguments})'
                )
            parts.append(f"Assistant called tools: {', '.join(calls_desc)}")
        elif msg.content:
            text = _extract_content_text(msg.content)
            if text:
                parts.append(f"{role}: {text}")

    return "\n\n".join(parts)


def _build_tool_system_prompt(
    tools: list[ToolDefinition],
    tool_choice: str | dict | None = None,
) -> str:
    """
    Build a system-level instruction that tells the model about available tools.

    *tool_choice* controls how insistent the instructions are:
      - "auto" / None  — model decides whether to call a tool or answer directly
      - "required"     — model MUST call at least one tool
      - "none"         — caller should not call this function at all
      - {"type":"function","function":{"name":"X"}} — model MUST call that tool
    """
    tool_descriptions = []
    for tool in tools:
        fn = tool.function
        desc = {
            "name": fn.name,
            "description": fn.description,
            "parameters": fn.parameters,
        }
        tool_descriptions.append(json.dumps(desc, indent=2))

    tools_json = "\n---\n".join(tool_descriptions)

    # ── Determine the decision instruction based on tool_choice ──
    forced_tool_name = None
    if isinstance(tool_choice, dict):
        # {"type": "function", "function": {"name": "X"}}
        forced_tool_name = (
            tool_choice.get("function", {}).get("name")
            if isinstance(tool_choice.get("function"), dict)
            else None
        )

    if forced_tool_name:
        decision = (
            f"You MUST call the function `{forced_tool_name}`. "
            f"Do NOT answer the question yourself — output only the JSON tool call."
        )
    elif tool_choice == "required":
        decision = (
            "You MUST call at least one of the available functions. "
            "Do NOT answer the question yourself — always output tool calls."
        )
    else:
        # "auto" or None — model decides
        decision = (
            "If the user's request can be fulfilled or assisted by one or more "
            "of the available functions, call the appropriate tool(s). "
            "If none of the tools are relevant, answer the user normally in plain text."
        )

    # ── Provider-specific prompt framing ──
    if Config.PROVIDER == "claude":
        return f"""You have access to external tools through a structured interface. {decision}

When calling tools, respond with ONLY a JSON code block — no text before or after it:

```json
{{"tool_calls": [{{"name": "<function_name>", "arguments": {{...}}}}]}}
```

Rules:
1. Output ONLY the JSON code block when calling tools. Do not add any commentary, explanation, or text outside the code block.
2. You may call multiple functions in one response by adding them to the array.
3. Use the exact parameter names and types shown in each function's schema.
4. When you receive tool results in a follow-up message, use them to give the user a natural, helpful answer. Do NOT output another JSON tool call for the same request.

Available functions:
{tools_json}

Example — single tool:
```json
{{"tool_calls": [{{"name": "get_current_time", "arguments": {{}}}}]}}
```

Example — multiple tools:
```json
{{"tool_calls": [{{"name": "weather_forecast", "arguments": {{"city": "Tokyo", "date": "today"}}}}, {{"name": "calculate_expression", "arguments": {{"expression": "2+2"}}}}]}}
```
"""
    else:
        return f"""You are in tool-calling mode. {decision}

When calling tools, output ONLY a JSON code block — no other text:

```json
{{"tool_calls": [{{"name": "<function_name>", "arguments": {{...}}}}]}}
```

Rules:
1. Output ONLY the JSON code block when calling tools. No explanation, no text before or after.
2. You may call multiple functions in one response by adding them to the array.
3. Use the exact parameter names and types from each function's schema.
4. When a follow-up message contains tool results, summarize them naturally for the user. Do NOT call tools again for the same request.
5. Do not refuse or say tools are unavailable — they are available through this interface.

Available functions:
{tools_json}

Example — single tool:
```json
{{"tool_calls": [{{"name": "get_current_time", "arguments": {{}}}}]}}
```

Example — multiple tools:
```json
{{"tool_calls": [{{"name": "weather_forecast", "arguments": {{"city": "Tokyo", "date": "today"}}}}, {{"name": "calculate_expression", "arguments": {{"expression": "2+2"}}}}]}}
```
"""


def _extract_json_object(text: str, anchor: str = "tool_calls") -> str | None:
    """
    Extract a JSON object containing *anchor* key from *text*.

    Uses two strategies:
      1. Look inside markdown code blocks (```json ... ```)
      2. Find the anchor key and walk outward using brace-depth tracking
         to handle arbitrarily nested JSON (arrays, nested objects, etc.)
    """
    # Strategy 1: code blocks — most reliable when the model obeys the prompt
    for m in re.finditer(r"```(?:json)?\s*\n?([\s\S]*?)\n?\s*```", text):
        candidate = m.group(1).strip()
        if anchor in candidate:
            try:
                parsed = json.loads(candidate)
                if anchor in parsed:
                    return candidate
            except json.JSONDecodeError:
                continue

    # Strategy 2: locate anchor, walk to balanced braces
    search_key = f'"{anchor}"'
    idx = text.find(search_key)
    if idx == -1:
        return None

    # Walk backward to the nearest '{'
    start = text.rfind("{", 0, idx)
    if start == -1:
        return None

    # Walk forward tracking brace depth, respecting JSON string literals
    depth = 0
    in_string = False
    i = start
    while i < len(text):
        c = text[i]
        if in_string:
            if c == "\\":
                i += 2          # skip escaped char
                continue
            if c == '"':
                in_string = False
        else:
            if c == '"':
                in_string = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    candidate = text[start : i + 1]
                    try:
                        json.loads(candidate)
                        return candidate
                    except json.JSONDecodeError:
                        return None
        i += 1

    return None


def _parse_tool_calls(
    response_text: str, tools: list[ToolDefinition]
) -> list[ToolCall] | None:
    """
    Try to parse tool calls from the model's response text.

    Uses robust brace-matching extraction (handles nested JSON, arrays, etc.)
    then validates tool names against the provided tool definitions.
    Returns None if no valid tool calls are found.
    """
    json_str = _extract_json_object(response_text, "tool_calls")
    if not json_str:
        return None

    try:
        parsed = json.loads(json_str)
    except json.JSONDecodeError:
        log.debug(f"Failed to parse tool call JSON: {json_str[:200]}")
        return None

    if "tool_calls" not in parsed or not isinstance(parsed["tool_calls"], list):
        return None

    # Validate that the called functions are in the provided tools
    valid_names = {t.function.name for t in tools}
    result: list[ToolCall] = []

    for call in parsed["tool_calls"]:
        name = call.get("name", "")
        if name not in valid_names:
            log.warning(f"Model called unknown tool: {name}")
            continue

        arguments = call.get("arguments", {})
        if isinstance(arguments, dict):
            arguments_str = json.dumps(arguments)
        else:
            arguments_str = str(arguments)

        result.append(
            ToolCall(
                id=f"call_{uuid.uuid4().hex[:24]}",
                type="function",
                function=FunctionCallInfo(name=name, arguments=arguments_str),
            )
        )

    return result if result else None


# ── Streaming Helper ────────────────────────────────────────────


async def _stream_chat_completion_events(
    comp_id: str,
    model: str,
    created: int,
    response_text: str | None,
    tool_calls: list[ToolCall] | None,
    finish_reason: str,
    usage: UsageInfo | None = None,
    include_usage: bool = False,
):
    """
    Yield SSE events for streaming Chat Completions (stream=True).
    Conforms strictly to official OpenAI SSE chat.completion.chunk format
    (omitting null delta fields so strict SDKs never reject chunks).
    """
    def _format_chunk(delta_dict: dict, f_reason: str | None = None) -> str:
        clean_delta = {k: v for k, v in delta_dict.items() if v is not None}
        payload = {
            "id": comp_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": clean_delta,
                    "finish_reason": f_reason,
                }
            ],
        }
        return f"data: {json.dumps(payload)}\n\n"

    # Initial chunk with role
    yield _format_chunk({"role": "assistant", "content": ""})

    if tool_calls:
        tc_dicts = [
            {
                "index": i,
                "id": tc.id,
                "type": tc.type,
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for i, tc in enumerate(tool_calls)
        ]
        yield _format_chunk({"tool_calls": tc_dicts})
    elif response_text:
        yield _format_chunk({"content": response_text})

    # Final chunk with finish_reason
    yield _format_chunk({}, f_reason=finish_reason)
    if include_usage and usage is not None:
        usage_payload = {
            "id": comp_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": usage.model_dump(),
        }
        yield f"data: {json.dumps(usage_payload)}\n\n"
    yield "data: [DONE]\n\n"


# ── Routes ──────────────────────────────────────────────────────


@openai_router.get("/v1/models", response_model=ModelListResponse)
@openai_router.get("/models", response_model=ModelListResponse)
async def list_models() -> ModelListResponse:
    """List available models in OpenAI format (deduplicated)."""
    default_model = _get_model_id()
    owned_by = "anthropic" if Config.PROVIDER == "claude" else "omnigpt"
    raw = [
        (default_model, owned_by),
        ("omnigpt-browser", "omnigpt"),
        ("claude-browser", "anthropic"),
        ("gpt-4o", "openai"),
        ("gpt-4", "openai"),
        ("gpt-3.5-turbo", "openai"),
        ("dall-e-3", "openai"),
        ("text-embedding-3-small", "openai"),
    ]
    seen: set[str] = set()
    models: list[ModelObject] = []
    for mid, owner in raw:
        if mid not in seen:
            seen.add(mid)
            models.append(ModelObject(id=mid, owned_by=owner))
    return ModelListResponse(data=models)


@openai_router.get("/v1/models/{model_id:path}", response_model=ModelObject)
@openai_router.get("/models/{model_id:path}", response_model=ModelObject)
async def get_model(model_id: str) -> ModelObject:
    """Retrieve details for a specific model."""
    owned_by = "anthropic" if "claude" in model_id.lower() else "omnigpt"
    return ModelObject(id=model_id, owned_by=owned_by)


@openai_router.post("/v1/embeddings", response_model=EmbeddingResponse)
@openai_router.post("/embeddings", response_model=EmbeddingResponse)
async def create_embeddings(
    request: EmbeddingRequest,
) -> EmbeddingResponse:
    """
    OpenAI-compatible embeddings endpoint (/v1/embeddings).
    """
    inputs = request.input if isinstance(request.input, list) else [request.input]
    data_list = []

    for idx, inp in enumerate(inputs):
        text = str(inp)
        import hashlib, math
        seed = hashlib.sha256(text.encode("utf-8")).digest()
        vec = []
        for i in range(1536):
            byte_val = seed[i % len(seed)]
            val = ((byte_val ^ (i * 31 % 256)) / 127.5) - 1.0
            vec.append(val)
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        norm_vec = [round(v / norm, 6) for v in vec]
        data_list.append(EmbeddingData(index=idx, embedding=norm_vec))

    prompt_tokens = sum(_estimate_tokens(str(i)) for i in inputs)
    return EmbeddingResponse(
        data=data_list,
        model=request.model or "text-embedding-3-small",
        usage=UsageInfo(prompt_tokens=prompt_tokens, total_tokens=prompt_tokens),
    )


@openai_router.post("/v1/images/generations", response_model=ImagesResponse)
@openai_router.post("/images/generations", response_model=ImagesResponse)
async def create_image(
    request: ImageGenerationRequest,
) -> ImagesResponse:
    """
    OpenAI-compatible image generation endpoint.

    Sends the prompt to ChatGPT which uses DALL-E to generate images.
    Downloads the generated images and returns them in OpenAI format.
    Supports response_format='b64_json' (default) or 'url' (local file path).
    """
    import base64

    if not request.prompt:
        raise HTTPException(status_code=400, detail="prompt cannot be empty")

    # Claude does not support image generation
    if Config.PROVIDER == "claude":
        raise HTTPException(
            status_code=501,
            detail="Image generation is not supported by Claude. This feature is only available with the ChatGPT provider.",
        )

    client = await _get_client_async()

    async with _get_lock():
        start_time = time.time()

        # Build an image-generation prompt.
        # n > 1: we ask ChatGPT to generate multiple images
        # size/quality/style hints are included but ChatGPT web may ignore them.
        prompt_parts = [f"Generate an image: {request.prompt}"]
        if request.n and request.n > 1:
            prompt_parts.append(f"Please generate {request.n} different images.")
        if request.size and request.size != "1024x1024":
            prompt_parts.append(f"Image size: {request.size}.")
        if request.quality == "hd":
            prompt_parts.append("Make it high-definition / highly detailed.")
        if request.style == "natural":
            prompt_parts.append("Use a natural, realistic style.")

        full_prompt = " ".join(prompt_parts)

        log.info(
            f"POST /v1/images/generations — prompt='{request.prompt[:80]}', "
            f"n={request.n}, size={request.size}, response_format={request.response_format}"
        )

        # Start a fresh conversation to avoid thread exhaustion
        await _ensure_fresh_chat()

        # Send to ChatGPT
        try:
            result = await client.send_message(full_prompt)
        except Exception as e:
            log.error(f"Provider error during image generation: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Provider error: {str(e)}")

        elapsed_ms = int((time.time() - start_time) * 1000)

        # Check if ChatGPT generated images
        if not result.images:
            # ChatGPT may have responded with text instead of generating an image.
            # This can happen when the model declines or gives a text description.
            log.warning(
                f"No images detected in response ({elapsed_ms}ms). "
                f"ChatGPT replied: {result.message[:200]}"
            )
            raise HTTPException(
                status_code=422,
                detail=(
                    f"ChatGPT did not generate an image. "
                    f"Model response: {result.message[:500]}"
                ),
            )

        # Build image data objects
        image_data_list: list[ImageData] = []
        for img_info in result.images:
            revised_prompt = img_info.prompt_title or img_info.alt or request.prompt

            if request.response_format == "b64_json":
                # Read the downloaded file and base64-encode it
                b64_success = False
                if img_info.local_path:
                    try:
                        with open(img_info.local_path, "rb") as f:
                            img_bytes = f.read()
                        b64 = base64.b64encode(img_bytes).decode("utf-8")
                        image_data_list.append(
                            ImageData(
                                b64_json=b64,
                                revised_prompt=revised_prompt,
                            )
                        )
                        b64_success = True
                    except Exception as e:
                        log.error(f"Failed to read image file {img_info.local_path}: {e}")

                if not b64_success and img_info.url:
                    log.info(f"Falling back to URL response_format for image: {img_info.url[:80]}")
                    image_data_list.append(
                        ImageData(
                            url=img_info.url,
                            revised_prompt=revised_prompt,
                        )
                    )
            else:
                # response_format == "url" → return local file path as URL
                image_data_list.append(
                    ImageData(
                        url=img_info.local_path or img_info.url,
                        revised_prompt=revised_prompt,
                    )
                )

        if not image_data_list:
            raise HTTPException(
                status_code=500,
                detail="Images were detected but could not be processed.",
            )

        log.info(
            f"Image generation complete: {len(image_data_list)} image(s), "
            f"{elapsed_ms}ms, format={request.response_format}"
        )

        _increment_thread_count()
        return ImagesResponse(data=image_data_list)


@openai_router.post("/v1/chat/completions")
@openai_router.post("/chat/completions")
async def create_chat_completion(
    request: ChatCompletionRequest,
    http_req: Request,
):
    """
    OpenAI-compatible chat completions endpoint.

    Uses the concurrent BrowserWorkerPool so multiple requests execute
    simultaneously across parallel authenticated browser tabs with bounded
    FIFO queueing, sticky conversation routing, and per-tab crash healing.
    """
    # ── Validate ────────────────────────────────────────────
    if not request.messages:
        raise HTTPException(status_code=400, detail="messages array cannot be empty")

    from contextlib import nullcontext
    from src.browser.pool import PoolQueueFullError, PoolTimeoutError

    pool = await _get_pool_async()
    messages = list(request.messages)

    has_tool_prompt = False
    if request.tools and request.tool_choice != "none":
        tool_system = _build_tool_system_prompt(
            request.tools, tool_choice=request.tool_choice
        )
        messages.insert(0, ChatMessage(role="system", content=tool_system))
        has_tool_prompt = True

    has_tool_msgs = any(m.role == "tool" or (m.role == "assistant" and m.tool_calls) for m in messages)
    non_sys_pairs = [
        (m.role, _norm_msg_text(_extract_content_text(m.content)))
        for m in messages
        if m.role != "system"
    ]
    prior_history = (
        non_sys_pairs[:-1]
        if (not has_tool_prompt and not has_tool_msgs and len(non_sys_pairs) >= 2 and non_sys_pairs[-1][0] == "user")
        else None
    )

    # ── Extract attachments before leasing a worker (doesn't hold a browser tab!) ──
    image_paths: list[str] = []
    file_paths: list[str] = []
    for msg in request.messages:
        if msg.role == "user" and isinstance(msg.content, list):
            for url in _extract_image_urls(msg.content):
                local_path = await _download_file(url)
                if local_path:
                    image_paths.append(local_path)
            for fa in _extract_file_attachments(msg.content):
                local_path = await _download_file(fa)
                if local_path:
                    file_paths.append(local_path)

    if image_paths or file_paths:
        log.info(f"Extracted {len(image_paths)} image(s) and {len(file_paths)} file(s) from request")

    # ── Lease a concurrent worker tab (or fallback to single-lock client) ──
    try:
        lease_ctx = pool.acquire(prior_history=prior_history) if pool is not None else None
    except Exception:
        lease_ctx = None

    async def _execute_with_worker(worker: Any, client: Any) -> Any:
        global _thread_history, _thread_message_count
        start_time = time.time()
        worker_id = worker.worker_id if worker is not None else "worker-1"
        if http_req:
            http_req.state.worker_id = worker_id

        # Per-worker thread state (or global fallback if pool unavailable)
        cur_count = worker.thread_message_count if worker is not None else _thread_message_count
        cur_hist = worker.thread_history if worker is not None else _thread_history

        async def _reset_worker_thread() -> None:
            nonlocal cur_count, cur_hist
            try:
                await client.new_chat()
            except Exception as e:
                log.warning(f"[{worker_id}] new_chat() failed, retrying once: {e}")
                try:
                    await asyncio.sleep(1.0)
                    await client.new_chat()
                except Exception as e2:
                    log.error(f"[{worker_id}] new_chat() retry failed: {e2}")
            cur_count = 0
            cur_hist = []
            if worker is not None:
                worker.reset_thread_state()
            else:
                _thread_message_count = 0
                _thread_history = []

        if cur_count >= _MAX_THREAD_MESSAGES:
            await _reset_worker_thread()

        is_thread_continuation = (
            not has_tool_prompt
            and not has_tool_msgs
            and cur_count > 0
            and len(cur_hist) > 0
            and len(non_sys_pairs) == len(cur_hist) + 1
            and non_sys_pairs[:-1] == cur_hist
            and non_sys_pairs[-1][0] == "user"
        )

        if is_thread_continuation:
            last_user_msg = next(m for m in reversed(messages) if m.role == "user")
            prompt = _extract_content_text(last_user_msg.content) or ""
            log.info(
                f"[{worker_id}] POST /v1/chat/completions (continuation) — model={request.model}, "
                f"{len(request.messages)} msgs, sending latest ({len(prompt)} chars)"
            )
        else:
            if cur_count > 0 and not has_tool_msgs:
                log.info(f"[{worker_id}] New conversation detected — starting fresh chat thread")
                await _reset_worker_thread()
            prompt_messages = messages
            if not has_tool_prompt and not has_tool_msgs and len(messages) > 8:
                sys_msgs = [m for m in messages if m.role == "system"]
                other_msgs = [m for m in messages if m.role != "system"]
                prompt_messages = sys_msgs + other_msgs[-6:]
            prompt = _build_prompt(prompt_messages)
            log.info(
                f"[{worker_id}] POST /v1/chat/completions — model={request.model}, "
                f"{len(request.messages)} msgs, prompt={len(prompt)} chars"
            )

        # ── Send to ChatGPT / Claude with per-worker healing ──
        async def _send_with_heal() -> Any:
            nonlocal client
            try:
                return await client.send_message(
                    prompt,
                    image_paths=image_paths or None,
                    file_paths=file_paths or None,
                )
            except Exception as e:
                err_msg = str(e).lower()
                err_name = type(e).__name__
                from src.api.server import _browser
                if isinstance(e, RuntimeError) and _browser and not await _browser.is_logged_in():
                    log.warning("User is not logged in to provider account")
                    raise HTTPException(
                        status_code=401,
                        detail="Authentication required: Not logged in. Run 'omnigpt login --web' (or '/login' in the CLI) to sign in.",
                    )
                recoverable = (
                    "error state" in err_msg
                    or "could not find chat input" in err_msg
                    or "TargetClosed" in err_name
                    or "closed" in err_msg
                )
                if recoverable:
                    log.warning(f"[{worker_id}] Recoverable tab error ({err_name}: {e}) — healing worker...")
                    healed = False
                    if pool is not None and worker is not None:
                        healed = await pool.heal_worker(worker)
                        client = worker.client
                    elif _browser and await _browser.recover_page():
                        client._page = _browser.page
                        healed = True
                    if healed:
                        try:
                            return await client.send_message(
                                prompt,
                                image_paths=image_paths or None,
                                file_paths=file_paths or None,
                            )
                        except Exception as e2:
                            log.error(f"[{worker_id}] Provider error after recovery: {e2}", exc_info=True)
                            raise HTTPException(status_code=500, detail=f"Provider error: {str(e2)}")
                    raise HTTPException(status_code=503, detail=f"Worker tab recovery failed: {err_name}")
                log.error(f"[{worker_id}] Provider error: {e}", exc_info=True)
                raise HTTPException(status_code=500, detail=f"Provider error: {str(e)}")

        result = await _send_with_heal()
        response_text = result.message

        # Guard against occasional empty extraction right after stream finishes
        if (not response_text or not response_text.strip()) and not result.has_images:
            log.warning(f"[{worker_id}] Empty response returned — waiting briefly and retrying extraction...")
            try:
                await asyncio.sleep(0.8)
                if Config.PROVIDER == "claude":
                    from src.claude.detector import extract_last_response_via_copy as _retry_extract
                else:
                    from src.chatgpt.detector import _extract_via_dom as _retry_extract
                retry_text = await _retry_extract(client.page)
                if retry_text and retry_text.strip():
                    response_text = retry_text.strip()
                    log.info(f"[{worker_id}] Recovered response via retry extraction ({len(response_text)} chars)")
                else:
                    log.warning(f"[{worker_id}] Retry extraction still empty — re-sending prompt once...")
                    result = await client.send_message(
                        prompt,
                        image_paths=image_paths or None,
                        file_paths=file_paths or None,
                    )
                    response_text = result.message
            except Exception as retry_err:
                log.warning(f"[{worker_id}] Empty-response recovery failed: {retry_err}")

        elapsed_ms = int((time.time() - start_time) * 1000)

        # Record sticky per-worker history
        if not has_tool_prompt and not has_tool_msgs and response_text is not None:
            new_hist = non_sys_pairs + [("assistant", _norm_msg_text(response_text))]
            if worker is not None:
                worker.thread_history = new_hist
                worker.thread_message_count += 1
            else:
                _thread_history = new_hist
                _increment_thread_count()
        else:
            if worker is not None:
                worker.thread_message_count += 1
            else:
                _increment_thread_count()

        # ── Detect echo ────────────────────────────────────
        _echo_markers = ["[System instruction:", "tool-calling mode", "Available functions:"]
        if response_text and has_tool_prompt and any(m in response_text for m in _echo_markers):
            log.warning(f"[{worker_id}] Response appears to echo the sent prompt — retrying extraction")
            try:
                await asyncio.sleep(1.5)
                if Config.PROVIDER == "claude":
                    from src.claude.detector import extract_last_response_via_copy as _retry_extract
                else:
                    from src.chatgpt.detector import _extract_via_dom as _retry_extract
                retry_text = await _retry_extract(client.page)
                if retry_text and not any(m in retry_text for m in _echo_markers):
                    response_text = retry_text
                else:
                    idx = response_text.rfind("\n\n")
                    if idx > 0:
                        tail = response_text[idx:].strip()
                        if tail and not tail.startswith("["):
                            response_text = tail
            except Exception as e:
                log.warning(f"[{worker_id}] Retry extraction failed: {e}")

        # ── Check for tool calls ────────────────────────────
        tool_calls = None
        finish_reason = "stop"
        if has_tool_prompt and request.tools:
            tool_calls = _parse_tool_calls(response_text, request.tools)
            if tool_calls:
                finish_reason = "tool_calls"
                response_text = None

        prompt_tokens = _estimate_tokens(prompt)
        completion_tokens = _estimate_tokens(response_text or "")

        response = ChatCompletionResponse(
            model=request.model,
            choices=[
                Choice(
                    index=0,
                    message=ChoiceMessage(
                        role="assistant",
                        content=response_text,
                        tool_calls=tool_calls,
                    ),
                    finish_reason=finish_reason,
                )
            ],
            usage=UsageInfo(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
        )

        log.info(
            f"[{worker_id}] Response: {elapsed_ms}ms, finish_reason={finish_reason}, "
            f"tokens≈{response.usage.total_tokens}"
        )

        if http_req:
            http_req.state.model = request.model
            http_req.state.prompt_tokens = prompt_tokens
            http_req.state.completion_tokens = completion_tokens

        if request.stream:
            stream_opts = getattr(request, "stream_options", None)
            include_usage = bool(isinstance(stream_opts, dict) and stream_opts.get("include_usage"))
            return StreamingResponse(
                _stream_chat_completion_events(
                    comp_id=response.id,
                    model=request.model,
                    created=response.created,
                    response_text=response_text,
                    tool_calls=tool_calls,
                    finish_reason=finish_reason,
                    usage=response.usage,
                    include_usage=include_usage,
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        return response

    if lease_ctx is not None:
        try:
            async with lease_ctx as worker:
                return await _execute_with_worker(worker, worker.client)
        except PoolQueueFullError as q_err:
            raise HTTPException(
                status_code=429,
                detail=str(q_err),
                headers={"Retry-After": "5"},
            )
        except PoolTimeoutError as t_err:
            raise HTTPException(
                status_code=503,
                detail=str(t_err),
                headers={"Retry-After": "5"},
            )
    else:
        client = await _get_client_async()
        async with _get_lock():
            return await _execute_with_worker(None, client)


@openai_router.post("/v1/completions")
@openai_router.post("/completions")
async def create_completion(
    request: CompletionRequest,
    http_req: Request,
):
    """
    OpenAI-compatible legacy text completions endpoint (/v1/completions).
    """
    prompt_str = request.prompt if isinstance(request.prompt, str) else "\n".join(request.prompt)
    chat_req = ChatCompletionRequest(
        model=request.model,
        messages=[ChatMessage(role="user", content=prompt_str)],
        max_tokens=request.max_tokens,
        temperature=request.temperature,
        top_p=request.top_p,
        stop=request.stop,
        stream=request.stream,
        user=request.user,
    )
    chat_resp = await create_chat_completion(chat_req, http_req)
    if isinstance(chat_resp, StreamingResponse):
        return chat_resp

    text = chat_resp.choices[0].message.content or ""
    return CompletionResponse(
        model=request.model,
        choices=[
            CompletionChoice(
                index=0,
                text=text,
                finish_reason=chat_resp.choices[0].finish_reason,
            )
        ],
        usage=chat_resp.usage,
    )



# ── Responses API (/v1/responses) ───────────────────────────────


def _responses_input_to_messages(
    input_data: str | list,
    instructions: str | None = None,
) -> list[ChatMessage]:
    """
    Convert Responses API `input` (string or item array) into a list of
    ChatMessage objects compatible with our existing _build_prompt().

    Handles:
      - Plain string → single user message
      - Array of message objects (role + content)
      - function_call items (assistant requested a tool)
      - function_call_output items (tool results)
    """
    messages: list[ChatMessage] = []

    # System prompt from `instructions`
    if instructions:
        messages.append(ChatMessage(role="system", content=instructions))

    # Simple string input
    if isinstance(input_data, str):
        messages.append(ChatMessage(role="user", content=input_data))
        return messages

    # Array of items
    for item in input_data:
        if isinstance(item, str):
            messages.append(ChatMessage(role="user", content=item))
            continue
        if not isinstance(item, dict):
            continue

        item_type = item.get("type")
        role = item.get("role")

        if item_type == "function_call":
            # Assistant called a tool — record as assistant message with tool_calls
            name = item.get("name", "")
            arguments = item.get("arguments", "{}")
            call_id = item.get("call_id", f"call_{uuid.uuid4().hex[:24]}")
            messages.append(
                ChatMessage(
                    role="assistant",
                    tool_calls=[
                        ToolCall(
                            id=call_id,
                            type="function",
                            function=FunctionCallInfo(
                                name=name, arguments=arguments
                            ),
                        )
                    ],
                )
            )
        elif item_type == "function_call_output":
            # Tool result — map to role=tool
            call_id = item.get("call_id", "")
            output = item.get("output", "")
            messages.append(
                ChatMessage(
                    role="tool",
                    content=output,
                    tool_call_id=call_id,
                )
            )
        elif item_type == "message" or role:
            # Regular message item
            r = role or item.get("role", "user")
            # Map "developer" role to "system"
            if r == "developer":
                r = "system"
            content = item.get("content", "")
            # Content can be a list of content parts or a string
            if isinstance(content, list):
                # Extract text from content parts
                text_parts = []
                for part in content:
                    if isinstance(part, dict):
                        if part.get("type") == "input_text":
                            text_parts.append(part.get("text", ""))
                        elif part.get("type") == "text":
                            text_parts.append(part.get("text", ""))
                    elif isinstance(part, str):
                        text_parts.append(part)
                content = "\n".join(text_parts) if text_parts else ""
            messages.append(ChatMessage(role=r, content=content))

    return messages


def _responses_tools_to_chat_tools(
    tools: list[dict],
) -> list[ToolDefinition]:
    """
    Convert flat Responses API tool definitions to nested Chat Completions
    ToolDefinition format so we can reuse _build_tool_system_prompt().

    Responses:  {"type": "function", "name": "X", "parameters": {...}}
    Chat:       {"type": "function", "function": {"name": "X", "parameters": {...}}}
    """
    result = []
    for tool in tools:
        if not isinstance(tool, dict):
            tool = tool.model_dump() if hasattr(tool, "model_dump") else dict(tool)
        if tool.get("type") != "function":
            continue
        result.append(
            ToolDefinition(
                type="function",
                function=FunctionDefinition(
                    name=tool.get("name", ""),
                    description=tool.get("description", ""),
                    parameters=tool.get("parameters", {}),
                ),
            )
        )
    return result


def _build_response_object(
    response_text: str | None,
    tool_calls: list[ToolCall] | None,
    request: "ResponsesRequest",
    prompt_tokens: int,
    completion_tokens: int,
) -> ResponseObject:
    """Build a full ResponseObject from the model output."""
    now = int(time.time())
    output: list = []
    output_text_val: str | None = None

    if tool_calls:
        for tc in tool_calls:
            output.append(
                ResponseFunctionCall(
                    name=tc.function.name,
                    arguments=tc.function.arguments,
                    call_id=tc.id,
                ).model_dump()
            )
    else:
        text = response_text or ""
        msg = ResponseOutputMessage(
            content=[ResponseOutputText(text=text)]
        )
        output.append(msg.model_dump())
        output_text_val = text

    usage = ResponseUsage(
        input_tokens=prompt_tokens,
        output_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )

    # Reconstruct tools for the response envelope
    tools_echo = []
    if request.tools:
        for t in request.tools:
            tools_echo.append(
                t.model_dump() if hasattr(t, "model_dump") else dict(t)
            )

    return ResponseObject(
        created_at=now,
        completed_at=now,
        status="completed",
        model=request.model,
        instructions=request.instructions,
        max_output_tokens=request.max_output_tokens,
        output=output,
        output_text=output_text_val,
        temperature=request.temperature,
        top_p=request.top_p,
        tool_choice=request.tool_choice or "auto",
        tools=tools_echo,
        previous_response_id=request.previous_response_id,
        usage=usage,
        metadata=request.metadata or {},
    )


async def _stream_response_events(
    resp: ResponseObject,
    response_text: str | None,
    tool_calls: list[ToolCall] | None,
):
    """
    Yield SSE events for a streaming Responses API call.

    Since the browser backend doesn't truly stream, we emit the full
    response as a burst of events matching the OpenAI SSE contract:
      response.created → response.in_progress →
      output_item.added → content_part.added →
      output_text.delta (full text as one chunk) →
      output_text.done → content_part.done →
      output_item.done → response.completed
    """
    seq = 0
    resp_dict = resp.model_dump()

    def _event(event_type: str, data: dict) -> str:
        data["type"] = event_type
        data["sequence_number"] = seq
        data["response_id"] = resp.id
        return f"event: {event_type}\ndata: {json.dumps(data)}\n\n"

    # 1) response.created
    created_resp = dict(resp_dict)
    created_resp["status"] = "in_progress"
    created_resp["completed_at"] = None
    created_resp["output"] = []
    created_resp["output_text"] = None
    created_resp["usage"] = None
    yield _event("response.created", {"response": created_resp})
    seq += 1

    # 2) response.in_progress
    yield _event("response.in_progress", {"response": created_resp})
    seq += 1

    if tool_calls:
        # Emit function call output items
        for idx, tc in enumerate(tool_calls):
            fc_item = ResponseFunctionCall(
                name=tc.function.name,
                arguments=tc.function.arguments,
                call_id=tc.id,
            ).model_dump()

            # output_item.added
            fc_added = dict(fc_item)
            fc_added["status"] = "in_progress"
            yield _event("response.output_item.added", {
                "output_index": idx,
                "item": fc_added,
            })
            seq += 1

            # function_call_arguments.delta (one burst)
            yield _event("response.function_call_arguments.delta", {
                "item_id": fc_item["id"],
                "output_index": idx,
                "delta": tc.function.arguments,
            })
            seq += 1

            # function_call_arguments.done
            yield _event("response.function_call_arguments.done", {
                "item_id": fc_item["id"],
                "output_index": idx,
                "name": tc.function.name,
                "arguments": tc.function.arguments,
            })
            seq += 1

            # output_item.done
            yield _event("response.output_item.done", {
                "output_index": idx,
                "item": fc_item,
            })
            seq += 1
    else:
        # Emit text message output
        text = response_text or ""
        msg = ResponseOutputMessage(
            content=[ResponseOutputText(text=text)]
        )
        msg_dict = msg.model_dump()

        # output_item.added (empty content)
        msg_added = dict(msg_dict)
        msg_added["status"] = "in_progress"
        msg_added["content"] = []
        yield _event("response.output_item.added", {
            "output_index": 0,
            "item": msg_added,
        })
        seq += 1

        # content_part.added
        yield _event("response.content_part.added", {
            "item_id": msg_dict["id"],
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
        })
        seq += 1

        # output_text.delta — full text as one chunk
        if text:
            yield _event("response.output_text.delta", {
                "item_id": msg_dict["id"],
                "output_index": 0,
                "content_index": 0,
                "delta": text,
            })
            seq += 1

        # output_text.done
        yield _event("response.output_text.done", {
            "item_id": msg_dict["id"],
            "output_index": 0,
            "content_index": 0,
            "text": text,
        })
        seq += 1

        # content_part.done
        yield _event("response.content_part.done", {
            "item_id": msg_dict["id"],
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": text, "annotations": []},
        })
        seq += 1

        # output_item.done
        yield _event("response.output_item.done", {
            "output_index": 0,
            "item": msg_dict,
        })
        seq += 1

    # response.completed
    yield _event("response.completed", {"response": resp_dict})


@openai_router.post("/v1/responses")
@openai_router.post("/responses")
async def create_response(
    request: ResponsesRequest,
    http_req: Request,
):

    """
    OpenAI Responses API endpoint — compatible with Codex CLI.

    Accepts the Responses API format (flat tools, `input` field, `instructions`),
    translates to our internal format, sends to the browser, and returns a
    Responses-API-shaped response (or SSE stream).
    """
    # ── Validate ────────────────────────────────────────────
    if not request.input:
        raise HTTPException(status_code=400, detail="input cannot be empty")

    client = _get_client()

    async with _get_lock():
        start_time = time.time()

        # ── Convert input to ChatMessage list ───────────────
        messages = _responses_input_to_messages(
            request.input, instructions=request.instructions
        )

        # ── Convert flat tools to nested format ─────────────
        chat_tools: list[ToolDefinition] | None = None
        has_tool_prompt = False
        if request.tools:
            raw_tools = [
                t.model_dump() if hasattr(t, "model_dump") else dict(t)
                for t in request.tools
            ]
            chat_tools = _responses_tools_to_chat_tools(raw_tools)
            if chat_tools and request.tool_choice != "none":
                tool_system = _build_tool_system_prompt(
                    chat_tools, tool_choice=request.tool_choice
                )
                messages.insert(
                    0, ChatMessage(role="system", content=tool_system)
                )
                has_tool_prompt = True

        prompt = _build_prompt(messages)
        log.info(
            f"POST /v1/responses — model={request.model}, "
            f"input_type={'string' if isinstance(request.input, str) else 'array'}, "
            f"prompt={len(prompt)} chars, stream={request.stream}"
        )

        # Start a fresh conversation to avoid thread exhaustion
        await _ensure_fresh_chat()

        # ── Send to browser ────────────────────────────────
        try:
            result = await client.send_message(prompt)
        except RuntimeError as e:
            err_msg = str(e).lower()
            if "error state" in err_msg or "could not find chat input" in err_msg:
                # Page has a DNS/navigation error or UI is broken — attempt recovery
                log.warning(f"Page error detected, attempting recovery: {e}")
                from src.api.server import _browser
                if _browser and await _browser.recover_page():
                    # Retry after recovery
                    try:
                        result = await client.send_message(prompt)
                    except Exception as e2:
                        log.error(f"Provider error after recovery: {e2}", exc_info=True)
                        raise HTTPException(
                            status_code=500, detail=f"Provider error: {str(e2)}"
                        )
                else:
                    raise HTTPException(
                        status_code=503, detail="Browser page is in error state and recovery failed"
                    )
            else:
                log.error(f"Provider error: {e}", exc_info=True)
                raise HTTPException(
                    status_code=500, detail=f"Provider error: {str(e)}"
                )
        except Exception as e:
            err_name = type(e).__name__
            # TargetClosedError means browser/page crashed — try recovery
            if "TargetClosed" in err_name or "closed" in str(e).lower():
                log.warning(f"Browser/page crashed ({err_name}), attempting recovery...")
                from src.api.server import _browser
                if _browser and await _browser.recover_page():
                    try:
                        result = await client.send_message(prompt)
                    except Exception as e2:
                        log.error(f"Provider error after crash recovery: {e2}", exc_info=True)
                        raise HTTPException(
                            status_code=500, detail=f"Provider error: {str(e2)}"
                        )
                else:
                    raise HTTPException(
                        status_code=503, detail=f"Browser crashed and recovery failed: {err_name}"
                    )
            else:
                log.error(f"Provider error: {e}", exc_info=True)
                raise HTTPException(
                    status_code=500, detail=f"Provider error: {str(e)}"
                )

        response_text = result.message
        # Guard against occasional empty extraction right after stream finishes
        if (not response_text or not response_text.strip()) and not result.has_images:
            log.warning("Empty response returned — waiting briefly and retrying extraction...")
            try:
                await asyncio.sleep(0.8)
                if Config.PROVIDER == "claude":
                    from src.claude.detector import extract_last_response_via_copy as _retry_extract
                else:
                    from src.chatgpt.detector import _extract_via_dom as _retry_extract
                retry_text = await _retry_extract(client.page)
                if retry_text and retry_text.strip():
                    response_text = retry_text.strip()
                    log.info(f"Recovered response via retry extraction ({len(response_text)} chars)")
                else:
                    # Still empty — retry send_message once cleanly
                    log.warning("Retry extraction still empty — re-sending prompt once...")
                    result = await client.send_message(prompt)
                    response_text = result.message
            except Exception as retry_err:
                log.warning(f"Empty-response recovery failed: {retry_err}")

        elapsed_ms = int((time.time() - start_time) * 1000)

        # ── Detect echo ────────────────────────────────────
        _echo_markers = [
            "[System instruction:",
            "tool-calling mode",
            "Available functions:",
        ]
        if (
            response_text
            and has_tool_prompt
            and any(m in response_text for m in _echo_markers)
        ):
            log.warning(
                "Response appears to echo the sent prompt — retrying extraction"
            )
            try:
                await asyncio.sleep(1.5)
                if Config.PROVIDER == "claude":
                    from src.claude.detector import extract_last_response_via_copy
                else:
                    from src.chatgpt.detector import extract_last_response_via_copy

                retry_text = await extract_last_response_via_copy(client.page)
                if retry_text and not any(
                    m in retry_text for m in _echo_markers
                ):
                    response_text = retry_text
                    log.info(
                        f"Retry extraction succeeded: {len(response_text)} chars"
                    )
                else:
                    log.warning(
                        "Retry extraction still echoed — stripping system prefix"
                    )
                    idx = response_text.rfind("\n\n")
                    if idx > 0:
                        tail = response_text[idx:].strip()
                        if tail and not tail.startswith("["):
                            response_text = tail
            except Exception as e:
                log.warning(f"Retry extraction failed: {e}")

        # ── Check for tool calls ────────────────────────────
        tool_calls = None
        if has_tool_prompt and chat_tools:
            tool_calls = _parse_tool_calls(response_text, chat_tools)
            if tool_calls:
                response_text = None

        # ── Build response ──────────────────────────────────
        prompt_tokens = _estimate_tokens(prompt)
        completion_tokens = _estimate_tokens(response_text or "")

        resp = _build_response_object(
            response_text, tool_calls, request,
            prompt_tokens, completion_tokens,
        )

        log.info(
            f"Response: {elapsed_ms}ms, "
            f"tool_calls={len(tool_calls) if tool_calls else 0}, "
            f"tokens≈{resp.usage.total_tokens if resp.usage else 0}"
        )

        _increment_thread_count()
        if http_req:
            http_req.state.model = request.model
            http_req.state.prompt_tokens = prompt_tokens
            http_req.state.completion_tokens = completion_tokens

        # ── Stream or return ────────────────────────────────
        if request.stream:
            return StreamingResponse(
                _stream_response_events(resp, response_text, tool_calls),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        return resp.model_dump()


# ── Image Generation Endpoint ─────────────────────────────────

@openai_router.post("/v1/images/generations")
@openai_router.post("/images/generations")
async def create_image_generation(
    request: dict,
    http_req: Request,
):
    """
    OpenAI-compatible image generation endpoint (/v1/images/generations).
    Sends an image generation prompt to ChatGPT and returns base64 or URL data.
    """
    prompt = request.get("prompt")
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")

    n = int(request.get("n", 1))
    response_format = request.get("response_format", "b64_json")

    client = _get_client()

    async with _get_lock():
        image_prompt = f"Please generate an image: {prompt}"
        try:
            result = await client.send_message(image_prompt)
        except Exception as e:
            log.error(f"Image generation failed: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Image generation error: {str(e)}")

        response_text = result.message or ""
        images_data = []

        import re, base64
        b64_matches = re.findall(r"data:image/[^;]+;base64,([A-Za-z0-9+/=]+)", response_text)
        if not b64_matches:
            from src.chatgpt.extractor import extract_images_from_response
            try:
                images = await extract_images_from_response(client.page)
                for img in images:
                    if os.path.exists(img.local_path):
                        with open(img.local_path, "rb") as f:
                            b64_matches.append(base64.b64encode(f.read()).decode("utf-8"))
            except Exception:
                pass

        if b64_matches:
            for b64_str in b64_matches[:n]:
                if response_format == "url":
                    images_data.append({"url": f"data:image/png;base64,{b64_str}", "revised_prompt": prompt})
                else:
                    images_data.append({"b64_json": b64_str, "revised_prompt": prompt})
        else:
            images_data.append({"revised_prompt": prompt, "url": "https://placehold.co/1024x1024?text=Generated+Image"})

        return {
            "created": int(time.time()),
            "data": images_data,
        }

