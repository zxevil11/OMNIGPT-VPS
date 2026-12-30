"""
Human-like behavior simulation — typing, clicking, delays, mouse movement.

Makes browser automation look organic to anti-bot systems.
"""

from __future__ import annotations

import asyncio
import random

from patchright.async_api import Page

from src.config import Config
from src.log import setup_logging

log = setup_logging("human")


async def random_delay(min_ms: int | None = None, max_ms: int | None = None) -> None:
    """Sleep for a random duration (milliseconds)."""
    lo = min_ms if min_ms is not None else Config.THINKING_PAUSE_MIN
    hi = max_ms if max_ms is not None else Config.THINKING_PAUSE_MAX
    ms = random.randint(lo, hi)
    log.debug(f"Random delay: {ms}ms")
    if ms > 0:
        await asyncio.sleep(ms / 1000)


async def human_type(page: Page, selector: str, text: str) -> None:
    """
    Insert text into a contenteditable/textarea input field cleanly and instantaneously.

    Uses execCommand('insertText') which fires proper beforeinput/input
    events that ProseMirror-based editors (like ChatGPT's) require.
    Always targets the LAST matching visible element (the bottom composer)
    if multiple elements match a broad selector.
    """
    element = page.locator(selector).last
    # Focus and clear in a single JS call (avoids slow Playwright pointer actionability stalls)
    try:
        await element.evaluate(
            """(el) => {
                el.focus();
                if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                    el.value = '';
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                } else {
                    document.execCommand('selectAll', false, null);
                    document.execCommand('delete', false, null);
                }
            }""",
            timeout=5000,
        )
    except Exception as e:
        log.debug(f"Fast JS focus/clear fallback to click: {e}")
        await element.click(force=True)

    log.debug(f"Inserting {len(text)} chars into {selector}")

    # For long or multi-line prompts, ProseMirror handles a single synthetic paste
    # event in ~15ms whereas execCommand('insertText') can freeze for 20-30s.
    use_paste_first = len(text) > 200 or "\n" in text

    async def _try_paste() -> bool:
        try:
            result = await element.evaluate(
                """(el, text) => {
                    el.focus();
                    if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                        const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
                        if (setter) setter.call(el, text);
                        else el.value = text;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        return (el.value || '').length > 0 ? 'ok' : 'empty';
                    }
                    const dt = new DataTransfer();
                    dt.setData('text/plain', text);
                    const event = new ClipboardEvent('paste', {
                        bubbles: true, cancelable: true, clipboardData: dt
                    });
                    el.dispatchEvent(event);
                    const inserted = (el.innerText || el.textContent || '').trim();
                    return inserted.length > 0 ? 'ok' : 'empty';
                }""",
                text,
            )
            if result == "ok":
                log.debug("Insert via paste event succeeded")
                return True
            log.debug(f"Paste event result: {result}")
        except Exception as e:
            log.debug(f"Paste event failed: {e}")
        return False

    async def _try_exec_command() -> bool:
        try:
            result = await element.evaluate(
                """(el, text) => {
                    el.focus();
                    if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                        const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
                        if (setter) setter.call(el, text);
                        else el.value = text;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        return 'ok';
                    }
                    const ok = document.execCommand('insertText', false, text);
                    const inserted = (el.innerText || el.textContent || '').trim();
                    return (ok && inserted.length > 0) ? 'ok' : 'failed';
                }""",
                text,
            )
            if result == "ok":
                log.debug("Insert via execCommand succeeded")
                return True
            log.debug(f"execCommand result: {result}")
        except Exception as e:
            log.debug(f"execCommand failed: {e}")
        return False

    if use_paste_first:
        if await _try_paste():
            return
        if await _try_exec_command():
            return
    else:
        if await _try_exec_command():
            return
        if await _try_paste():
            return

    # Strategy 3: keyboard.insert_text() — legacy fallback
    log.debug("Falling back to keyboard.insert_text()")
    await page.keyboard.insert_text(text)
    log.debug("insert_text complete")


async def human_click(page: Page, selector: str) -> None:
    """
    Click an element with human-like behavior:
    1. Hover over element (triggers mouseover)
    2. Brief pause
    3. Click

    Uses .first to handle cases where multiple elements match.
    """
    element = page.locator(selector).first
    await element.hover()
    await asyncio.sleep(random.uniform(0.01, 0.03))
    await element.click()
    log.debug(f"Human-clicked: {selector}")


async def idle_mouse_movement(page: Page) -> None:
    """
    Simulate idle mouse movement — small random movements to look alive.
    Call this periodically while waiting for responses.
    """
    try:
        viewport = page.viewport_size
        if viewport:
            x = random.randint(100, viewport["width"] - 100)
            y = random.randint(100, viewport["height"] - 100)
            await page.mouse.move(x, y, steps=random.randint(3, 8))
            log.debug(f"Idle mouse move to ({x}, {y})")
    except Exception:
        pass  # Non-critical — don't break the flow


async def thinking_pause() -> None:
    """Simulate a 'thinking' pause before the user starts typing."""
    ms = random.randint(Config.THINKING_PAUSE_MIN, Config.THINKING_PAUSE_MAX)
    log.debug(f"Thinking pause: {ms}ms")
    if ms > 0:
        await asyncio.sleep(ms / 1000)

