"""
ChatGPT client — core interaction logic.

Sends messages, waits for responses, manages conversations.
Handles selector fallbacks and integrates human-like behavior.
"""

from __future__ import annotations

import asyncio
import json
import re
import time

from patchright.async_api import Page

from src.config import Config
from src.selectors import Selectors
from src.browser.human import human_type, human_click, thinking_pause, random_delay
from src.chatgpt.detector import (
    wait_for_response_complete,
    extract_last_response_via_copy,
    _extract_via_dom,
    count_assistant_messages,
    get_latest_assistant_turn_signature,
    is_incomplete_response_text,
)
from src.chatgpt.image_handler import extract_images_from_response
from src.chatgpt.models import ChatResponse
from src.log import setup_logging

log = setup_logging("chatgpt_client")


class ChatGPTClient:
    """
    High-level client for interacting with the ChatGPT web interface.

    Requires a Playwright Page that is already logged in and on chatgpt.com.
    """

    def __init__(self, page: Page) -> None:
        self._page = page
        self._last_auth_header: str = ""
        self._latest_conv_id: str = ""
        self._last_completed_message_id: str = ""
        self._last_reply_text: str = ""
        self._seen_msg_ids: set[str] = set()
        self._turn_complete_event: asyncio.Event = asyncio.Event()
        self._post_turn_prepare_event: asyncio.Event = asyncio.Event()
        self._turn_complete_info: dict | None = None
        self._captured_conv_json: dict | None = None
        self._conv_post_started: bool = False
        self._conv_post_done: bool = False
        self._setup_network_logging()

    def _ensure_hooks(self) -> None:
        """Ensure network/WS listeners are attached even if _page was replaced by recovery."""
        if not getattr(self._page, "_omnigpt_hooks_attached", False):
            self._setup_network_logging()

    def _setup_network_logging(self) -> None:
        """Monitor network requests, WebSockets, and JS errors for debugging and reply capture."""
        # Only log important API calls at INFO; sentinel/ping/heartbeat at DEBUG
        _important_paths = ("/f/conversation", "/conversations?", "/stream_status")
        _conv_id_re = re.compile(r"/backend-api/conversations?/([0-9a-fA-F-]{36})")

        def on_request(request):
            url = request.url
            if "backend-api" in url:
                try:
                    auth = request.headers.get("authorization", "")
                    if auth and auth.lower().startswith("bearer "):
                        self._last_auth_header = auth
                except Exception:
                    pass

                m = _conv_id_re.search(url)
                if m:
                    self._latest_conv_id = m.group(1)

                if "/f/conversation" in url:
                    if not url.endswith("/prepare"):
                        self._conv_post_started = True

                if any(p in url for p in _important_paths):
                    log.info(f"NET REQ: {request.method} {url[:200]}")
                else:
                    log.debug(f"NET REQ: {request.method} {url[:200]}")

        async def on_response(response):
            url = response.url
            if "backend-api" in url:
                if any(p in url for p in _important_paths):
                    log.info(f"NET RESP: {response.status} {url[:200]}")
                else:
                    log.debug(f"NET RESP: {response.status} {url[:200]}")

                if "/f/conversation" in url and not url.endswith("/prepare") and response.status == 200:
                    self._conv_post_done = True

                # Capture conversation JSON responses directly when ChatGPT fetches them
                if response.status == 200 and _conv_id_re.search(url):
                    try:
                        data = await response.json()
                        if isinstance(data, dict):
                            self._captured_conv_json = data
                    except Exception:
                        pass

        def on_request_failed(request):
            url = request.url
            failure = request.failure or "unknown"
            # ChatGPT closes the /f/conversation SSE stream with ERR_ABORTED once done
            if "/f/conversation" in url and not url.endswith("/prepare") and self._conv_post_started:
                self._post_turn_prepare_event.set()
            if "chrome-extension" not in url and "favicon" not in url:
                # Patchright internal injection is expected to fail
                if "patchright" in url:
                    log.debug(f"NET FAIL: {url[:150]} — {failure}")
                else:
                    log.warning(f"NET FAIL: {url[:150]} — {failure}")

        def on_console(msg):
            if msg.type == "error":
                log.info(f"JS ERROR: {msg.text[:300]}")
            elif msg.type == "warning":
                log.debug(f"JS WARNING: {msg.text[:300]}")

        def on_page_error(error):
            log.error(f"JS PAGE ERROR: {error}")

        def on_ws_frame(payload):
            raw = payload.decode("utf-8", errors="ignore") if isinstance(payload, bytes) else str(payload)
            log.debug(f"WS RECV: {raw[:200]}")
            if "conversation-turn-complete" not in raw and "conversation-created" not in raw:
                return
            try:
                parsed = json.loads(raw)
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    inner = item.get("payload")
                    if not isinstance(inner, dict):
                        continue
                    event_type = inner.get("type")
                    ev_payload = inner.get("payload") if isinstance(inner.get("payload"), dict) else {}
                    conv_id = ev_payload.get("conversation_id") or ""
                    if conv_id:
                        self._latest_conv_id = conv_id
                    if event_type == "conversation-turn-complete":
                        msg_id = ev_payload.get("current_message_id") or ""
                        log.info(
                            f"WS turn complete detected: conv={conv_id}, msg={msg_id}"
                        )
                        self._turn_complete_info = {
                            "conversation_id": conv_id,
                            "current_message_id": msg_id,
                        }
                        self._turn_complete_event.set()
            except Exception as e:
                log.debug(f"WS parse error: {e}")

        def on_websocket(ws):
            log.debug(f"WS OPEN: {ws.url[:200]}")
            ws.on("framereceived", on_ws_frame)
            ws.on("framesent", lambda payload: log.debug(f"WS SEND: {str(payload)[:200]}"))
            ws.on("close", lambda _: log.debug(f"WS CLOSE: {ws.url[:200]}"))

        self._page.on("request", on_request)
        self._page.on("response", on_response)
        self._page.on("requestfailed", on_request_failed)
        self._page.on("console", on_console)
        self._page.on("pageerror", on_page_error)
        self._page.on("websocket", on_websocket)
        setattr(self._page, "_omnigpt_hooks_attached", True)

    @property
    def page(self) -> Page:
        return self._page

    # ── Core: Send & Receive ────────────────────────────────────

    async def send_message(self, text: str, image_paths: list[str] | None = None, file_paths: list[str] | None = None) -> ChatResponse:
        """
        Send a message to ChatGPT and wait for the complete response.

        Args:
            text: The message text to send.
            image_paths: Optional list of local file paths to images to attach.
            file_paths: Optional list of local file paths to non-image files (PDF, etc.).

        Steps:
        1. Simulate thinking pause
        2. Upload images if provided
        3. Find and focus chat input
        4. Type message with human-like delays
        5. Click send
        6. Wait for response to complete
        7. Extract and return the response

        Returns ChatResponse with the assistant's reply and metadata.
        """
        self._ensure_hooks()
        all_attachments = (image_paths or []) + (file_paths or [])
        log.info(f"Sending message ({len(text)} chars, {len(all_attachments)} attachments): {text[:80]}...")
        start_time = time.time()

        # Reset per-request network/WS completion state
        self._turn_complete_event.clear()
        self._post_turn_prepare_event.clear()
        self._turn_complete_info = None
        self._captured_conv_json = None
        self._conv_post_started = False
        self._conv_post_done = False

        # Snapshot ALL message IDs already known (zero extra network calls -> zero 429s)
        pre_seen_ids: set[str] = set(self._seen_msg_ids)
        if self._last_completed_message_id:
            pre_seen_ids.add(self._last_completed_message_id)
        if self._turn_complete_info and self._turn_complete_info.get("current_message_id"):
            pre_seen_ids.add(str(self._turn_complete_info["current_message_id"]))
        self._seen_msg_ids.update(pre_seen_ids)
        prev_reply_text = self._last_reply_text

        # 0. Check page health — recover from DNS errors before trying to send
        page_error = await self._detect_page_error()
        if page_error:
            log.warning(f"Page error detected before send: {page_error}")
            raise RuntimeError(f"Page is in error state: {page_error}")

        # 0.5 Snapshot existing DOM state before sending
        pre_turn_signature = None
        pre_dom_state = await self._snapshot_main_dom()

        # 1. Upload files/images if provided
        if all_attachments:
            await self._upload_files(all_attachments)

        # 2. Find the chat input (always prefers composer <form> input)
        input_selector = await self._find_selector(Selectors.CHAT_INPUT, "chat input")
        if not input_selector:
            log.info("Chat input not found on first try, dismissing overlays and retrying...")
            await self._dismiss_overlays()
            await asyncio.sleep(0.05)
            input_selector = await self._find_selector(Selectors.CHAT_INPUT, "chat input")
        if not input_selector:
            raise RuntimeError("Could not find chat input element")

        # 3. Paste the message instantaneously
        await human_type(self._page, input_selector, text)

        # Clear any stale completion events that arrived before submit
        self._turn_complete_event.clear()
        self._post_turn_prepare_event.clear()
        self._turn_complete_info = None
        self._conv_post_started = False

        # 4. Submit via send button or Enter key, and verify POST /f/conversation fires
        await self._submit_message(input_selector, text)

        # 5. Wait for ChatGPT to finish streaming, then copy reply cleanly (zero 429 API spam!)
        log.info("Waiting for ChatGPT response...")
        response_text, completed_msg_id = await self._wait_and_extract_response(
            user_prompt=text,
            pre_dom_state=pre_dom_state,
            pre_turn_signature=pre_turn_signature,
            pre_seen_ids=pre_seen_ids,
            prev_reply_text=prev_reply_text,
            timeout_ms=Config.RESPONSE_TIMEOUT,
        )

        if completed_msg_id:
            self._last_completed_message_id = completed_msg_id
            self._seen_msg_ids.add(completed_msg_id)
        if response_text and response_text.strip():
            self._last_reply_text = response_text.strip()

        # 6. Check for generated images only if reply is empty or mentions an image
        images = []
        has_images = False
        if not response_text.strip():
            images = await extract_images_from_response(self._page)
            has_images = len(images) > 0
            if has_images:
                response_text = await self._extract_image_turn_text(pre_turn_signature)
                log.info(f"Response contains {len(images)} generated image(s)")
                for img in images:
                    log.info(f"  Image: {img.alt or img.prompt_title} → {img.local_path}")

        elapsed_ms = int((time.time() - start_time) * 1000)
        thread_id = self._extract_thread_id() or self._latest_conv_id

        log.info(
            f"Response received ({elapsed_ms}ms, {len(response_text)} chars"
            f"{f', {len(images)} images' if has_images else ''}): "
            f"{response_text[:80]}..."
        )

        return ChatResponse(
            message=response_text,
            thread_id=thread_id,
            response_time_ms=elapsed_ms,
            images=images,
            has_images=has_images,
        )

    # ── Fast Network/WS + DOM-Resilient Response Extraction ─────

    @staticmethod
    def _collect_all_msg_ids(data: dict) -> set[str]:
        """Collect all message/node IDs present in a conversation JSON payload."""
        ids: set[str] = set()
        if not isinstance(data, dict):
            return ids

        mapping = data.get("mapping")
        if isinstance(mapping, dict):
            for nid, node in mapping.items():
                if isinstance(nid, str) and nid:
                    ids.add(nid)
                if isinstance(node, dict):
                    msg = node.get("message")
                    if isinstance(msg, dict) and isinstance(msg.get("id"), str) and msg["id"]:
                        ids.add(msg["id"])

        def _walk_ids(obj):
            if isinstance(obj, dict):
                if "author" in obj or "role" in obj:
                    for k in ("id", "message_id"):
                        v = obj.get(k)
                        if isinstance(v, str) and v:
                            ids.add(v)
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk_ids(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, (dict, list)):
                        _walk_ids(item)

        _walk_ids(data)
        return ids

    @staticmethod
    def _is_user_facing_assistant_msg(msg: dict) -> bool:
        """
        Return True ONLY for actual user-facing assistant replies.
        Filters out internal tool calls (recipient='python'/'web'/'dalle'/etc.),
        thinking/reasoning blocks, and raw tool-code/execution-output nodes.
        """
        if not isinstance(msg, dict):
            return False

        author = msg.get("author")
        if isinstance(author, dict):
            role = str(author.get("role") or "").lower()
        else:
            role = str(msg.get("role") or "").lower()
        if role != "assistant":
            return False

        # Internal tool calls set recipient to 'python', 'web', 'canmore', 'bio', etc.
        recipient = msg.get("recipient")
        if recipient not in (None, "", "all"):
            return False

        content = msg.get("content")
        if isinstance(content, dict):
            ctype = str(content.get("content_type") or "").lower()
            if ctype in (
                "code",
                "execution_output",
                "thoughts",
                "reasoning_recap",
                "tether_browsing_code",
                "tether_quote",
                "system_error",
                "user_editable_context",
                "model_editable_context",
            ):
                return False

        metadata = msg.get("metadata")
        if isinstance(metadata, dict) and metadata.get("is_visually_hidden_from_conversation"):
            return False

        return True

    @staticmethod
    def _clean_widget_markup(text: str) -> str:
        """Strip ChatGPT's internal DIL / GenUI widget DSL ({@body ...}, GenUI buttons) while keeping real code."""
        if not text:
            return ""
        if "{@body" not in text and "GenUI." not in text and "DIL.useState" not in text:
            return text
        # Remove {@body ...} reactive widget declarations and <button ...GenUI...> tags (handles `=>` in onClick)
        cleaned = re.sub(r"\{@body\b[^}]*\}", "", text)
        cleaned = re.sub(r"<button\b[^\n]*?GenUI\.[^\n]*?(?:</button>|$)", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        return cleaned.strip()

    @staticmethod
    def _extract_text_from_message_obj(msg: dict) -> str:
        """Extract plain/markdown text from a ChatGPT backend message dict."""
        if not isinstance(msg, dict):
            return ""
        content = msg.get("content")
        if isinstance(content, str):
            return ChatGPTClient._clean_widget_markup(content.strip())
        if not isinstance(content, dict):
            return ""

        ctype = str(content.get("content_type") or "").lower()
        if ctype in (
            "code",
            "execution_output",
            "thoughts",
            "reasoning_recap",
            "tether_browsing_code",
            "tether_quote",
            "system_error",
            "user_editable_context",
            "model_editable_context",
        ):
            return ""

        parts = content.get("parts")
        if isinstance(parts, list):
            chunks: list[str] = []
            for p in parts:
                if isinstance(p, str) and p.strip():
                    chunks.append(p)
                elif isinstance(p, dict):
                    t = p.get("text") or p.get("content") or ""
                    if isinstance(t, str) and t.strip():
                        chunks.append(t)
            if chunks:
                return ChatGPTClient._clean_widget_markup("\n".join(chunks).strip())

        text_val = content.get("text")
        if isinstance(text_val, str) and text_val.strip():
            return ChatGPTClient._clean_widget_markup(text_val.strip())

        return ""

    @classmethod
    def _extract_reply_from_conv_json(
        cls,
        data: dict,
        target_msg_id: str | None = None,
        exclude_msg_ids: set[str] | None = None,
        min_create_time: float | None = None,
        require_finished: bool = False,
    ) -> tuple[str, str]:
        """
        Extract (assistant_text, message_id) from any ChatGPT conversation JSON payload.

        Strictly ignores:
        - Any message ID in `exclude_msg_ids` (previous turns)
        - Internal tool-call / code-interpreter / thinking nodes (`recipient != 'all'` or `content_type == 'code'`)
        - Incomplete messages when `require_finished=True`
        """
        if not isinstance(data, dict):
            return "", ""

        excluded = exclude_msg_ids or set()

        def _is_finished(m: dict) -> bool:
            if not require_finished:
                return True
            status = str(m.get("status") or "").lower()
            # Require both finished status AND end_turn (so intermediate tool turns don't trigger early)
            if status == "finished_successfully" and m.get("end_turn") is not False:
                return True
            return m.get("end_turn") is True

        def _passes_time(m: dict) -> bool:
            if min_create_time is None:
                return True
            ct = m.get("create_time")
            if isinstance(ct, (int, float)) and ct > 0:
                return float(ct) >= (min_create_time - 5.0)
            return True

        # 1. Standard mapping tree
        mapping = data.get("mapping")
        if isinstance(mapping, dict) and mapping:
            # 1a. Start from target_msg_id or current_node and walk up parent chain
            start_ids = []
            if target_msg_id and target_msg_id in mapping:
                start_ids.append(target_msg_id)
            current_node = data.get("current_node")
            if isinstance(current_node, str) and current_node in mapping and current_node not in start_ids:
                if current_node not in excluded:
                    start_ids.append(current_node)

            for start_id in start_ids:
                nid = start_id
                visited = set()
                for _ in range(12):
                    if not nid or nid in visited or nid not in mapping:
                        break
                    visited.add(nid)
                    node = mapping.get(nid)
                    if not isinstance(node, dict):
                        break
                    msg = node.get("message")
                    if isinstance(msg, dict):
                        mid = str(msg.get("id") or nid)
                        if mid in excluded or nid in excluded:
                            break
                        if cls._is_user_facing_assistant_msg(msg):
                            txt = cls._extract_text_from_message_obj(msg)
                            if txt and _is_finished(msg) and _passes_time(msg):
                                return txt, mid
                        elif isinstance(msg.get("author"), dict) and msg["author"].get("role") == "user":
                            # Don't cross back past the user's latest prompt into an older turn
                            break
                    nid = node.get("parent")

            # 1b. Fallback: scan all mapping nodes by create_time (strictly excluding old IDs)
            candidates: list[tuple[float, int, str, str]] = []
            for order_idx, (nid, node) in enumerate(mapping.items()):
                if not isinstance(node, dict) or nid in excluded:
                    continue
                msg = node.get("message")
                if not isinstance(msg, dict) or not cls._is_user_facing_assistant_msg(msg):
                    continue
                mid = str(msg.get("id") or nid)
                if mid in excluded:
                    continue
                txt = cls._extract_text_from_message_obj(msg)
                if txt and _is_finished(msg) and _passes_time(msg):
                    ct = msg.get("create_time")
                    ts = float(ct) if isinstance(ct, (int, float)) else 0.0
                    candidates.append((ts, order_idx, txt, mid))
            if candidates:
                candidates.sort(key=lambda x: (x[0], x[1]))
                _, _, best_txt, best_mid = candidates[-1]
                return best_txt, best_mid

        # 2. Recursive fallback for newer `/backend-api/conversations/{id}` payloads
        found_msgs: list[tuple[float, int, str, str]] = []
        counter = [0]

        def _walk(obj):
            if isinstance(obj, dict):
                if cls._is_user_facing_assistant_msg(obj) and ("content" in obj or "text" in obj):
                    mid = str(obj.get("id") or obj.get("message_id") or "")
                    if not (mid and mid in excluded):
                        txt = cls._extract_text_from_message_obj(obj)
                        if not txt and isinstance(obj.get("text"), str):
                            txt = obj["text"].strip()
                        if txt and _is_finished(obj) and _passes_time(obj):
                            ct = obj.get("create_time")
                            ts = float(ct) if isinstance(ct, (int, float)) else 0.0
                            counter[0] += 1
                            if target_msg_id and mid == target_msg_id:
                                found_msgs.append((float("inf"), counter[0], txt, mid))
                            else:
                                found_msgs.append((ts, counter[0], txt, mid))
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, (dict, list)):
                        _walk(item)

        _walk(data)
        if found_msgs:
            found_msgs.sort(key=lambda x: (x[0], x[1]))
            _, _, best_txt, best_mid = found_msgs[-1]
            return best_txt, best_mid

        return "", ""

    async def _fetch_conv_json_in_page(self, conv_id: str) -> list[dict]:
        """Fetch conversation JSON from ChatGPT's backend API using the logged-in browser context."""
        if not conv_id:
            return []
        try:
            results = await self._page.evaluate(
                """
                async ({ convId, authHeader }) => {
                    const headers = { 'Accept': 'application/json' };
                    if (authHeader) {
                        headers['Authorization'] = authHeader;
                    } else {
                        try {
                            const s = await fetch('/api/auth/session', { credentials: 'include' });
                            if (s.ok) {
                                const sj = await s.json();
                                if (sj && sj.accessToken) {
                                    headers['Authorization'] = 'Bearer ' + sj.accessToken;
                                }
                            }
                        } catch (e) {}
                    }

                    const urls = [
                        `/backend-api/conversation/${convId}`,
                        `/backend-api/conversations/${convId}?num_turns=10&include_has_versions=true&include_model_switcher_metadata=false`,
                    ];
                    const out = [];
                    for (const u of urls) {
                        try {
                            const r = await fetch(u, { credentials: 'include', headers });
                            if (r.ok) {
                                const data = await r.json();
                                out.push({ url: u, status: r.status, data });
                                // Stop after first successful JSON with mapping/messages to halve latency
                                if (data && (data.mapping || data.turns || data.messages || data.items)) {
                                    break;
                                }
                            } else {
                                out.push({ url: u, status: r.status, data: null });
                            }
                        } catch (e) {
                            out.push({ url: u, status: 0, error: String(e), data: null });
                        }
                    }
                    return out;
                }
                """,
                {"convId": conv_id, "authHeader": self._last_auth_header},
            )
            return results if isinstance(results, list) else []
        except Exception as e:
            log.debug(f"In-page conversation fetch failed: {e}")
            return []

    async def _fetch_reply_from_api(
        self,
        conv_id: str,
        target_msg_id: str | None = None,
        exclude_msg_ids: set[str] | None = None,
        min_create_time: float | None = None,
        require_finished: bool = False,
    ) -> tuple[str, str]:
        """Try fetching the latest assistant reply via ChatGPT's backend API (or cached response)."""
        # First check any already-captured response JSON if it already has the target/new reply
        if self._captured_conv_json:
            txt, mid = self._extract_reply_from_conv_json(
                self._captured_conv_json,
                target_msg_id=target_msg_id,
                exclude_msg_ids=exclude_msg_ids,
                min_create_time=min_create_time,
                require_finished=require_finished,
            )
            if txt and (not target_msg_id or mid == target_msg_id):
                self._seen_msg_ids.update(self._collect_all_msg_ids(self._captured_conv_json))
                log.info(f"Extracted reply from captured network JSON ({len(txt)} chars, msg={mid})")
                return txt, mid

        if not conv_id:
            return "", ""

        results = await self._fetch_conv_json_in_page(conv_id)
        for item in results:
            data = item.get("data")
            if not isinstance(data, dict):
                log.debug(f"API fetch {item.get('url')} -> status={item.get('status')} err={item.get('error')}")
                continue
            txt, mid = self._extract_reply_from_conv_json(
                data,
                target_msg_id=target_msg_id,
                exclude_msg_ids=exclude_msg_ids,
                min_create_time=min_create_time,
                require_finished=require_finished,
            )
            if txt:
                self._seen_msg_ids.update(self._collect_all_msg_ids(data))
                log.info(f"Extracted reply from backend API {item.get('url')} ({len(txt)} chars, msg={mid})")
                return txt, mid
            log.debug(f"API JSON from {item.get('url')} had keys {list(data.keys())[:10]} but no matching new reply yet")

        return "", ""

    async def _snapshot_main_dom(self) -> dict:
        """Capture a zero-reflow DOM snapshot of <main> before sending (uses textContent, not innerText)."""
        try:
            snap = await self._page.evaluate(
                """
                () => {
                    const main = document.querySelector('main') || document.body;
                    const mdNodes = Array.from(main.querySelectorAll('.markdown, .prose'));
                    const lastMd = mdNodes.length ? (mdNodes[mdNodes.length - 1].textContent || '').trim() : '';
                    const copyBtns = Array.from(main.querySelectorAll(
                        'button[data-testid="copy-turn-action-button"], button[aria-label="Copy message"], button[aria-label="Copy response"], button[aria-label="Copy"]'
                    )).filter(b => !b.closest('pre, code'));
                    return {
                        mdCount: mdNodes.length,
                        lastMdText: lastMd,
                        copyCount: copyBtns.length,
                    };
                }
                """
            )
            if isinstance(snap, dict):
                return snap
        except Exception:
            pass
        return {"mdCount": 0, "lastMdText": "", "copyCount": 0}

    async def _extract_reply_from_dom_fallback(self, pre_dom_state: dict, user_prompt: str, pre_turn_signature: str | None) -> str:
        """
        Fast pure-DOM extraction fallback (never touches clipboard so Xvfb never hangs):
        1. Structured turn DOM extractor (_extract_via_dom — preserves code blocks & headings)
        2. Newest .markdown / .prose block inside <main>
        3. Diff <main>.innerText after the user's prompt
        """
        # 1. Structured turn DOM extraction (fast, preserves ```lang code blocks)
        try:
            via_dom = await _extract_via_dom(self._page, previous_turn_signature=pre_turn_signature)
            if via_dom and via_dom.strip():
                return via_dom.strip()
        except Exception as e:
            log.debug(f"Detector DOM extraction fallback failed: {e}")

        # 2. Extract newest .markdown / .prose block inside <main>
        try:
            md_text = await self._page.evaluate(
                """
                (preMdCount) => {
                    const main = document.querySelector('main') || document.body;
                    const nodes = Array.from(main.querySelectorAll('.markdown, .prose'));
                    if (nodes.length === 0) return '';
                    const target = nodes[nodes.length - 1];
                    if (nodes.length <= preMdCount) {
                        // Still return if changed from before
                    }
                    const clone = target.cloneNode(true);
                    clone.querySelectorAll('button, svg, .sr-only').forEach(el => el.remove());
                    return (clone.innerText || clone.textContent || '').trim();
                }
                """,
                int(pre_dom_state.get("mdCount") or 0),
            )
            if isinstance(md_text, str) and md_text.strip() and md_text.strip() != str(pre_dom_state.get("lastMdText") or "").strip():
                log.info(f"Extracted reply via <main> .markdown/.prose ({len(md_text.strip())} chars)")
                return md_text.strip()
        except Exception as e:
            log.debug(f"<main> .markdown extraction failed: {e}")

        # 3. Last resort: diff <main>.innerText after the user's prompt
        try:
            cur_main = await self._page.evaluate("() => ((document.querySelector('main') || document.body)?.innerText || '').trim()")
            cur_main = str(cur_main or "")
            anchor = user_prompt.strip()[:80]
            if anchor and anchor in cur_main:
                tail = cur_main.rsplit(anchor, 1)[-1].strip()
                # Strip common footer boilerplate at bottom of <main>
                for marker in (
                    "\nLatest response",
                    "\nAsk anything",
                    "\nChatGPT can make mistakes",
                    "\nAttach\n",
                    "\nMessage ChatGPT",
                ):
                    idx = tail.find(marker)
                    if idx != -1:
                        tail = tail[:idx].strip()
                # Strip leading "ChatGPT said:" if present
                tail = re.sub(r"^ChatGPT said:\s*", "", tail, flags=re.IGNORECASE).strip()
                if tail:
                    log.info(f"Extracted reply via <main> text diff ({len(tail)} chars)")
                    return tail
        except Exception as e:
            log.debug(f"<main> text diff extraction failed: {e}")

        return ""

    async def _copy_latest_reply_from_main(
        self,
        pre_dom_state: dict,
        user_prompt: str,
        prev_reply_text: str,
        wait_for_new_seconds: float = 0.9,
    ) -> str:
        """
        Click the newest non-code-block Copy button inside <main> and read clipboard.
        Zero network requests -> zero 429 rate-limits, 100% verbatim Markdown.
        Verifies the copied text is neither the user prompt nor the previous turn's reply.
        """
        pre_copy_count = int(pre_dom_state.get("copyCount") or 0)
        deadline = time.monotonic() + wait_for_new_seconds

        try:
            await self._page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        except Exception:
            pass

        while True:
            try:
                await self._page.evaluate("navigator.clipboard.writeText('').catch(() => {})")
                clicked = await self._page.evaluate(
                    """
                    (preCopyCount) => {
                        const main = document.querySelector('main') || document.body;
                        const btns = Array.from(main.querySelectorAll(
                            'button[data-testid="copy-turn-action-button"], button[aria-label="Copy message"], button[aria-label="Copy response"], button[aria-label="Copy"]'
                        )).filter(b => !b.closest('pre, code'));
                        if (btns.length > preCopyCount) {
                            btns[btns.length - 1].click();
                            return btns.length;
                        }
                        return 0;
                    }
                    """,
                    pre_copy_count,
                )
                if clicked:
                    await asyncio.sleep(0.06)
                    clip = await self._page.evaluate("navigator.clipboard.readText().catch(() => '')")
                    clip_str = clip.strip() if isinstance(clip, str) else ""
                    if (
                        clip_str
                        and clip_str != user_prompt.strip()
                        and clip_str != prev_reply_text.strip()
                    ):
                        log.info(f"Extracted reply via <main> copy button ({len(clip_str)} chars)")
                        return clip_str
            except Exception as e:
                log.debug(f"<main> copy button attempt failed: {e}")

            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.05)

        return ""

    async def _is_stop_button_visible(self) -> bool:
        try:
            return bool(
                await self._page.evaluate(
                    """
                    () => {
                        const btns = document.querySelectorAll(
                            'button[data-testid="stop-button"], button[aria-label="Stop answering"], button[aria-label="Stop generating"], button[aria-label="Stop streaming"]'
                        );
                        for (const b of btns) {
                            if (b.offsetWidth > 0 || b.offsetHeight > 0 || b.offsetParent !== null) return true;
                        }
                        return false;
                    }
                    """
                )
            )
        except Exception:
            return False

    async def _wait_and_extract_response(
        self,
        user_prompt: str,
        pre_dom_state: dict,
        pre_turn_signature: str | None,
        pre_seen_ids: set[str],
        prev_reply_text: str,
        timeout_ms: int,
    ) -> tuple[str, str]:
        """
        Wait for ChatGPT to finish generating (via passive WS / SSE-end + fast DOM checks,
        making ZERO polling HTTP requests so ChatGPT NEVER returns 429!), then extract
        the new reply immediately via:
        1. Newest Copy button in <main> (~60ms, zero network calls, 100% verbatim Markdown).
        2. Fast DOM extraction (~5ms, preserves code blocks & headings).
        3. Single fallback fetch to `/backend-api/conversation/{id}` (at most once).
        """
        start_mono = time.monotonic()
        last_dom_text = ""
        dom_stable_since: float | None = None
        last_dom_check = 0.0
        stream_finished = False
        target_msg_id: str | None = None
        pre_copy_count = int(pre_dom_state.get("copyCount") or 0)
        pre_md = str(pre_dom_state.get("lastMdText") or "").strip()

        while (time.monotonic() - start_mono) * 1000 < timeout_ms:
            now = time.monotonic()
            elapsed = now - start_mono

            # ── Signal 1: WebSocket `conversation-turn-complete` (exact finish) ──
            if self._turn_complete_event.is_set():
                info = self._turn_complete_info or {}
                ws_msg_id = info.get("current_message_id") or None
                if ws_msg_id and ws_msg_id in pre_seen_ids:
                    log.debug(f"Ignoring stale WS turn-complete for already-seen msg={ws_msg_id}")
                    self._turn_complete_event.clear()
                else:
                    target_msg_id = ws_msg_id
                    stream_finished = True
                    log.info(f"WS turn-complete signal at {elapsed:.2f}s (msg={target_msg_id})")
                    break

            # ── Signal 2: SSE `/f/conversation` closed — confirm not still streaming ──
            if self._post_turn_prepare_event.is_set():
                if not self._turn_complete_event.is_set():
                    await asyncio.sleep(0.15)
                if self._turn_complete_event.is_set():
                    info = self._turn_complete_info or {}
                    ws_msg_id = info.get("current_message_id") or None
                    if ws_msg_id and ws_msg_id not in pre_seen_ids:
                        target_msg_id = ws_msg_id
                        stream_finished = True
                        log.info(f"WS turn-complete signal at {elapsed:.2f}s (msg={target_msg_id})")
                        break
                if not await self._is_stop_button_visible():
                    stream_finished = True
                    log.info(f"Stream-finish signal at {elapsed:.2f}s (msg={target_msg_id})")
                    break
                # Stop button still visible -> stream wasn't actually done; clear & keep waiting
                self._post_turn_prepare_event.clear()

            # ── Signal 3: Zero-reflow passive DOM backup (once per 1.0s after 2.0s) ──
            if elapsed >= 2.0 and (now - last_dom_check) >= 1.0:
                last_dom_check = now
                try:
                    probe = await self._page.evaluate(
                        """
                        () => {
                            const stopBtns = document.querySelectorAll(
                                'button[data-testid="stop-button"], button[aria-label="Stop answering"], button[aria-label="Stop generating"], button[aria-label="Stop streaming"]'
                            );
                            let streaming = false;
                            for (const b of stopBtns) {
                                if (b.offsetParent !== null) { streaming = true; break; }
                            }
                            if (streaming) return { streaming: true, copyCount: 0, lastMd: '' };
                            const main = document.querySelector('main') || document.body;
                            const mdNodes = main.querySelectorAll('.markdown, .prose');
                            const lastMd = mdNodes.length ? (mdNodes[mdNodes.length - 1].textContent || '').trim() : '';
                            const copyBtns = Array.from(main.querySelectorAll(
                                'button[data-testid="copy-turn-action-button"], button[aria-label="Copy message"], button[aria-label="Copy response"], button[aria-label="Copy"]'
                            )).filter(b => !b.closest('pre, code'));
                            return { streaming: false, copyCount: copyBtns.length, lastMd };
                        }
                        """
                    )
                except Exception:
                    probe = None

                if isinstance(probe, dict) and not probe.get("streaming"):
                    cur_md = str(probe.get("lastMd") or "").strip()
                    cur_copy_count = int(probe.get("copyCount") or 0)

                    # New copy button appeared and not streaming -> finished immediately!
                    if cur_copy_count > pre_copy_count and cur_md and cur_md != pre_md and not is_incomplete_response_text(cur_md):
                        stream_finished = True
                        log.info(f"DOM copy-ready signal at {elapsed:.2f}s")
                        break

                    if cur_md and cur_md != pre_md and not is_incomplete_response_text(cur_md):
                        if cur_md == last_dom_text:
                            if dom_stable_since is None:
                                dom_stable_since = now
                            elif (now - dom_stable_since) >= 1.0:
                                stream_finished = True
                                log.info(f"DOM settled signal at {elapsed:.2f}s")
                                break
                        else:
                            last_dom_text = cur_md
                            dom_stable_since = None

            await asyncio.sleep(0.05)

        if not stream_finished:
            log.warning(f"Response wait timed out after {int(time.monotonic() - start_mono)}s; attempting extraction")

        # ── Extraction Step 1: Instant pure-DOM Markdown extraction (~5ms, zero clipboard hang!) ──
        # Avoids navigator.clipboard.readText() which can block 3-8s in headless/Xvfb Chrome.
        try:
            dom_direct = await _extract_via_dom(self._page, pre_turn_signature)
            if (
                dom_direct
                and dom_direct.strip()
                and dom_direct.strip() != prev_reply_text.strip()
                and dom_direct.strip() != user_prompt.strip()
                and not is_incomplete_response_text(dom_direct)
            ):
                log.info(f"Extracted reply via fast DOM ({len(dom_direct.strip())} chars)")
                return dom_direct.strip(), target_msg_id or ""
        except Exception as e:
            log.debug(f"Fast DOM extraction failed: {e}")

        # ── Extraction Step 2: Newest .markdown / .prose block inside <main> (~5ms) ──
        try:
            md_text = await self._page.evaluate(
                """
                () => {
                    const main = document.querySelector('main') || document.body;
                    const nodes = Array.from(main.querySelectorAll('.markdown, .prose'));
                    if (nodes.length === 0) return '';
                    const target = nodes[nodes.length - 1];
                    const clone = target.cloneNode(true);
                    clone.querySelectorAll('button, svg, .sr-only').forEach(el => el.remove());
                    return (clone.innerText || clone.textContent || '').trim();
                }
                """
            )
            if (
                isinstance(md_text, str)
                and md_text.strip()
                and md_text.strip() != prev_reply_text.strip()
                and md_text.strip() != str(pre_dom_state.get("lastMdText") or "").strip()
                and not is_incomplete_response_text(md_text)
            ):
                log.info(f"Extracted reply via <main> .markdown ({len(md_text.strip())} chars)")
                return md_text.strip(), target_msg_id or ""
        except Exception as e:
            log.debug(f"<main> .markdown fast extraction failed: {e}")

        # ── Extraction Step 3: Single backend API fetch (100% raw markdown, no clipboard) ──
        conv_id = self._latest_conv_id or self._extract_thread_id()
        if conv_id:
            txt, mid = await self._fetch_reply_from_api(
                conv_id,
                target_msg_id=target_msg_id,
                exclude_msg_ids=pre_seen_ids,
                min_create_time=None,
                require_finished=False,
            )
            if txt and txt.strip() != prev_reply_text.strip():
                return txt, mid or (target_msg_id or "")

        # ── Extraction Step 4: Last-resort <main> text diff fallback ──
        dom_txt = await self._extract_reply_from_dom_fallback(pre_dom_state, user_prompt, pre_turn_signature)
        if dom_txt and dom_txt.strip() != prev_reply_text.strip():
            return dom_txt, target_msg_id or ""

        return dom_txt or "", target_msg_id or ""

    # ── Navigation ──────────────────────────────────────────────

    async def new_chat(self) -> None:
        """Start a new conversation.

        Strategy order:
        1. SPA button click (avoids DNS issues, preserves browser state)
        2. JavaScript location change (no DNS lookup needed if page is loaded)
        3. Full page.goto() (last resort — may fail with DNS errors)
        """
        # Already on a fresh chat — nothing to do
        if "chatgpt.com" in self._page.url and "/c/" not in self._page.url:
            try:
                turn_count = await self._page.evaluate(
                    "document.querySelectorAll('[data-testid^=\"conversation-turn-\"]').length"
                )
                if turn_count == 0:
                    log.info("Already on a fresh chat — skipping navigation")
                    return
            except Exception:
                pass

        self._latest_conv_id = ""
        self._last_completed_message_id = ""
        self._last_reply_text = ""
        self._seen_msg_ids.clear()

        # Strategy 0: Instant keyboard shortcut (Ctrl+Shift+O — zero full-page reload!)
        try:
            await self._page.keyboard.press("Control+Shift+O")
            await asyncio.sleep(0.35)
            turn_count = await self._page.evaluate(
                "document.querySelectorAll('[data-testid^=\"conversation-turn-\"]').length"
            )
            if turn_count == 0 and "/c/" not in (self._page.url or ""):
                log.info("New chat via keyboard shortcut (Ctrl+Shift+O)")
                await self._wait_for_chat_input()
                return
        except Exception:
            pass

        # Strategy 1: SPA button click
        for selector in Selectors.NEW_CHAT_BUTTON:
            try:
                btn = await self._page.query_selector(selector)
                if btn and await btn.is_visible():
                    await btn.click()
                    log.info(f"New chat via SPA button: {selector}")
                    await asyncio.sleep(0.35)
                    # Verify we're on a fresh chat
                    try:
                        turn_count = await self._page.evaluate(
                            "document.querySelectorAll('[data-testid^=\"conversation-turn-\"]').length"
                        )
                        if turn_count == 0:
                            await self._wait_for_chat_input()
                            return
                    except Exception:
                        pass
            except Exception:
                continue

        # Strategy 2: JavaScript navigation (avoids DNS lookup)
        try:
            log.info("New chat via JS navigation...")
            await self._page.evaluate("window.location.href = '/'")
            await self._page.wait_for_load_state("domcontentloaded", timeout=15000)
            page_error = await self._detect_page_error()
            if not page_error:
                log.info("New chat started (JS navigation)")
                await self._wait_for_chat_input()
                return
        except Exception as e:
            log.warning(f"JS navigation failed: {e}")

        # Strategy 3: Full page.goto() — last resort
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            log.info(f"New chat via page.goto (attempt {attempt}/{max_attempts})...")
            try:
                await self._page.goto(
                    Config.CHATGPT_URL,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
            except Exception as e:
                log.warning(f"page.goto failed (attempt {attempt}): {e}")
                if attempt < max_attempts:
                    await asyncio.sleep(attempt * 3)
                    continue
                raise

            page_error = await self._detect_page_error()
            if page_error:
                log.error(f"Page error after goto (attempt {attempt}): {page_error}")
                if attempt < max_attempts:
                    await asyncio.sleep(attempt * 3)
                    continue
                raise RuntimeError(f"Page error persists after {max_attempts} attempts: {page_error}")

            log.info("New chat started (page.goto)")
            await self._wait_for_chat_input()
            return

    async def _wait_for_chat_input(self) -> None:
        """Wait for any chat input selector in parallel (instant instead of 10s per selector)."""
        combined = ", ".join(Selectors.CHAT_INPUT)
        try:
            await self._page.wait_for_selector(combined, timeout=8000, state="visible")
            log.debug("Chat input ready (combined selector)")
            await asyncio.sleep(0.1)
            return
        except Exception:
            log.warning("Chat input not found — page may not be fully ready")

    async def _detect_page_error(self) -> str | None:
        """Check if the current page shows a browser or ChatGPT error."""
        try:
            return await self._page.evaluate(
                """
                () => {
                    const body = document.body ? document.body.innerText : '';
                    const title = document.title || '';
                    if (body.includes('DNS_PROBE_FINISHED_NXDOMAIN')) return 'DNS_PROBE_FINISHED_NXDOMAIN';
                    if (body.includes('ERR_NAME_NOT_RESOLVED')) return 'ERR_NAME_NOT_RESOLVED';
                    if (body.includes('ERR_CONNECTION_REFUSED')) return 'ERR_CONNECTION_REFUSED';
                    if (body.includes('ERR_INTERNET_DISCONNECTED')) return 'ERR_INTERNET_DISCONNECTED';
                    if (body.includes('ERR_CONNECTION_TIMED_OUT')) return 'ERR_CONNECTION_TIMED_OUT';
                    if (title.includes("can't be reached") || title.includes("is not available"))
                        return 'page_unreachable';
                    if (body.includes('Something went wrong')) return 'ChatGPT_error';
                    return null;
                }
                """
            )
        except Exception:
            return None

    async def navigate_to_thread(self, thread_id: str) -> None:
        """Navigate to an existing conversation thread."""
        url = f"{Config.CHATGPT_URL}/c/{thread_id}"
        log.info(f"Navigating to thread: {thread_id}")
        await self._page.goto(url, wait_until="domcontentloaded")
        await random_delay(800, 1500)
        log.info(f"Thread {thread_id} loaded")

    async def get_current_thread_url(self) -> str:
        """Get the current page URL (contains thread ID if in a conversation)."""
        return self._page.url

    # ── Sidebar ─────────────────────────────────────────────────

    async def list_threads(self) -> list[dict]:
        """
        Scrape the sidebar for recent conversation threads.

        Returns a list of dicts: [{id, title, url}, ...]
        """
        threads = []
        for selector in Selectors.SIDEBAR_THREAD_LINKS:
            try:
                elements = await self._page.query_selector_all(selector)
                for el in elements:
                    href = await el.get_attribute("href") or ""
                    title = (await el.inner_text()).strip()
                    match = re.search(r"/c/([a-f0-9-]+)", href)
                    if match:
                        threads.append({
                            "id": match.group(1),
                            "title": title,
                            "url": f"{Config.CHATGPT_URL}{href}",
                        })
                if threads:
                    break
            except Exception as e:
                log.debug(f"Sidebar scrape with {selector} failed: {e}")

        log.info(f"Found {len(threads)} threads in sidebar")
        return threads

    # ── Private Helpers ─────────────────────────────────────────

    async def _extract_image_turn_text(self, previous_turn_signature: str | None = None) -> str:
        """
        Extract any text content from the latest turn (for image responses).

        Image turns may contain a title/description like:
        "Creating image • Adorable orange tabby kitten close-up"
        """
        text = await self._page.evaluate("""
            (previousSignature) => {
                let turns = Array.from(document.querySelectorAll('[data-testid^="conversation-turn-"]'));
                if (turns.length === 0) {
                    turns = Array.from(document.querySelectorAll('[data-turn="user"], [data-turn="assistant"]'));
                }
                if (turns.length === 0) return '';

                let last = null;
                for (let idx = turns.length - 1; idx >= 0; idx--) {
                    const turn = turns[idx];
                    const turnRole = turn.getAttribute('data-turn');
                    const hasAssistantRole = turnRole === 'assistant' ||
                        Boolean(turn.querySelector('[data-message-author-role="assistant"]'));
                    if (!hasAssistantRole) continue;

                    const stableId =
                        turn.getAttribute('data-turn-id') ||
                        turn.getAttribute('data-testid') ||
                        turn.id ||
                        '';
                    const signature = `${idx}:${stableId}`;
                    if (previousSignature && signature === previousSignature) {
                        return '';
                    }

                    last = turn;
                    break;
                }

                if (!last) return '';

                // Try to get descriptive text (not "ChatGPT said:" heading)
                const spans = last.querySelectorAll('span');
                const parts = [];
                for (const span of spans) {
                    const t = (span.innerText || '').trim();
                    if (t && t.length > 3 && t.length < 300 &&
                        !t.includes('ChatGPT') && !t.includes('said')) {
                        parts.push(t);
                    }
                }
                if (parts.length > 0) return parts.join(' ');

                // Fallback: full turn inner text
                const full = (last.innerText || '').trim();
                // Strip the "ChatGPT said:" prefix
                return full.replace(/^ChatGPT said:\\s*/i, '').trim();
            }
        """, previous_turn_signature)
        return text or ""

    async def _find_selector(self, selectors: list[str], name: str) -> str | None:
        """
        Try each selector in the fallback list. Return the first one that matches.
        """
        try:
            matched = await self._page.evaluate(
                """
                (selectors) => {
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el && (el.offsetWidth > 0 || el.offsetHeight > 0 || el.offsetParent !== null)) {
                            return sel;
                        }
                    }
                    return null;
                }
                """,
                selectors,
            )
            if matched:
                log.debug(f"Found {name} via fast eval: {matched}")
                return matched
        except Exception:
            pass

        combined = ", ".join(selectors)
        try:
            await self._page.wait_for_selector(combined, timeout=10000, state="visible")
            matched = await self._page.evaluate(
                """
                (selectors) => {
                    for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (el && (el.offsetWidth > 0 || el.offsetHeight > 0 || el.offsetParent !== null)) {
                            return sel;
                        }
                    }
                    return null;
                }
                """,
                selectors,
            )
            if matched:
                log.debug(f"Found {name} via combined wait: {matched}")
                return matched
        except Exception:
            pass

        log.warning(f"No working selector found for: {name}")
        return None

    async def _dismiss_overlays(self) -> None:
        """Check for and dismiss any blocking dialogs/overlays on the page."""
        try:
            result = await self._page.evaluate(
                """
                () => {
                    const info = { dismissed: [], found: [] };

                    // Check for role="dialog" overlays
                    const dialogs = document.querySelectorAll('[role="dialog"], [role="alertdialog"], dialog[open]');
                    for (const d of dialogs) {
                        const text = (d.innerText || '').trim().substring(0, 200);
                        info.found.push('dialog: ' + text);

                        // Try to find and click dismiss/close buttons
                        const closeBtn = d.querySelector(
                            'button[aria-label="Close"], button[aria-label="Dismiss"], ' +
                            'button:has(svg[data-testid="close"]), button.close'
                        );
                        if (closeBtn) {
                            closeBtn.click();
                            info.dismissed.push('dialog-close');
                        }
                    }

                    // Check for "Continue generating" button
                    const allButtons = document.querySelectorAll('button');
                    for (const btn of allButtons) {
                        const btnText = (btn.innerText || '').trim().toLowerCase();
                        if (btnText.includes('continue generating')) {
                            btn.click();
                            info.dismissed.push('continue-generating');
                        }
                    }

                    // Check for rate limit or error banners
                    const banners = document.querySelectorAll('[class*="banner"], [class*="toast"], [class*="alert"]');
                    for (const b of banners) {
                        const text = (b.innerText || '').trim().substring(0, 200);
                        if (text) info.found.push('banner: ' + text);
                    }

                    return info;
                }
                """
            )
            if result and isinstance(result, dict):
                if result.get("dismissed"):
                    log.info(f"Dismissed overlays: {result['dismissed']}")
                if result.get("found"):
                    log.debug(f"Page overlays found: {result['found']}")
        except Exception as e:
            log.debug(f"Overlay check failed: {e}")

    async def _submit_message(self, input_selector: str, text: str) -> None:
        """
        Submit the typed message via the composer Send button (or Enter key) and
        verify ChatGPT actually started submitting (POST /f/conversation, stop button,
        or composer cleared). Retries once cleanly if the first trigger didn't submit.
        """
        for attempt in range(1, 3):
            # Give React/ProseMirror up to 350ms to enable the Send button after paste
            sent = False
            for _ in range(7):
                sent = await self._click_send()
                if sent:
                    break
                await asyncio.sleep(0.05)

            if not sent:
                try:
                    await self._page.locator(input_selector).last.focus()
                except Exception:
                    pass
                await self._page.keyboard.press("Enter")
                log.debug(f"Submitted prompt via Enter key (attempt {attempt})")

            # Wait up to 2.2s (polling every 40ms) for POST /f/conversation, stop button, or empty composer
            for step in range(55):
                if self._conv_post_started:
                    return
                if step >= 8 and step % 6 == 0:
                    if await self._is_stop_button_visible():
                        return
                    try:
                        composer_empty = await self._page.evaluate(
                            """(sel) => {
                                const els = document.querySelectorAll(sel);
                                const el = els.length ? els[els.length - 1] : null;
                                if (!el) return false;
                                const v = (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT')
                                    ? (el.value || '') : (el.innerText || el.textContent || '');
                                return v.trim().length === 0;
                            }""",
                            input_selector,
                        )
                        if composer_empty:
                            # Composer cleared -> ChatGPT accepted submit; wait briefly for POST
                            for _ in range(15):
                                if self._conv_post_started:
                                    return
                                await asyncio.sleep(0.05)
                            return
                    except Exception:
                        pass
                await asyncio.sleep(0.04)

            if attempt == 1:
                log.warning("Submit did not trigger after first attempt — refocusing composer and retrying...")
                await human_type(self._page, input_selector, text)

    async def _click_send(self) -> bool:
        """Click the enabled composer send button directly inside the page."""
        clicked_sel = await self._page.evaluate(
            """
            (selectors) => {
                for (const sel of selectors) {
                    const btns = Array.from(document.querySelectorAll(sel));
                    for (let i = btns.length - 1; i >= 0; i--) {
                        const btn = btns[i];
                        if (!btn) continue;
                        const visible = btn.offsetWidth > 0 || btn.offsetHeight > 0 || btn.offsetParent !== null;
                        const disabled = btn.disabled || btn.getAttribute('aria-disabled') === 'true';
                        if (visible && !disabled) {
                            btn.click();
                            return sel;
                        }
                    }
                }
                return null;
            }
            """,
            Selectors.SEND_BUTTON,
        )
        if clicked_sel:
            log.debug(f"Send button clicked via: {clicked_sel}")
            return True
        return False

    async def _upload_files(self, file_paths: list[str]) -> None:
        """
        Upload files (images, PDFs, docs, etc.) to ChatGPT's input area.

        ChatGPT has a hidden <input type="file"> that accepts various file types.
        We set files on it directly (like drag-and-drop / file picker).
        """
        from pathlib import Path

        valid_paths = []
        for p in file_paths:
            path = Path(p)
            if path.exists() and path.is_file():
                valid_paths.append(str(path.resolve()))
            else:
                log.warning(f"File not found, skipping: {p}")

        if not valid_paths:
            log.warning("No valid files to upload")
            return

        log.info(f"Uploading {len(valid_paths)} file(s)...")

        # Find the file input element — ChatGPT has a hidden <input type="file">
        file_input = None
        for selector in Selectors.FILE_UPLOAD_INPUT:
            try:
                elements = await self._page.query_selector_all(selector)
                if elements:
                    file_input = elements[0]
                    log.debug(f"Found file input: {selector}")
                    break
            except Exception:
                continue

        if file_input:
            # Set files directly on the input element
            await file_input.set_input_files(valid_paths)
            log.info(f"Set {len(valid_paths)} file(s) on file input")
        else:
            # Fallback: use page.set_input_files with a broad selector
            log.info("No file input found via selectors, trying broad input[type=file]")
            try:
                await self._page.set_input_files("input[type='file']", valid_paths)
                log.info(f"Set {len(valid_paths)} file(s) via broad selector")
            except Exception as e:
                log.error(f"Failed to upload files: {e}")
                raise RuntimeError(f"Could not upload files: {e}")

        # Wait for files to be processed/attached (thumbnails/badges appear)
        await asyncio.sleep(3)
        # Additional wait if multiple files
        if len(valid_paths) > 1:
            await asyncio.sleep(len(valid_paths))
        log.info("File upload complete")

    def _extract_thread_id(self) -> str:
        """Extract the thread/conversation ID from the current URL."""
        url = self._page.url
        match = re.search(r"/c/([a-f0-9-]+)", url)
        return match.group(1) if match else ""
