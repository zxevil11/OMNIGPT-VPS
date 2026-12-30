"""
Image handler — detects, extracts, and downloads generated images.

When ChatGPT generates an image via DALL-E, the response contains:
- An <img> tag with the image URL (hosted on openai.com)
- A "Image created" text indicator
- An image title/alt text (description of what was generated)

This module:
1. Detects if the last assistant message contains generated images
2. Extracts image URLs and metadata
3. Downloads images to local disk
4. Returns ImageInfo objects with URLs and local paths
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from patchright.async_api import Page

from src.config import Config
from src.selectors import Selectors
from src.chatgpt.models import ImageInfo
from src.log import setup_logging

log = setup_logging("image_handler")


async def detect_images_in_response(page: Page) -> list[dict]:
    """
    Check the last conversation turn for generated images.

    ChatGPT DALL-E image responses appear inside the latest assistant turn with:
    - img[alt="Generated image"] or alt descriptions
    - img[src*="oaiusercontent.com"] / img[src*="oaidalle"] / img[src*="backend-api"] / blob:
    - Large images rendered in conversation cards

    Returns a list of dicts: [{url, alt, title}, ...] or empty list.
    """
    result = await page.evaluate("""
        () => {
            let turns = Array.from(document.querySelectorAll('[data-testid^="conversation-turn-"]'));
            if (turns.length === 0) {
                turns = Array.from(document.querySelectorAll('[data-turn="user"], [data-turn="assistant"]'));
            }
            if (turns.length === 0) return [];

            // Find latest assistant turn
            let lastTurn = null;
            for (let idx = turns.length - 1; idx >= 0; idx--) {
                const turn = turns[idx];
                const turnRole = turn.getAttribute('data-turn');
                const hasAssistantRole = turnRole === 'assistant' ||
                    Boolean(turn.querySelector('[data-message-author-role="assistant"]'));
                if (hasAssistantRole) {
                    lastTurn = turn;
                    break;
                }
            }
            if (!lastTurn) lastTurn = turns[turns.length - 1];

            function isGeneratedImg(img) {
                if (!img) return false;
                const src = (img.src || img.getAttribute('src') || img.getAttribute('data-src') || '').toLowerCase();
                const alt = (img.alt || '').toLowerCase();

                if (src.includes('avatar') || src.includes('profile') || src.includes('gravatar') || src.includes('svg+xml')) return false;
                if (alt.includes('user') || alt.includes('profile')) return false;
                const className = (img.className || '').toLowerCase();
                if (className.includes('avatar') || className.includes('rounded-full')) {
                    const w = img.naturalWidth || img.width || img.clientWidth || 0;
                    if (w > 0 && w <= 48) return false;
                }

                if (alt === 'generated image' || alt.includes('dall') || alt.includes('created with') || alt.includes('image created')) return true;
                if (src.includes('oaiusercontent.com') || src.includes('oaidalle') || src.includes('estuary') || src.includes('backend-api') || src.includes('blob:')) return true;
                if (img.closest('div[id^="image-"], figure, div[class*="aspect-"], div[class*="image-"], div[class*="group"]')) return true;

                const w = img.naturalWidth || img.width || img.clientWidth || 0;
                const h = img.naturalHeight || img.height || img.clientHeight || 0;
                if (w > 100 || h > 100) return true;

                return false;
            }

            const allImgs = Array.from(lastTurn.querySelectorAll('img, picture img, div[id^="image-"] img'));
            const matched = [];
            const seen = new Set();

            for (const img of allImgs) {
                const src = img.src || img.getAttribute('src') || '';
                if (!src || seen.has(src)) continue;

                if (isGeneratedImg(img)) {
                    seen.add(src);
                    const alt = img.alt || '';

                    let title = '';
                    const buttons = lastTurn.querySelectorAll('button');
                    for (const btn of buttons) {
                        const text = (btn.innerText || '').trim();
                        const bulletIdx = text.indexOf('•');
                        if (bulletIdx > -1) {
                            title = text.substring(bulletIdx + 1).trim();
                            break;
                        }
                    }
                    if (!title) {
                        const spans = lastTurn.querySelectorAll('span.text-token-text-tertiary, span');
                        for (const span of spans) {
                            const t = (span.innerText || '').trim();
                            if (t.length > 5 && t.length < 200 && !t.includes('ChatGPT') && !t.includes('said') && !t.includes('Edit')) {
                                title = t;
                                break;
                            }
                        }
                    }

                    matched.push({ url: src, alt, title });
                }
            }

            return matched;
        }
    """)

    if result:
        log.info(f"Detected {len(result)} generated image(s) in response")
        for i, img in enumerate(result):
            log.debug(f"  Image {i+1}: alt='{img.get('alt', '')[:50]}', url={img.get('url', '')[:80]}...")
    else:
        log.debug("No generated images detected in response")

    return result or []


async def download_image(page: Page, url: str, filename_hint: str = "") -> str:
    """
    Download an image from a URL using browser fetch or canvas fallback.

    Returns the local file path.
    """
    Config.ensure_dirs()

    if filename_hint:
        safe_name = re.sub(r'[^\w\s-]', '', filename_hint)[:60].strip()
        safe_name = re.sub(r'\s+', '_', safe_name)
    else:
        safe_name = hashlib.md5(url.encode()).hexdigest()[:12]

    ts = int(time.time())
    filename = f"{safe_name}_{ts}.png"
    local_path = Config.IMAGES_DIR / filename

    log.info(f"Downloading image to {local_path}...")

    try:
        image_data = await page.evaluate("""
            async (url) => {
                try {
                    const response = await fetch(url);
                    if (response.ok) {
                        const blob = await response.blob();
                        const reader = new FileReader();
                        return new Promise((resolve) => {
                            reader.onloadend = () => resolve(reader.result);
                            reader.readAsDataURL(blob);
                        });
                    }
                } catch (e) {}

                try {
                    const img = Array.from(document.querySelectorAll('img')).find(i => i.src === url);
                    if (img) {
                        const canvas = document.createElement('canvas');
                        canvas.width = img.naturalWidth || img.width || 512;
                        canvas.height = img.naturalHeight || img.height || 512;
                        const ctx = canvas.getContext('2d');
                        ctx.drawImage(img, 0, 0);
                        return canvas.toDataURL('image/png');
                    }
                } catch (e2) {}

                return null;
            }
        """, url)

        if image_data and image_data.startswith("data:"):
            import base64
            header, b64data = image_data.split(",", 1)

            if "png" in header:
                ext = ".png"
            elif "jpeg" in header or "jpg" in header:
                ext = ".jpg"
            elif "webp" in header:
                ext = ".webp"
            else:
                ext = ".png"

            filename = f"{safe_name}_{ts}{ext}"
            local_path = Config.IMAGES_DIR / filename

            raw_bytes = base64.b64decode(b64data)
            local_path.write_bytes(raw_bytes)

            size_kb = len(raw_bytes) / 1024
            log.info(f"Image saved: {local_path} ({size_kb:.1f} KB)")
            return str(local_path)

        else:
            log.warning("Failed to fetch image data via browser")

    except Exception as e:
        log.error(f"Image download failed: {e}", exc_info=True)

    try:
        import urllib.request
        urllib.request.urlretrieve(url, str(local_path))
        log.info(f"Image saved via urllib: {local_path}")
        return str(local_path)
    except Exception as e2:
        log.error(f"Fallback download also failed: {e2}")

    return ""


async def extract_images_from_response(page: Page) -> list[ImageInfo]:
    """
    Full pipeline: detect images in the last response, download them,
    and return ImageInfo objects with both URLs and local paths.
    """
    raw_images = await detect_images_in_response(page)

    if not raw_images:
        return []

    image_infos = []
    for img_data in raw_images:
        url = img_data.get("url", "")
        alt = img_data.get("alt", "")
        title = img_data.get("title", "")

        # Download the image
        hint = alt or title or "chatgpt_image"
        local_path = await download_image(page, url, filename_hint=hint)

        image_infos.append(ImageInfo(
            url=url,
            alt=alt,
            local_path=local_path,
            prompt_title=title,
        ))

    log.info(f"Processed {len(image_infos)} image(s)")
    return image_infos
