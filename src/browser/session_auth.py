"""
Headless VPS session & cookie authentication helpers.

Allows authenticating OmniGPT VPS completely from the command line (over SSH)
without needing a GUI or monitor:
  1. Import Cookie-Editor JSON file (exported from ChatGPT / Claude in your PC browser)
  2. Paste a raw session token (__Secure-next-auth.session-token or sessionKey)
  3. Import an existing browser_data directory copied from another machine
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from src.browser.manager import BrowserManager
from src.config import Config
from src.log import setup_logging

log = setup_logging("session_auth")


def _normalize_same_site(val: Any) -> str:
    if not val:
        return "Lax"
    s = str(val).strip().lower()
    if s in ("strict",):
        return "Strict"
    if s in ("none", "no_restriction"):
        return "None"
    return "Lax"


def parse_cookies_json(raw_json: str, provider: str = "chatgpt") -> list[dict[str, Any]]:
    """Parse Cookie-Editor / Playwright / Chrome JSON cookies into Playwright format."""
    data = json.loads(raw_json)
    if isinstance(data, dict) and "cookies" in data:
        data = data["cookies"]
    if not isinstance(data, list):
        raise ValueError("Cookie JSON must be a list of cookie objects.")

    default_domain = ".claude.ai" if provider == "claude" else ".chatgpt.com"
    normalized: list[dict[str, Any]] = []
    for c in data:
        if not isinstance(c, dict):
            continue
        name = c.get("name")
        value = c.get("value")
        if not name or value is None:
            continue
        domain = c.get("domain") or default_domain
        cookie: dict[str, Any] = {
            "name": str(name),
            "value": str(value),
            "domain": str(domain),
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", True)),
            "sameSite": _normalize_same_site(c.get("sameSite")),
        }
        expires = c.get("expirationDate", c.get("expires"))
        if isinstance(expires, (int, float)) and expires > 0:
            cookie["expires"] = float(expires)
        normalized.append(cookie)

    if not normalized:
        raise ValueError("No valid cookies found in the provided JSON.")
    return normalized


def build_token_cookies(token: str, provider: str = "chatgpt") -> list[dict[str, Any]]:
    """Build minimal session cookies from a pasted session token."""
    token = token.strip()
    if not token:
        raise ValueError("Session token cannot be empty.")

    if provider == "claude":
        return [
            {
                "name": "sessionKey",
                "value": token,
                "domain": ".claude.ai",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ]

    # ChatGPT uses __Secure-next-auth.session-token (on chatgpt.com)
    return [
        {
            "name": "__Secure-next-auth.session-token",
            "value": token,
            "domain": "chatgpt.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        },
        {
            "name": "__Secure-next-auth.session-token",
            "value": token,
            "domain": ".chatgpt.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        },
    ]


async def import_cookies_headless(cookies: list[dict[str, Any]]) -> tuple[bool, str]:
    """
    Launch completely invisible headless Chrome, inject cookies into the
    persistent browser_data profile, navigate to the active provider,
    and verify whether the session is logged in.
    """
    browser = BrowserManager()
    try:
        await browser.start(visible=False, prefer_xvfb=True)
        await browser.context.add_cookies(cookies)
        target_url = Config.provider_url()
        await browser.navigate(target_url)
        await browser.apply_stealth_patches()
        logged_in = await browser.is_logged_in()
        if logged_in:
            return True, f"Session verified and saved to {Config.browser_profile_dir()}"
        return (
            False,
            "Cookies were imported, but the provider did not show a logged-in chat screen yet "
            "(cookies may be expired or blocked by Cloudflare on this IP).",
        )
    except Exception as e:
        log.error(f"Headless cookie import failed: {e}", exc_info=True)
        return False, f"Cookie import failed: {e}"
    finally:
        await browser.close()


def import_profile_directory(source_dir: str | Path) -> tuple[bool, str]:
    """Copy an existing logged-in browser_data profile into Config.browser_profile_dir()."""
    src = Path(source_dir).expanduser().resolve()
    if not src.exists() or not src.is_dir():
        return False, f"Directory not found: {src}"

    dst = Config.browser_profile_dir()
    if src == dst:
        return True, f"Profile is already located at {dst}"

    try:
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("Singleton*", "*Lock*"))
        return True, f"Imported browser profile from {src} -> {dst}"
    except Exception as e:
        return False, f"Failed to import profile: {e}"


def clear_session_profile() -> tuple[bool, str]:
    """Wipe the active provider's browser profile to log out cleanly."""
    dst = Config.browser_profile_dir()
    try:
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        dst.mkdir(parents=True, exist_ok=True)
        return True, f"Cleared saved session at {dst}"
    except Exception as e:
        return False, f"Failed to clear session: {e}"
