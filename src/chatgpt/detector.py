"""
Response completion detector.

Primary strategy: detect completion on the newest assistant turn only,
then extract from that same turn. This avoids one-turn lag where a
previous assistant response is returned for the current request.
"""

from __future__ import annotations

import asyncio
import re
import time

from patchright.async_api import Page
from patchright._impl._errors import TargetClosedError

from src.selectors import Selectors
from src.browser.human import idle_mouse_movement
from src.log import setup_logging
from src.config import Config

log = setup_logging("detector")

# Shared DOM helper injected into page.evaluate calls so ChatGPT's
# turn containers are matched whether rendered as <article>, <section>,
# <div>, or bare [data-message-author-role] nodes.
_TURN_HELPERS_JS = """
function _getTurns() {
    var turns = Array.from(document.querySelectorAll('[data-testid^="conversation-turn-"]'));
    if (turns.length > 0) return turns;
    turns = Array.from(document.querySelectorAll('[data-turn="user"], [data-turn="assistant"]'));
    if (turns.length > 0) return turns;
    var msgs = Array.from(document.querySelectorAll('[data-message-author-role]'));
    var seen = new Set();
    var out = [];
    for (var i = 0; i < msgs.length; i++) {
        var container = msgs[i].closest('article, section, [data-testid*="turn"]') || msgs[i];
        if (!seen.has(container)) {
            seen.add(container);
            out.push(container);
        }
    }
    return out;
}
function _isAssistantTurn(turn) {
    var role = turn.getAttribute('data-turn') || turn.getAttribute('data-message-author-role');
    if (role === 'assistant') return true;
    if (role === 'user') return false;
    return Boolean(turn.querySelector('[data-message-author-role="assistant"]'));
}
function _findTurnCopyButton(turn) {
    var btns = Array.from(turn.querySelectorAll(
        'button[data-testid="copy-turn-action-button"], button[aria-label="Copy message"], button[aria-label="Copy response"], button[aria-label="Copy"]'
    ));
    for (var i = 0; i < btns.length; i++) {
        if (!btns[i].closest('pre, code')) {
            return btns[i];
        }
    }
    return null;
}
"""


