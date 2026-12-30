"""
Browser lifecycle manager — launch, persist, close.

Uses a persistent Chrome context so the user only signs in once.
Session data (cookies, localStorage, IndexedDB) survives restarts.
"""

from __future__ import annotations

import os
import random
import signal
import socket
import sys
from pathlib import Path
from patchright.async_api import async_playwright, BrowserContext, Page, Playwright

from src.config import Config
from src.browser.stealth import apply_stealth
from src.browser.xvfb import VirtualDisplay
from src.log import setup_logging

log = setup_logging("browser")


def _resolve_domains_for_chrome() -> str:
    """
    Pre-resolve key domains via the OS and return a --host-resolver-rules
    string for Chrome.

    Chrome's built-in DNS client (even with --disable-features=AsyncDns)
    is unreliable — it can return DNS_PROBE_FINISHED_NXDOMAIN for domains
    that the OS resolver handles fine.  By pre-resolving here and passing
    the IPs via --host-resolver-rules, Chrome bypasses its own resolver
    entirely and the problem disappears.

    Returns empty string if all resolutions fail.
    """
    domains = [
        "chatgpt.com",
        "ws.chatgpt.com",
        "cdn.oaistatic.com",
        "oaistatic.com",
        "oaiusercontent.com",
        "files.oaiusercontent.com",
        "ab.chatgpt.com",
        "auth.openai.com",
        "auth0.openai.com",
        "openai.com",
        "api.openai.com",
        "platform.openai.com",
        "challenges.cloudflare.com",
        "static.cloudflareinsights.com",
        "tcr9i.chat.openai.com",
        # Claude domains
        "claude.ai",
        "api.claude.ai",
        "cdn.claude.ai",
        "anthropic.com",
        "www.anthropic.com",
    ]
    rules = []
    chatgpt_ip = None
    openai_ip = None
    oaiuser_ip = None

    for domain in domains:
        try:
            ip = socket.gethostbyname(domain)
            rules.append(f"MAP {domain} {ip}")
            log.debug(f"DNS pre-resolve: {domain} -> {ip}")
            if domain == "chatgpt.com":
                chatgpt_ip = ip
            elif domain == "openai.com":
                openai_ip = ip
            elif domain == "oaiusercontent.com":
                oaiuser_ip = ip
        except Exception as e:
            log.warning(f"DNS pre-resolve failed: {domain} -> {e}")

    # Add wildcard fallback rules for WebSockets and CDN subdomains
    if chatgpt_ip:
        rules.append(f"MAP *.chatgpt.com {chatgpt_ip}")
    if openai_ip:
        rules.append(f"MAP *.openai.com {openai_ip}")
    if oaiuser_ip:
        rules.append(f"MAP *.oaiusercontent.com {oaiuser_ip}")

    if rules:
        result = ", ".join(rules)
        log.info(f"Chrome host-resolver-rules: {len(rules)} domains mapped (including WebSockets)")
        return result
    return ""


