"""
Auto-login helper — detects missing login and prompts user to sign in.

Used by both the FastAPI server and the TUI to automatically trigger
first-time login when no existing session is found, instead of crashing.
"""

from __future__ import annotations

import asyncio

from src.browser.manager import BrowserManager
from src.config import Config
from src.log import setup_logging

log = setup_logging("auto_login")


async def ensure_logged_in(browser: BrowserManager) -> bool:
    """
    Check if the user is logged in. If not, guide them through login.

    This replaces the need to manually run `scripts/first_login.py`.
    Opens the browser to ChatGPT, waits for the user to sign in,
    and verifies the login before returning.

    Returns True if logged in (or successfully logged in now).
    Raises RuntimeError if login fails after the user presses Enter.
    """
    if await browser.is_logged_in():
        log.info("Already logged in")
        return True

    log.info("Not logged in — starting interactive login flow")

    provider_name = "Claude" if Config.PROVIDER == "claude" else "ChatGPT"
    target_url = Config.provider_url()

    print("\n" + "=" * 60)
    print(f"  [LOGIN] {provider_name} Login Required -- First-Time Setup")
    print("=" * 60)
    print(f"\n  Browser data dir: {Config.BROWSER_DATA_DIR}")
    print(f"  Target: {target_url}")
    print(f"\n  A Chrome window is open. Please:")
    print(f"  1. Sign in to {provider_name} with your account")
    print("  2. Complete any CAPTCHA / verification checks")
    print("  3. Wait until you see the chat interface")
    print("  (Login will be detected automatically — no need to press Enter)")
    print("\n" + "=" * 60 + "\n")

    # Poll until the user finishes signing in (up to 5 minutes)
    max_wait_seconds = 300
    poll_interval = 2.0
    elapsed = 0.0
    while elapsed < max_wait_seconds:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval
        try:
            if await browser.is_logged_in():
                await asyncio.sleep(2)
                print("\n  [OK] Login verified! Session saved.")
                print("  You won't need to sign in again.\n")
                log.info("Interactive login completed successfully (auto-detected)")
                return True
        except Exception as e:
            log.debug(f"Login poll error (waiting for user): {e}")

    print("\n  [WARN] Timed out waiting for login (5 minutes).")
    log.warning("Timed out waiting for interactive login")
    return False