def normalize_assistant_text(text: str | None) -> str:
    """Normalize extracted assistant text for validation and comparisons."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^ChatGPT said:\s*", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"^You said:\s*", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned


def is_incomplete_response_text(text: str | None) -> bool:
    """
    Heuristic: true when text looks like transient "thinking/searching" UI status.
    """
    cleaned = normalize_assistant_text(text)
    if not cleaned:
        return True

    lower = cleaned.lower()
    markers = [
        "pro thinking",
        "thinking",
        "searching for",
        "searching the web",
        "analyzing",
        "working on",
        "please wait",
        "gathering",
    ]

    if any(marker in lower for marker in markers):
        if len(cleaned) < 240:
            return True
        if lower.startswith(("pro thinking", "thinking", "searching", "analyzing", "working on", "gathering")):
            return True

    return False


def _empty_snapshot() -> dict:
    return {
        "found": False,
        "index": -1,
        "signature": None,
        "hasCopyButton": False,
        "hasImage": False,
        "text": "",
    }


async def _dump_all_turns(page: Page) -> list[dict]:
    """Dump info about all conversation turns for debugging."""
    try:
        turns = await page.evaluate(
            f"""
            () => {{
                {_TURN_HELPERS_JS}
                const turns = _getTurns();
                return turns.map((turn, idx) => {{
                    const role = turn.getAttribute('data-turn') || turn.getAttribute('data-message-author-role') || (_isAssistantTurn(turn) ? 'assistant' : 'unknown');
                    const testid = turn.getAttribute('data-testid') || '';
                    const turnId = turn.getAttribute('data-turn-id') || '';
                    const text = (turn.innerText || '').trim().substring(0, 100);
                    const buttons = turn.querySelectorAll('button').length;
                    const copyBtn = Boolean(_findTurnCopyButton(turn));
                    const tag = turn.tagName;
                    return {{ idx, tag, role, testid, turnId, text, buttons, copyBtn }};
                }});
            }}
            """
        )
        return turns or []
    except Exception as e:
        log.debug(f"_dump_all_turns failed: {e}")
        return []


async def _latest_assistant_turn_snapshot(page: Page) -> dict:
    """
    Return metadata for the latest assistant turn (article/section/div ordered).

    signature format: "<turn-index>:<stable-id>"
    where stable-id is best-effort from DOM attributes.
    """
    snapshot = await page.evaluate(
        f"""
        () => {{
            {_TURN_HELPERS_JS}
            const turns = _getTurns();

            for (let idx = turns.length - 1; idx >= 0; idx--) {{
                const turn = turns[idx];
                if (!_isAssistantTurn(turn)) continue;

                const msgNode = turn.querySelector('[data-message-id]') || turn;
                const stableId =
                    turn.getAttribute('data-turn-id') ||
                    turn.getAttribute('data-testid') ||
                    msgNode.getAttribute('data-message-id') ||
                    turn.id ||
                    '';

                const hasCopyButton = Boolean(_findTurnCopyButton(turn));

                const isStreaming = Boolean(
                    document.querySelector('button[data-testid="stop-button"], button[aria-label="Stop answering"], button[aria-label="Stop generating"], button[aria-label="Stop streaming"]') ||
                    turn.querySelector('[data-message-streaming="true"], .result-streaming')
                );

                const hasImage = Boolean(
                    turn.querySelector('img[alt="Generated image"], img[alt*="Created with"], div[id^="image-"] img, div[id^="image-"], picture img, button[aria-label*="image"] img, div[class*="group"] img') ||
                    Array.from(turn.querySelectorAll('img')).some(img => {{
                        const src = img.src || '';
                        if (!src || src.includes('avatar') || src.includes('profile') || src.includes('gravatar')) return false;
                        if (src.includes('oaiusercontent') || src.includes('oaidalle') || src.includes('estuary') || src.includes('backend-api') || src.includes('blob:')) return true;
                        const w = img.naturalWidth || img.width || img.clientWidth || 0;
                        return w > 100;
                    }})
                );

                const contentEl = turn.querySelector('.markdown, .prose, [data-message-author-role="assistant"]') || turn;
                const text = (contentEl.innerText || turn.innerText || '').trim();
                const isDone = (hasCopyButton || hasImage) && !isStreaming;

                return {{
                    found: true,
                    index: idx,
                    signature: `${{idx}}:${{stableId}}`,
                    hasCopyButton,
                    hasImage,
                    isStreaming,
                    isDone,
                    text,
                }};
            }}

            return {{
                found: false,
                index: -1,
                signature: null,
                hasCopyButton: false,
                hasImage: false,
                isStreaming: false,
                isDone: false,
                text: '',
            }};
        }}
        """
    )

    if not isinstance(snapshot, dict):
        return _empty_snapshot()

    normalized = _empty_snapshot()
    normalized.update(snapshot)
    return normalized


async def get_latest_assistant_turn_signature(page: Page) -> str | None:
    """Return signature for the latest assistant turn, if available."""
    snapshot = await _latest_assistant_turn_snapshot(page)
    signature = snapshot.get("signature")
    return signature if isinstance(signature, str) and signature else None


async def count_assistant_messages(page: Page) -> int:
    """Count assistant turns across all supported ChatGPT DOM layouts."""
    count = await page.evaluate(
        f"""
        () => {{
            {_TURN_HELPERS_JS}
            const turns = _getTurns();
            let total = 0;
            for (const turn of turns) {{
                if (_isAssistantTurn(turn)) total++;
            }}
            return total;
        }}
        """
    )
    return int(count or 0)


async def _detect_image_in_latest_turn(page: Page, previous_turn_signature: str | None = None) -> bool:
    """Check if the newest assistant turn (not previous turn) contains an image."""
    snapshot = await _latest_assistant_turn_snapshot(page)
    signature = snapshot.get("signature")
    is_new_turn = bool(snapshot.get("found")) and (
        previous_turn_signature is None
        or (isinstance(signature, str) and signature != previous_turn_signature)
    )
    return bool(is_new_turn and snapshot.get("hasImage"))


async def _count_copy_buttons(page: Page) -> int:
    """Count assistant turns that currently expose a copy button."""
    count = await page.evaluate(
        f"""
        () => {{
            {_TURN_HELPERS_JS}
            const turns = _getTurns();
            let total = 0;
            for (const turn of turns) {{
                if (!_isAssistantTurn(turn)) continue;
                if (_findTurnCopyButton(turn)) total++;
            }}
            return total;
        }}
        """
    )
    return int(count or 0)


async def _wait_for_new_turn_signature(
    page: Page,
    previous_turn_signature: str,
    timeout_ms: int,
) -> bool:
    """Wait until latest assistant-turn signature differs from previous one."""
    elapsed = 0
    poll_interval = Config.POLL_INTERVAL_MS / 1000
    heartbeat = 10

    while elapsed * 1000 < timeout_ms:
        snapshot = await _latest_assistant_turn_snapshot(page)
        signature = snapshot.get("signature")
        if isinstance(signature, str) and signature and signature != previous_turn_signature:
            log.debug(f"New assistant turn detected: {signature} (prev: {previous_turn_signature})")
            return True

        if elapsed > 0 and elapsed % heartbeat == 0:
            log.debug(f"Still waiting for new assistant turn... ({int(elapsed)}s)")

        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

    log.debug("Timed out waiting for a new assistant-turn signature")
    return False


async def wait_for_response_complete(
    page: Page,
    expected_msg_count: int | None = None,
    timeout_ms: int | None = None,
    previous_turn_signature: str | None = None,
) -> bool:
    """
    Wait until ChatGPT finishes generating the current response.

    Uses latest-turn alignment to avoid returning stale previous-turn output.
    """
    timeout = timeout_ms or Config.RESPONSE_TIMEOUT
    log.info(f"Waiting for response (timeout: {timeout}ms)...")

    pre_copy_count = await _count_copy_buttons(page)
    log.debug(f"Copy buttons before send: {pre_copy_count}")

    if previous_turn_signature:
        log.debug(f"Previous assistant turn signature: {previous_turn_signature}")
        await _wait_for_new_turn_signature(page, previous_turn_signature, timeout_ms=3000)
    elif expected_msg_count is not None:
        log.debug(f"Waiting for assistant message #{expected_msg_count}...")
        waited = 0
        while waited < 3000:
            current_count = await count_assistant_messages(page)
            if current_count >= expected_msg_count:
                log.debug(f"Assistant message target reached (count: {current_count})")
                break
            await asyncio.sleep(0.1)
            waited += 100

    log.debug("Waiting for copy button or image on latest assistant turn...")
    completed = await _wait_for_copy_button_or_image(page, timeout, previous_turn_signature)
    if completed == "copy":
        log.info("Response complete — copy button appeared on latest turn")
        return True
    if completed == "image":
        log.info("Response complete — generated image detected on latest turn")
        return True

    log.info("Copy/image completion not detected, trying stop-button strategy...")
    try:
        result = await _wait_via_stop_button(page, timeout)
        if result:
            return True
    except Exception as e:
        log.debug(f"Stop button strategy failed: {e}")

    log.info("Falling back to text-stability detection...")
    try:
        return await _wait_via_text_stability(page, timeout, previous_turn_signature)
    except Exception as e:
        log.error(f"All strategies failed: {e}")
        return False


async def _check_page_error(page: Page) -> str | None:
    """Check if the page is showing an error state (DNS failure, crash, etc.).

    Returns error description string if an error is detected, None otherwise.
    """
    try:
        error = await page.evaluate(
            """
            () => {
                // Chrome error pages
                const body = document.body ? document.body.innerText : '';
                if (body.includes('DNS_PROBE_FINISHED_NXDOMAIN')) return 'DNS_PROBE_FINISHED_NXDOMAIN';
                if (body.includes('ERR_NAME_NOT_RESOLVED')) return 'ERR_NAME_NOT_RESOLVED';
                if (body.includes('ERR_CONNECTION_REFUSED')) return 'ERR_CONNECTION_REFUSED';
                if (body.includes('ERR_INTERNET_DISCONNECTED')) return 'ERR_INTERNET_DISCONNECTED';
                if (body.includes('ERR_CONNECTION_TIMED_OUT')) return 'ERR_CONNECTION_TIMED_OUT';
                // ChatGPT error states
                if (body.includes('Something went wrong')) return 'ChatGPT_something_went_wrong';
                if (body.includes("We're experiencing high demand")) return 'ChatGPT_high_demand';
                if (document.title && document.title.includes('is not available')) return 'page_not_available';
                return null;
            }
            """
        )
        return error
    except Exception:
        return None


async def _wait_for_copy_button_or_image(
    page: Page,
    timeout_ms: int,
    previous_turn_signature: str | None = None,
) -> str | None:
    """
    Wait for either copy-button readiness, generated image, or settled non-streaming text
    on the latest assistant turn.

    Returns "copy", "image", or None if timed out.
    """
    start_mono = time.monotonic()
    poll_interval = max(Config.POLL_INTERVAL_MS, 100) / 1000
    heartbeat = 10.0
    next_heartbeat = heartbeat
    first_snapshot_logged = False

    last_text = ""
    stable_since: float | None = None
    elapsed = 0.0

    while (time.monotonic() - start_mono) * 1000 < timeout_ms:
        elapsed = time.monotonic() - start_mono
        try:
            snapshot = await _latest_assistant_turn_snapshot(page)
        except TargetClosedError:
            log.error("Page/browser closed while waiting for response")
            return None
        except Exception as e:
            log.warning(f"Snapshot failed ({type(e).__name__}): {e}")
            await asyncio.sleep(poll_interval)
            continue

        signature = snapshot.get("signature")
        is_new_turn = bool(snapshot.get("found")) and (
            previous_turn_signature is None
            or (isinstance(signature, str) and signature != previous_turn_signature)
        )

        current_text = (snapshot.get("text") if isinstance(snapshot.get("text"), str) else "").strip()
        if is_new_turn and current_text and current_text == last_text:
            if stable_since is None:
                stable_since = time.monotonic()
        else:
            stable_since = None
            last_text = current_text

        stable_for = (time.monotonic() - stable_since) if stable_since is not None else 0.0

        # Log the first snapshot for diagnostics
        if not first_snapshot_logged and elapsed >= 2:
            first_snapshot_logged = True
            turn_text = current_text[:200]
            all_turns = await _dump_all_turns(page)
            log.debug(
                f"First snapshot at {int(elapsed)}s | "
                f"prev_sig={previous_turn_signature} cur_sig={signature} "
                f"is_new={is_new_turn} copy={snapshot.get('hasCopyButton')} "
                f"streaming={snapshot.get('isStreaming')} "
                f"text[:{len(turn_text)}]={turn_text!r}"
            )
            log.debug(f"All turns ({len(all_turns)}): {all_turns}")

        if is_new_turn:
            if snapshot.get("isDone"):
                await asyncio.sleep(0.15)
                log.info(f"Response complete (isDone=True) on turn {signature}")
                return "copy" if snapshot.get("hasCopyButton") else "image"

            if (
                not snapshot.get("isStreaming")
                and current_text
                and not is_incomplete_response_text(current_text)
                and stable_for >= 1.5
            ):
                log.info(f"Response complete (text settled {stable_for:.1f}s, not streaming) on turn {signature}")
                return "copy"

        if elapsed >= next_heartbeat:
            next_heartbeat = elapsed + heartbeat
            # Diagnostic: log what we see on the latest assistant turn
            turn_text = current_text[:200]
            log.debug(
                f"Still waiting for copy/image... ({int(elapsed)}s) | "
                f"sig={signature} is_new={is_new_turn} "
                f"copy={snapshot.get('hasCopyButton')} "
                f"streaming={snapshot.get('isStreaming')} "
                f"text[:{len(turn_text)}]={turn_text!r}"
            )

            # Dump all turn info for debugging
            all_turns = await _dump_all_turns(page)
            log.debug(f"All turns: {all_turns}")

            await idle_mouse_movement(page)

            # Check for page-level errors every heartbeat to fail fast
            page_error = await _check_page_error(page)
            if page_error:
                log.error(f"Page error detected while waiting: {page_error}")
                return None

        await asyncio.sleep(poll_interval)

    # Diagnostic: save screenshot on timeout
    try:
        await page.screenshot(path="logs/detector_timeout.png")
        log.info("Saved timeout screenshot to logs/detector_timeout.png")
    except Exception as e:
        log.debug(f"Could not save timeout screenshot: {e}")

    log.warning(f"Neither copy button nor image found after {int(elapsed)}s")
    return None


async def _wait_via_stop_button(page: Page, timeout_ms: int) -> bool:
    """Wait for stop button appear -> disappear cycle."""
    stop_selector = ", ".join(Selectors.STOP_BUTTON)
    log.debug("Waiting for stop button to appear...")

    try:
        await page.wait_for_selector(stop_selector, state="visible", timeout=15000)
        log.info("Stop button appeared — response is streaming")
    except Exception:
        log.debug("Stop button never appeared (short response or selector changed)")
        return False

    log.debug("Waiting for stop button to disappear...")
    heartbeat_interval = 10
    elapsed = 0

    while elapsed * 1000 < timeout_ms:
        try:
            await page.wait_for_selector(stop_selector, state="hidden", timeout=heartbeat_interval * 1000)
            log.info("Stop button disappeared — streaming done")
            return True
        except Exception:
            elapsed += heartbeat_interval
            log.debug(f"Still streaming... ({elapsed}s elapsed)")
            await idle_mouse_movement(page)

    log.warning(f"Timed out after {elapsed}s waiting for stop button")
    return False


async def _wait_via_text_stability(
    page: Page,
    timeout_ms: int,
    previous_turn_signature: str | None = None,
) -> bool:
    """
    Last resort: poll latest assistant-turn text and wait until stable.

    If previous_turn_signature is provided, ignores stabilization on that old turn.
    """
    stable_count = 0
    required_stable = 3
    last_text = ""
    elapsed = 0
    poll_interval = Config.POLL_INTERVAL_MS / 1000

    while elapsed * 1000 < timeout_ms:
        snapshot = await _latest_assistant_turn_snapshot(page)
        signature = snapshot.get("signature")
        text = snapshot.get("text") if isinstance(snapshot.get("text"), str) else ""

        if previous_turn_signature and signature == previous_turn_signature:
            stable_count = 0
            last_text = ""
            await asyncio.sleep(poll_interval)
            elapsed += poll_interval
            continue

        if text and text == last_text:
            stable_count += 1
            log.debug(f"Text stable ({stable_count}/{required_stable})")
            if stable_count >= required_stable:
                if is_incomplete_response_text(text) and not bool(snapshot.get("hasCopyButton")):
                    log.debug("Stable text looks like transient thinking status; continuing wait")
                    stable_count = 0
                    last_text = text
                    await asyncio.sleep(poll_interval)
                    elapsed += poll_interval
                    continue
                log.info("Response text stabilized — complete")
                return True
        else:
            stable_count = 0
            last_text = text

        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

    log.warning(f"Text stability timed out after {int(elapsed)}s")
    return False


async def extract_last_response_via_copy(
    page: Page,
    previous_turn_signature: str | None = None,
) -> str:
    """
    Extract latest assistant response by clicking copy on the latest turn.

    Never intentionally copies from previous_turn_signature when provided.
    """
    log.debug("Attempting extraction via latest-turn copy button...")

    try:
        await page.context.grant_permissions(["clipboard-read", "clipboard-write"])

        if previous_turn_signature:
            await _wait_for_new_turn_signature(page, previous_turn_signature, timeout_ms=8000)

        pre_clipboard = await page.evaluate("navigator.clipboard.readText().catch(() => '')")
        await page.evaluate("navigator.clipboard.writeText('').catch(() => {})")

        click_result = await page.evaluate(
            f"""
            function(previousSignature) {{
                {_TURN_HELPERS_JS}
                var turns = _getTurns();

                for (var idx = turns.length - 1; idx >= 0; idx--) {{
                    var turn = turns[idx];
                    if (!_isAssistantTurn(turn)) continue;

                    var msgNode = turn.querySelector('[data-message-id]') || turn;
                    var stableId =
                        turn.getAttribute('data-turn-id') ||
                        turn.getAttribute('data-testid') ||
                        msgNode.getAttribute('data-message-id') ||
                        turn.id ||
                        '';
                    var signature = idx + ':' + stableId;

                    if (previousSignature && signature === previousSignature) {{
                        return {{ clicked: false, reason: 'stale-turn', signature: signature }};
                    }}

                    // Only select turn-level copy button (NOT code-block copy button)
                    var btn = _findTurnCopyButton(turn);
                    if (!btn) {{
                        return {{ clicked: false, reason: 'no-turn-copy-button', signature: signature }};
                    }}

                    btn.click();
                    return {{ clicked: true, reason: 'ok', signature: signature }};
                }}

                return {{ clicked: false, reason: 'no-assistant-turn', signature: null }};
            }}
            """,
            previous_turn_signature,
        )

        if isinstance(click_result, dict) and click_result.get("clicked"):
            await asyncio.sleep(0.3)
            content = await page.evaluate("navigator.clipboard.readText().catch(() => '')")
            if content and content.strip() and content.strip() != str(pre_clipboard).strip():
                log.info(
                    "Extracted via copy button (latest-turn): "
                    f"{len(content)} chars, turn={click_result.get('signature')}"
                )
                return content.strip()
            log.debug("Clipboard unchanged/empty after latest-turn copy click")
        else:
            reason = click_result.get("reason") if isinstance(click_result, dict) else "unknown"
            log.debug(f"Latest-turn copy click not used: {reason}")

    except Exception as e:
        log.warning(f"Copy button extraction failed: {e}")

    log.info("Falling back to latest-turn DOM extraction...")
    return await _extract_via_dom(page, previous_turn_signature)


async def _extract_via_dom(
    page: Page,
    previous_turn_signature: str | None = None,
) -> str:
    """DOM extraction: parses full assistant response including full code blocks with language tags."""
    text = await page.evaluate(
        f"""
        function(previousSignature) {{
            {_TURN_HELPERS_JS}
            var turns = _getTurns();

            for (var idx = turns.length - 1; idx >= 0; idx--) {{
                var turn = turns[idx];
                if (!_isAssistantTurn(turn)) continue;

                var msgNode = turn.querySelector('[data-message-id]') || turn;
                var stableId =
                    turn.getAttribute('data-turn-id') ||
                    turn.getAttribute('data-testid') ||
                    msgNode.getAttribute('data-message-id') ||
                    turn.id ||
                    '';
                var signature = idx + ':' + stableId;

                if (previousSignature && signature === previousSignature) {{
                    return '';
                }}

                // Find main assistant turn content container
                var container = turn.querySelector('.markdown, .prose, [data-message-author-role="assistant"]') || turn;
                var clone = container.cloneNode(true);

                // Remove UI control buttons (Copy, Edit, Share, Like, Dislike, SVGs, etc.)
                var uiElements = clone.querySelectorAll(
                    'button, svg, [data-testid="copy-turn-action-button"], .sr-only, div[class*="text-token-text-tertiary"]'
                );
                uiElements.forEach(function(el) {{ el.remove(); }});

                // Process code blocks (<pre>) to extract 100% full untruncated code with language tags
                var pres = clone.querySelectorAll('pre');
                pres.forEach(function(pre) {{
                    var lang = '';
                    var codeEl = pre.querySelector('code') || pre;
                    var cName = codeEl.className || '';
                    var langIdx = cName.indexOf('language-');
                    if (langIdx !== -1) {{
                        lang = cName.substring(langIdx + 9).split(' ')[0].trim();
                    }} else {{
                        var headerEl = pre.querySelector('div, span');
                        if (headerEl) {{
                            var txt = (headerEl.innerText || '').trim();
                            if (txt && !txt.toLowerCase().includes('copy') && txt.length < 20) {{
                                lang = txt;
                            }}
                        }}
                    }}

                    var fullCode = (codeEl.textContent || codeEl.innerText || '').trim();
                    var mdNode = document.createTextNode('\\n\\n```' + lang + '\\n' + fullCode + '\\n```\\n\\n');
                    if (pre.parentNode) {{
                        pre.parentNode.replaceChild(mdNode, pre);
                    }}
                }});

                // Convert headings h1-h6
                for (var h = 1; h <= 6; h++) {{
                    var headings = clone.querySelectorAll('h' + h);
                    var prefix = '';
                    for (var p = 0; p < h; p++) prefix += '#';
                    prefix += ' ';
                    headings.forEach(function(el) {{
                        var txt = (el.innerText || el.textContent || '').trim();
                        var textNode = document.createTextNode('\\n\\n' + prefix + txt + '\\n\\n');
                        if (el.parentNode) el.parentNode.replaceChild(textNode, el);
                    }});
                }}

                var fullText = (clone.innerText || clone.textContent || '').trim();
                return fullText.replace(/\\n{{3,}}/g, '\\n\\n');
            }}

            return '';
        }}
        """,
        previous_turn_signature,
    )

    if text and str(text).strip():
        cleaned = normalize_assistant_text(str(text))
        if is_incomplete_response_text(cleaned):
            log.debug("Latest-turn DOM text looks incomplete/transient; waiting for a fuller reply")
            return ""
        log.debug(f"Extracted via DOM (latest-turn): {len(cleaned)} chars")
        return cleaned

    log.error("Could not extract any latest assistant response")
    return ""


# Keep old name as alias for backward compat
extract_last_response = extract_last_response_via_copy