def _cleanup_stale_locks(data_dir: Path) -> None:
    """
    Remove stale lock / journal / WAL files that prevent browser launch.

    After a crash, Chromium leaves behind:
    - SingletonLock/Socket/Cookie — prevents new instance from using data dir.
    - *-journal, *-wal, *-shm — SQLite journal/WAL files that cause
      "database is locked" errors (UKM, Top Sites, History, etc.)

    We also attempt to kill any orphan Chromium processes that are using
    our user-data-dir.
    """
    import subprocess

    # 1. Kill ONLY orphan Chromium processes bound to OUR specific user_data_dir
    #    (never blindly kill unrelated browsers on the host/VPS).
    data_dir_str = str(data_dir)
    if not sys.platform.startswith("win"):
        try:
            result = subprocess.run(
                ["pkill", "-9", "-f", data_dir_str],
                capture_output=True, timeout=3
            )
            if result.returncode == 0:
                log.info(f"Killed orphan browser processes using '{data_dir_str}'")
                import time
                time.sleep(0.8)
        except Exception:
            pass  # Non-critical

    # 2. Remove singleton lock files
    lock_files = ["SingletonLock", "SingletonSocket", "SingletonCookie"]
    for name in lock_files:
        path = data_dir / name
        if path.exists():
            try:
                path.unlink()
                log.info(f"Removed stale lock file: {name}")
            except Exception as e:
                log.warning(f"Could not remove {name}: {e}")

    # 3. Do NOT delete SQLite *-journal / *-wal / *-shm files here.
    #    Chrome stores active session cookies and storage in SQLite WAL files;
    #    deleting them before Chrome checkpoints them wipes saved logins.

    # 4. Clear ALL network / DNS / cache state that can corrupt Chrome's
    #    resolver and cause DNS_PROBE_FINISHED_NXDOMAIN for every domain.
    #    Chrome's built-in DNS client stores state in the persistent profile
    #    that survives restarts and can poison resolution for ALL sites.
    import shutil

    # 4a. Delete network state files (DNS, QUIC, HTTP/3 connection cache)
    network_files = [
        "Default/Network Persistent State",
        "Default/Network Action Predictor",
        "Default/TransportSecurity",
        "Default/Reporting and NEL",
        "Default/SCT Auditing Pending Reports",
        "Default/ServerCertificate",
        "Default/DIPS",
        "Default/Safe Browsing Cookies",
    ]
    for rel_path in network_files:
        fpath = data_dir / rel_path
        if fpath.exists():
            try:
                fpath.unlink()
                log.info(f"Cleared network state: {rel_path}")
            except Exception:
                pass

    # 4b. Delete cache directories (HTTP cache, compiled JS, GPU shaders).
    #     These can grow large and contain stale connection/DNS info.
    cache_dirs = [
        "Default/Cache",
        "Default/Code Cache",
        "Default/GPUCache",
        "Default/DawnGraphiteCache",
        "Default/DawnWebGPUCache",
        "Default/Service Worker",
        "GrShaderCache",
        "GraphiteDawnCache",
        "ShaderCache",
    ]
    for rel_dir in cache_dirs:
        dpath = data_dir / rel_dir
        if dpath.exists() and dpath.is_dir():
            try:
                shutil.rmtree(dpath, ignore_errors=True)
                log.info(f"Cleared cache directory: {rel_dir}")
            except Exception:
                pass


class BrowserManager:
    """Manages a single persistent Chromium browser context (headless/invisible by default)."""

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._xvfb: VirtualDisplay | None = None
        self.launch_mode: str = "headless"

    async def start(self, visible: bool = False, prefer_xvfb: bool = False) -> Page:
        """
        Launch a persistent Chrome context with stealth and VPS-safe invisible settings.

        In VPS / default CLI mode (visible=False):
        - Uses true headless Chromium (`headless=True`) with zero visible window and zero taskbar icon.
        - On Linux VPS, if `VPS_USE_XVFB=true` (or `prefer_xvfb=True` / `HEADLESS=false` without a DISPLAY),
          automatically spawns an invisible background Xvfb virtual framebuffer.
        """
        Config.ensure_dirs()
        profile_dir = Config.browser_profile_dir()

        # Clean up stale locks from previous sessions
        _cleanup_stale_locks(profile_dir)

        log.info("Launching browser in background...")
        if os.environ.get("PLAYWRIGHT_BROWSERS_PATH") in (None, "", "0"):
            if sys.platform.startswith("win"):
                _local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(_local) / "ms-playwright")
            elif sys.platform == "darwin":
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path.home() / "Library" / "Caches" / "ms-playwright")
            else:
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path.home() / ".cache" / "ms-playwright")
        self._playwright = await async_playwright().start()

        # Randomize viewport slightly to avoid fingerprint consistency
        width = Config.VIEWPORT_WIDTH + random.randint(-20, 20)
        height = Config.VIEWPORT_HEIGHT + random.randint(-20, 20)

        chrome_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=AsyncDns,DnsOverHttps",
            "--dns-prefetch-disable",
            "--disable-background-networking",
            "--disable-infobars",
        ]

        is_linux = sys.platform.startswith("linux")
        use_xvfb = False

        # Determine whether to run pure headless or invisible Xvfb virtual display
        if visible:
            is_headless = False
            self.launch_mode = "visible"
            chrome_args.append("--window-position=100,100")
        else:
            wants_xvfb = (
                is_linux
                and (
                    prefer_xvfb
                    or Config.VPS_USE_XVFB == "true"
                    or (not Config.HEADLESS and not os.environ.get("DISPLAY"))
                )
            )
            if wants_xvfb and VirtualDisplay.is_available():
                self._xvfb = VirtualDisplay(width=width, height=height)
                disp = self._xvfb.start()
                if disp:
                    use_xvfb = True
                    is_headless = False
                    self.launch_mode = f"xvfb ({disp})"
                    # Force Chromium onto the invisible Xvfb X11 screen (never Wayland/WSLg)
                    chrome_args.append("--ozone-platform=x11")
                else:
                    is_headless = True
                    self.launch_mode = "headless"
            else:
                is_headless = True
                self.launch_mode = "headless"

        if is_headless:
            # Modern headless mode: completely invisible, no window, no taskbar icon
            chrome_args.extend([
                "--disable-gpu",
                "--mute-audio",
            ])

        # Linux VPS / Docker container safety flags (prevents /dev/shm crashes & sandbox errors as root)
        if is_linux or os.path.exists("/.dockerenv") or os.environ.get("DISPLAY") == ":99":
            chrome_args.extend([
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
            ])

        # Pre-resolve domains via the OS and hardcode the IPs for Chrome.
        resolver_rules = _resolve_domains_for_chrome()
        if resolver_rules:
            chrome_args.append(f"--host-resolver-rules={resolver_rules}")

        launch_env = dict(os.environ)
        if use_xvfb and self._xvfb and self._xvfb.display:
            launch_env["DISPLAY"] = self._xvfb.display
            launch_env["XDG_SESSION_TYPE"] = "x11"
            launch_env.pop("WAYLAND_DISPLAY", None)
        elif is_headless:
            launch_env.pop("WAYLAND_DISPLAY", None)

        launch_kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=is_headless,
            slow_mo=Config.SLOW_MO,
            viewport={"width": width, "height": height},
            locale="en-US",
            timezone_id="America/Los_Angeles",
            args=chrome_args,
            env=launch_env,
        )

        # On headless Linux VPS, prefer bundled Patchright Chromium first unless Chrome is installed
        try:
            self._context = await self._playwright.chromium.launch_persistent_context(
                channel="chrome", **launch_kwargs
            )
            log.info(f"Launched with system Chrome ({self.launch_mode})")
        except Exception:
            log.info(f"System Chrome unavailable, using bundled Chromium ({self.launch_mode})")
            self._context = await self._playwright.chromium.launch_persistent_context(
                **launch_kwargs
            )

        # Use existing page or create one
        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = await self._context.new_page()

        log.info(f"Browser ready ({self.launch_mode}, xvfb={use_xvfb}) - viewport {width}x{height}")
        return self._page

    async def _clear_dns_cache(self) -> None:
        """Clear Chrome's in-memory DNS host cache via chrome://net-internals."""
        import asyncio as _asyncio

        if self._page is None:
            return

        try:
            await self._page.goto(
                "chrome://net-internals/#dns",
                wait_until="domcontentloaded",
                timeout=10000,
            )
            await _asyncio.sleep(0.5)

            # The "Clear host cache" button ID in chrome://net-internals/#dns
            cleared = await self._page.evaluate(
                """
                () => {
                    // Try the standard button
                    const btn = document.getElementById('dns-view-clear-cache');
                    if (btn) { btn.click(); return 'clicked-dns-view-clear-cache'; }
                    // Newer Chrome: look for any button that says "Clear"
                    const buttons = Array.from(document.querySelectorAll('button'));
                    for (const b of buttons) {
                        if (b.textContent.toLowerCase().includes('clear')) {
                            b.click();
                            return 'clicked-' + b.textContent.trim();
                        }
                    }
                    return 'no-clear-button-found';
                }
                """
            )
            log.info(f"Chrome DNS cache flush: {cleared}")
            await _asyncio.sleep(0.3)

            # Also try to flush socket pools
            try:
                await self._page.goto(
                    "chrome://net-internals/#sockets",
                    wait_until="domcontentloaded",
                    timeout=5000,
                )
                await _asyncio.sleep(0.3)
                await self._page.evaluate(
                    """
                    () => {
                        const buttons = Array.from(document.querySelectorAll('button'));
                        for (const b of buttons) {
                            if (b.textContent.toLowerCase().includes('flush') ||
                                b.textContent.toLowerCase().includes('close')) {
                                b.click();
                            }
                        }
                    }
                    """
                )
                log.info("Chrome socket pools flushed")
            except Exception:
                pass  # Best-effort

        except Exception as e:
            log.warning(f"Could not clear Chrome DNS cache: {e}")

    async def apply_stealth_patches(self) -> None:
        """
        Apply stealth patches to the browser context.

        Must be called AFTER the first page navigation, not before.
        In Docker containers, applying stealth init scripts before any
        navigation causes Chrome's DNS resolver to fail.
        """
        if self._context is None:
            raise RuntimeError("Browser not started. Call start() first.")
        await apply_stealth(self._context)

    @property
    def page(self) -> Page:
        """Get the active page. Raises if browser not started."""
        if self._page is None:
            raise RuntimeError("Browser not started. Call start() first.")
        return self._page

    @property
    def context(self) -> BrowserContext:
        """Get the browser context."""
        if self._context is None:
            raise RuntimeError("Browser not started. Call start() first.")
        return self._context

    async def navigate(self, url: str) -> None:
        """Navigate to a URL and wait for page load."""
        log.info(f"Navigating to {url}")
        await self.page.goto(url, wait_until="domcontentloaded")
        log.info("Page loaded")

    async def recover_page(self) -> bool:
        """Recover from DNS / page errors / crashes by restoring page and re-navigating."""
        import asyncio as _asyncio

        target_url = Config.provider_url()
        log.info(f"Initiating page recovery to {target_url}...")

        # If page or context crashed or closed, revive it
        page_ok = False
        try:
            if self._page is not None and not self._page.is_closed():
                page_ok = True
        except Exception:
            page_ok = False

        if not page_ok:
            log.warning("Page is closed or corrupted — recreating page/context...")
            try:
                if self._context is not None and not self._context.is_closed():
                    self._page = await self._context.new_page()
                else:
                    self._page = await self.start()
            except Exception as e:
                log.warning(f"Failed to recreate page from context ({e}) — restarting browser completely...")
                try:
                    self._page = await self.start()
                except Exception as start_err:
                    log.error(f"Full browser restart failed: {start_err}")
                    return False

        # Strategy 1: JS navigation (if page active)
        try:
            log.info("Page recovery via JS navigation...")
            await self._page.evaluate(f"window.location.href = '{target_url}'")
            await self._page.wait_for_load_state("domcontentloaded", timeout=15000)
            await _asyncio.sleep(0.5)
            error = await self._page.evaluate(
                """
                () => {
                    const body = document.body ? document.body.innerText : '';
                    if (body.includes('DNS_PROBE_FINISHED_NXDOMAIN')) return 'dns';
                    if (body.includes('ERR_NAME_NOT_RESOLVED')) return 'dns';
                    if (body.includes('ERR_CONNECTION_REFUSED')) return 'conn';
                    return null;
                }
                """
            )
            if not error:
                log.info("Page recovery succeeded (JS navigation)")
                return True
            log.warning(f"JS navigation recovery still shows error: {error}")
        except Exception as e:
            log.warning(f"JS navigation recovery failed: {e}")

        # Strategy 2: page.goto() with retries
        for attempt in range(1, 4):
            try:
                log.info(f"Page recovery attempt {attempt}/3 (page.goto)...")
                await self._page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await _asyncio.sleep(0.5)

                error = await self._page.evaluate(
                    """
                    () => {
                        const body = document.body ? document.body.innerText : '';
                        if (body.includes('DNS_PROBE_FINISHED_NXDOMAIN')) return 'dns';
                        if (body.includes('ERR_NAME_NOT_RESOLVED')) return 'dns';
                        if (body.includes('ERR_CONNECTION_REFUSED')) return 'conn';
                        return null;
                    }
                    """
                )
                if error:
                    log.warning(f"Recovery attempt {attempt} still shows error: {error}")
                    await _asyncio.sleep(attempt)
                    continue

                log.info("Page recovery succeeded")
                return True

            except Exception as e:
                log.warning(f"Recovery attempt {attempt} failed: {e}")
                await _asyncio.sleep(attempt)

        log.error("Page recovery failed after all attempts")
        return False

    async def is_logged_in(self) -> bool:
        """
        Check if user is logged in by looking for chat input vs login indicators.

        Returns True if the chat interface is visible, False if login page detected.
        """
        import asyncio
        from src.selectors import Selectors
        from src.claude.selectors import ClaudeSelectors

        if Config.PROVIDER == "claude":
            chat_inputs = ClaudeSelectors.CHAT_INPUT
            login_indicators = ClaudeSelectors.LOGIN_INDICATORS
            logged_in_indicators = ClaudeSelectors.LOGGED_IN_INDICATORS
        else:
            chat_inputs = Selectors.CHAT_INPUT
            login_indicators = Selectors.LOGIN_INDICATORS
            logged_in_indicators = [
                "button[data-testid='profile-button']",
                "div[data-testid='user-menu']",
                "button[aria-label='Open profile menu']",
            ]

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                # 0. Never report logged in while on an external/OAuth login URL
                current_url = (self.page.url or "").lower()
                if any(h in current_url for h in ("auth.openai.com", "auth0.", "/auth/", "accounts.google.com", "login.microsoftonline.com", "appleid.apple.com")):
                    log.debug(f"Login check: NOT LOGGED IN (on auth URL: {current_url[:80]})")
                    return False

                # 1. Check for explicit logged-out indicators FIRST.
                #    ChatGPT's logged-out page also renders a composer/textarea,
                #    so checking login buttons/dialogs first prevents false positives.
                for selector in login_indicators:
                    try:
                        el = await self.page.query_selector(selector)
                        if el and await el.is_visible():
                            log.warning(f"Login check: NOT LOGGED IN ({selector} found)")
                            return False
                    except Exception:
                        continue

                # Also check for open auth/sign-in modals on ChatGPT
                try:
                    has_auth_dialog = await self.page.evaluate(
                        """
                        () => {
                            const dialogs = document.querySelectorAll('[role="dialog"], dialog[open]');
                            for (const d of dialogs) {
                                const text = (d.innerText || '').toLowerCase();
                                if (text.includes('log in or sign up') || text.includes('sign up or log in')) {
                                    return true;
                                }
                            }
                            return false;
                        }
                        """
                    )
                    if has_auth_dialog:
                        log.warning("Login check: NOT LOGGED IN (auth dialog visible)")
                        return False
                except Exception:
                    pass

                # 2. Check logged-in indicators (profile button / user menu)
                for selector in logged_in_indicators:
                    try:
                        el = await self.page.wait_for_selector(selector, timeout=1500, state="visible")
                        if el:
                            log.info(f"Login check: LOGGED IN ({selector} found)")
                            return True
                    except Exception:
                        continue

                # 3. Try to find a visible chat input (only reached if no login indicators appeared)
                for selector in chat_inputs:
                    try:
                        el = await self.page.wait_for_selector(selector, timeout=2000, state="visible")
                        if el:
                            log.info(f"Login check: LOGGED IN (chat input found: {selector})")
                            return True
                    except Exception:
                        continue

                # If neither input nor login button was found, wait briefly and retry
                log.debug(f"Login check attempt {attempt}/{max_attempts}: UNCERTAIN - waiting for page settle...")
                if attempt < max_attempts:
                    await asyncio.sleep(2.0)

            except Exception as e:
                log.error(f"Login check error: {e}")
                if attempt < max_attempts:
                    await asyncio.sleep(1.5)

        log.warning("Login check: NOT LOGGED IN (no chat input found on page)")
        return False

    async def close(self) -> None:
        """Gracefully close the browser context and playwright instance."""
        log.info("Closing browser...")
        try:
            if self._context:
                await self._context.close()
            if self._playwright:
                await self._playwright.stop()
        except Exception as e:
            log.error(f"Error closing browser: {e}")
        finally:
            self._context = None
            self._page = None
            self._playwright = None
            if self._xvfb is not None:
                self._xvfb.stop()
                self._xvfb = None
            log.info("Browser closed")
