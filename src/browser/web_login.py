"""
Zero-copy interactive browser login for OmniGPT VPS.

Makes signing in on a headless VPS effortless — no Cookie-Editor extensions,
no manually copying session tokens or cookies.json files:

1. **Web Live-Browser Login (`run_web_browser_login`)**:
   - Launches Chrome directly on the VPS (headless or invisible Xvfb).
   - Serves a temporary, token-protected interactive web viewer on the VPS
     (e.g. `http://<vps-ip>:8000/login?token=...`).
   - Open that link in your laptop or phone browser, click & type directly in
     the VPS's Chrome (supports popups like Google/Microsoft/Apple OAuth,
     scrolling, pasting passwords/2FA codes, and Cloudflare checks).
   - Automatically detects when you're signed in, saves the session into
     `browser_data`, revokes the one-time link, and closes the temporary server.

2. **Direct Local Chrome Login (`run_local_browser_login`)**:
   - When running on a machine with a display (Windows, macOS, WSLg, or
     Linux with `ssh -X`), opens a real visible Chrome window directly,
     auto-detects login, saves the session, and closes it.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import secrets
import socket
import sys
import time
import urllib.request
from typing import Any, Callable, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from src.browser.manager import BrowserManager
from src.config import Config
from src.log import setup_logging

log = setup_logging("web_login")


def can_open_local_browser() -> bool:
    """Return True if this environment appears to have a local GUI display."""
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _pick_available_port(host: str, preferred_port: int) -> int:
    """Return preferred_port if free, otherwise pick the next free port nearby."""
    bind_host = "0.0.0.0" if host in ("", "::") else host
    for candidate in [preferred_port, *range(preferred_port + 1, preferred_port + 25), 0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((bind_host, candidate))
                return s.getsockname()[1]
            except OSError:
                continue
    return preferred_port


def _detect_ips() -> tuple[str, str]:
    """Return (public_ip_or_empty, lan_ip_or_localhost) quickly without blocking."""
    lan_ip = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("8.8.8.8", 80))
            lan_ip = s.getsockname()[0]
    except Exception:
        pass

    public_ip = ""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "omnigpt-vps/1.0"})
            with urllib.request.urlopen(req, timeout=1.8) as resp:
                candidate = resp.read().decode("utf-8", errors="ignore").strip()
                if candidate and len(candidate) <= 45 and "." in candidate:
                    public_ip = candidate
                    break
        except Exception:
            continue

    return public_ip, lan_ip


async def _quick_logged_in_probe(page: Any) -> bool:
    """Fast, non-blocking check to see if the page looks logged in before full verification."""
    try:
        url = (page.url or "").lower()
        if not url:
            return False
        if any(
            h in url
            for h in (
                "auth.openai.com",
                "auth0.",
                "/auth/",
                "accounts.google.com",
                "login.microsoftonline.com",
                "appleid.apple.com",
                "challenges.cloudflare.com",
            )
        ):
            return False

        if Config.PROVIDER == "claude":
            if "claude.ai" not in url:
                return False
            return bool(
                await page.evaluate(
                    """
                    () => {
                        const txt = (document.body?.innerText || '').toLowerCase();
                        if (txt.includes('continue with google') || txt.includes('continue with email')) return false;
                        return Boolean(
                            document.querySelector('[contenteditable="true"].ProseMirror') ||
                            document.querySelector('div[contenteditable="true"][data-placeholder]')
                        );
                    }
                    """
                )
            )
        else:
            if "chatgpt.com" not in url:
                return False
            return bool(
                await page.evaluate(
                    """
                    () => {
                        const loginBtn = document.querySelector(
                            'button[data-testid="login-button"], button[data-testid="signup-button"]'
                        );
                        if (loginBtn && loginBtn.offsetParent !== null) return false;
                        const dialogs = document.querySelectorAll('[role="dialog"], dialog[open]');
                        for (const d of dialogs) {
                            const t = (d.innerText || '').toLowerCase();
                            if (t.includes('log in or sign up') || t.includes('sign up or log in')) return false;
                        }
                        return Boolean(
                            document.querySelector('button[data-testid="profile-button"]') ||
                            document.querySelector('div[data-testid="user-menu"]') ||
                            document.querySelector('button[aria-label="Open profile menu"]')
                        );
                    }
                    """
                )
            )
    except Exception:
        return False


async def _run_local_browser_login_async(timeout_seconds: int = 300) -> tuple[bool, str]:
    """Open a real visible Chrome window locally and auto-detect login completion."""
    browser = BrowserManager()
    try:
        await browser.start(visible=True)
        await browser.navigate(Config.provider_url())
        await browser.apply_stealth_patches()
        await asyncio.sleep(1.5)

        if await browser.is_logged_in():
            return True, f"Already logged in! Session verified at {Config.browser_profile_dir()}"

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(2.0)
            try:
                if browser.page.is_closed():
                    return False, "Browser window was closed before login finished."
                if await _quick_logged_in_probe(browser.page):
                    if await browser.is_logged_in():
                        await asyncio.sleep(2.0)
                        return True, f"Logged in! Session saved to {Config.browser_profile_dir()}"
            except Exception as e:
                log.debug(f"Local login poll: {e}")

        return False, f"Timed out waiting for login ({timeout_seconds}s)."
    except Exception as e:
        log.error(f"Local browser login failed: {e}", exc_info=True)
        return False, f"Could not open visible Chrome window: {e}"
    finally:
        await browser.close()


def run_local_browser_login(timeout_seconds: int = 300) -> tuple[bool, str]:
    """Synchronous entry point for local visible Chrome login."""
    return asyncio.run(_run_local_browser_login_async(timeout_seconds=timeout_seconds))


def _build_remote_login_html(provider_name: str, token: str) -> str:
    """Self-contained interactive live Chrome login web UI (zero external assets)."""
    safe_provider = provider_name.replace("<", "").replace(">", "")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>OmniGPT VPS — Live {safe_provider} Login</title>
<style>
  :root {{
    --bg: #0b0f17;
    --panel: #131a26;
    --border: #253047;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --accent: #38bdf8;
    --green: #22c55e;
    --yellow: #f59e0b;
    --red: #ef4444;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }}
  header {{
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    padding: 8px 12px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    z-index: 10;
  }}
  .brand {{
    font-weight: 700;
    color: var(--accent);
    font-size: 14px;
    margin-right: 4px;
    white-space: nowrap;
  }}
  .badge {{
    font-size: 12px;
    padding: 3px 9px;
    border-radius: 999px;
    background: #1e293b;
    color: var(--yellow);
    border: 1px solid #334155;
    white-space: nowrap;
  }}
  .badge.ok {{
    background: rgba(34, 197, 94, 0.15);
    color: var(--green);
    border-color: rgba(34, 197, 94, 0.4);
  }}
  button {{
    background: #1e293b;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    cursor: pointer;
    transition: background 0.15s;
  }}
  button:hover {{ background: #2a3952; }}
  button.primary {{
    background: #0284c7;
    border-color: #0ea5e9;
    color: #fff;
    font-weight: 600;
  }}
  button.primary:hover {{ background: #0369a1; }}
  button.success {{
    background: #16a34a;
    border-color: #22c55e;
    color: #fff;
    font-weight: 600;
  }}
  button.success:hover {{ background: #15803d; }}
  .url-bar {{
    flex: 1;
    min-width: 180px;
    background: #0b111d;
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--muted);
    padding: 5px 10px;
    font-size: 12px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  .type-bar {{
    background: #0f1623;
    border-bottom: 1px solid var(--border);
    padding: 6px 12px;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 12px;
    color: var(--muted);
  }}
  .type-bar input {{
    flex: 1;
    min-width: 160px;
    max-width: 360px;
    background: #090e17;
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 5px 9px;
    font-size: 12px;
  }}
  .tabs {{
    display: none;
    background: #0f1623;
    border-bottom: 1px solid var(--border);
    padding: 4px 12px;
    gap: 6px;
    overflow-x: auto;
  }}
  .tabs.visible {{ display: flex; }}
  .tab-btn {{
    font-size: 11px;
    padding: 3px 10px;
    max-width: 240px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .tab-btn.active {{
    background: #0284c7;
    border-color: #38bdf8;
    color: #fff;
  }}
  main {{
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 10px;
    overflow: auto;
    position: relative;
  }}
  #stage {{
    position: relative;
    display: inline-block;
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
    box-shadow: 0 12px 36px rgba(0, 0, 0, 0.55);
    outline: none;
    max-width: 100%;
    max-height: 100%;
  }}
  #stage:focus {{
    border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.35), 0 12px 36px rgba(0, 0, 0, 0.55);
  }}
  #screen {{
    display: block;
    max-width: 100%;
    max-height: calc(100vh - 125px);
    width: auto;
    height: auto;
    cursor: pointer;
    user-select: none;
    -webkit-user-drag: none;
  }}
  #click-dot {{
    position: absolute;
    width: 16px;
    height: 16px;
    margin-left: -8px;
    margin-top: -8px;
    border-radius: 50%;
    border: 2px solid var(--accent);
    background: rgba(56, 189, 248, 0.25);
    pointer-events: none;
    opacity: 0;
    transform: scale(0.5);
    transition: opacity 0.25s, transform 0.25s;
  }}
  #click-dot.show {{
    opacity: 1;
    transform: scale(1.2);
  }}
  #overlay {{
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(9, 13, 22, 0.88);
    backdrop-filter: blur(4px);
    z-index: 50;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }}
  #overlay.show {{ display: flex; }}
  .card {{
    background: var(--panel);
    border: 1px solid rgba(34, 197, 94, 0.5);
    border-radius: 12px;
    padding: 28px 32px;
    max-width: 440px;
    text-align: center;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.6);
  }}
  .card h2 {{ margin: 0 0 8px; color: var(--green); }}
  .card p {{ margin: 0; color: var(--muted); font-size: 14px; line-height: 1.5; }}
</style>
</head>
<body>
  <header>
    <span class="brand">OmniGPT VPS Chrome</span>
    <span id="status-badge" class="badge">Waiting for sign-in...</span>
    <button onclick="sendAction({{type:'back'}})" title="Back">←</button>
    <button onclick="sendAction({{type:'forward'}})" title="Forward">→</button>
    <button onclick="sendAction({{type:'reload'}})" title="Reload">↻</button>
    <input id="url-bar" class="url-bar" readonly value="Loading {safe_provider}..." />
    <button class="success" onclick="finishLogin()" title="Click if you are already signed in">✓ Save &amp; Finish</button>
  </header>

  <div class="type-bar">
    <span>Click the screen &amp; type normally (Ctrl+V works), or send text/2FA code:</span>
    <input id="paste-box" type="text" placeholder="Type or paste email, password, or 2FA code..." />
    <button class="primary" onclick="sendPasteBox(false)">Send Text</button>
    <button onclick="sendPasteBox(true)">Send + Enter</button>
    <button onclick="sendAction({{type:'key', key:'Enter'}})">Enter</button>
    <button onclick="sendAction({{type:'key', key:'Backspace'}})">⌫</button>
    <button onclick="sendAction({{type:'key', key:'Tab'}})">Tab</button>
  </div>

  <div id="tabs" class="tabs"></div>

  <main>
    <div id="stage" tabindex="0">
      <img id="screen" alt="Live VPS Chrome view" />
      <div id="click-dot"></div>
    </div>
  </main>

  <div id="overlay">
    <div class="card">
      <h2 id="overlay-title">✓ Logged in!</h2>
      <p id="overlay-msg">Your {safe_provider} session has been saved on the VPS. You can close this browser tab and return to your terminal.</p>
    </div>
  </div>

<script>
const TOKEN = {token!r};
const stage = document.getElementById('stage');
const screenImg = document.getElementById('screen');
const urlBar = document.getElementById('url-bar');
const badge = document.getElementById('status-badge');
const clickDot = document.getElementById('click-dot');
const pasteBox = document.getElementById('paste-box');
const tabsEl = document.getElementById('tabs');
const overlay = document.getElementById('overlay');
const overlayTitle = document.getElementById('overlay-title');
const overlayMsg = document.getElementById('overlay-msg');

let viewportW = 1280;
let viewportH = 720;
let finished = false;
let frameInFlight = false;
let lastBlobUrl = null;

function apiUrl(path) {{
  return path + '?token=' + encodeURIComponent(TOKEN);
}}

async function sendAction(payload) {{
  if (finished) return;
  try {{
    const res = await fetch(apiUrl('/api/input'), {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify(payload),
    }});
    if (res.ok) {{
      setTimeout(fetchFrame, 90);
    }}
  }} catch (e) {{}}
}}

function toRemoteCoords(evt) {{
  const rect = screenImg.getBoundingClientRect();
  if (!rect.width || !rect.height) return {{ x: 0, y: 0 }};
  const x = Math.round(((evt.clientX - rect.left) / rect.width) * viewportW);
  const y = Math.round(((evt.clientY - rect.top) / rect.height) * viewportH);
  return {{
    x: Math.max(0, Math.min(viewportW - 1, x)),
    y: Math.max(0, Math.min(viewportH - 1, y)),
  }};
}}

function showDot(evt) {{
  const rect = screenImg.getBoundingClientRect();
  clickDot.style.left = (evt.clientX - rect.left) + 'px';
  clickDot.style.top = (evt.clientY - rect.top) + 'px';
  clickDot.classList.add('show');
  setTimeout(() => clickDot.classList.remove('show'), 260);
}}

screenImg.addEventListener('mousedown', (e) => {{
  e.preventDefault();
  stage.focus();
  showDot(e);
  const pos = toRemoteCoords(e);
  const btn = e.button === 2 ? 'right' : (e.button === 1 ? 'middle' : 'left');
  sendAction({{ type: 'click', x: pos.x, y: pos.y, button: btn, click_count: e.detail >= 2 ? 2 : 1 }});
}});

screenImg.addEventListener('contextmenu', (e) => e.preventDefault());

screenImg.addEventListener('wheel', (e) => {{
  e.preventDefault();
  sendAction({{ type: 'wheel', dx: Math.round(e.deltaX), dy: Math.round(e.deltaY) }});
}}, {{ passive: false }});

const SPECIAL_KEYS = new Set([
  'Enter', 'Backspace', 'Tab', 'Escape', 'Delete',
  'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight',
  'Home', 'End', 'PageUp', 'PageDown', ' '
]);

stage.addEventListener('keydown', (e) => {{
  if (finished) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'v') {{
    // Let the browser's native paste event handle clipboard text cleanly
    return;
  }}
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {{
    e.preventDefault();
    sendAction({{ type: 'key', key: 'Control+a' }});
    return;
  }}
  if (e.key === ' ') {{
    e.preventDefault();
    sendAction({{ type: 'text', text: ' ' }});
    return;
  }}
  if (SPECIAL_KEYS.has(e.key)) {{
    e.preventDefault();
    sendAction({{ type: 'key', key: e.key }});
    return;
  }}
  if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {{
    e.preventDefault();
    sendAction({{ type: 'text', text: e.key }});
  }}
}});

window.addEventListener('paste', (e) => {{
  if (finished || document.activeElement === pasteBox) return;
  const text = (e.clipboardData || window.clipboardData).getData('text');
  if (text) {{
    e.preventDefault();
    sendAction({{ type: 'text', text }});
  }}
}});

pasteBox.addEventListener('keydown', (e) => {{
  if (e.key === 'Enter') {{
    e.preventDefault();
    sendPasteBox(true);
  }}
}});

async function sendPasteBox(pressEnter) {{
  const val = pasteBox.value;
  if (!val) return;
  pasteBox.value = '';
  await sendAction({{ type: 'text', text: val }});
  if (pressEnter) {{
    setTimeout(() => sendAction({{ type: 'key', key: 'Enter' }}), 120);
  }}
  stage.focus();
}}

async function finishLogin() {{
  badge.textContent = 'Saving session...';
  await sendAction({{ type: 'finish' }});
  setTimeout(pollStatus, 400);
}}

async function fetchFrame() {{
  if (finished || frameInFlight) return;
  frameInFlight = true;
  try {{
    const res = await fetch(apiUrl('/api/frame') + '&t=' + Date.now(), {{ cache: 'no-store' }});
    if (res.ok) {{
      const w = parseInt(res.headers.get('X-Viewport-W') || '0', 10);
      const h = parseInt(res.headers.get('X-Viewport-H') || '0', 10);
      if (w > 0 && h > 0) {{ viewportW = w; viewportH = h; }}
      const pageUrl = res.headers.get('X-Page-Url');
      if (pageUrl) urlBar.value = pageUrl;
      const blob = await res.blob();
      const objUrl = URL.createObjectURL(blob);
      screenImg.src = objUrl;
      if (lastBlobUrl) URL.revokeObjectURL(lastBlobUrl);
      lastBlobUrl = objUrl;
    }}
  }} catch (e) {{}}
  finally {{
    frameInFlight = false;
  }}
}}

async function pollStatus() {{
  if (finished) return;
  try {{
    const res = await fetch(apiUrl('/api/status'), {{ cache: 'no-store' }});
    if (!res.ok) return;
    const data = await res.json();
    if (data.url) urlBar.value = data.url;
    if (data.viewport && data.viewport.width) {{
      viewportW = data.viewport.width;
      viewportH = data.viewport.height;
    }}
    if (Array.isArray(data.tabs) && data.tabs.length > 1) {{
      tabsEl.classList.add('visible');
      tabsEl.innerHTML = '';
      data.tabs.forEach((tab) => {{
        const b = document.createElement('button');
        b.className = 'tab-btn' + (tab.index === data.active_tab ? ' active' : '');
        b.textContent = (tab.index + 1) + '. ' + (tab.title || tab.url || 'Tab');
        b.onclick = () => sendAction({{ type: 'switch_tab', index: tab.index }});
        tabsEl.appendChild(b);
      }});
    }} else {{
      tabsEl.classList.remove('visible');
    }}

    if (data.done) {{
      finished = true;
      badge.textContent = data.logged_in ? '✓ Logged in!' : 'Session closed';
      if (data.logged_in) badge.classList.add('ok');
      overlayTitle.textContent = data.logged_in ? '✓ Logged in!' : 'Login session ended';
      overlayMsg.textContent = data.status_text || 'You can close this tab and return to your terminal.';
      overlay.classList.add('show');
    }} else if (data.status_text) {{
      badge.textContent = data.status_text;
    }}
  }} catch (e) {{}}
}}

stage.focus();
fetchFrame();
pollStatus();
setInterval(fetchFrame, 280);
setInterval(pollStatus, 1800);
</script>
</body>
</html>"""


async def _run_web_browser_login_async(
    host: str = "0.0.0.0",
    port: int = 8000,
    timeout_seconds: int = 600,
    on_ready: Optional[Callable[[dict[str, Any]], None]] = None,
) -> tuple[bool, str]:
    """Run headless/Xvfb Chrome on the VPS and stream an interactive login page."""
    provider_name = "Claude" if Config.PROVIDER == "claude" else "ChatGPT"
    target_url = Config.provider_url()
    token = secrets.token_urlsafe(24)
    bind_port = _pick_available_port(host, port)
    public_ip, lan_ip = _detect_ips()

    browser = BrowserManager()
    uv_server: Optional[uvicorn.Server] = None
    server_task: Optional[asyncio.Task] = None
    frame_task: Optional[asyncio.Task] = None
    poll_task: Optional[asyncio.Task] = None

    try:
        # Prefer invisible Xvfb on Linux if installed (higher Cloudflare pass rate), else pure headless
        await browser.start(visible=False, prefer_xvfb=True)
        await browser.navigate(target_url)
        await browser.apply_stealth_patches()
        await asyncio.sleep(1.0)

        if await _quick_logged_in_probe(browser.page) and await browser.is_logged_in():
            return True, f"Already logged in to {provider_name}! Session verified at {Config.browser_profile_dir()}"

        state: dict[str, Any] = {
            "active_page": browser.page,
            "done": False,
            "logged_in": False,
            "status_text": f"Sign in to {provider_name} below",
            "latest_jpeg": b"",
            "last_client_ts": 0.0,
            "viewport": browser.page.viewport_size or {"width": Config.VIEWPORT_WIDTH, "height": Config.VIEWPORT_HEIGHT},
        }
        action_lock = asyncio.Lock()
        done_event = asyncio.Event()
        frame_refresh_event = asyncio.Event()

        def _live_pages() -> list[Any]:
            try:
                return [p for p in browser.context.pages if not p.is_closed()]
            except Exception:
                return []

        def _ensure_active_page() -> Any:
            ap = state["active_page"]
            try:
                if ap is not None and not ap.is_closed():
                    return ap
            except Exception:
                pass
            pages = _live_pages()
            if pages:
                state["active_page"] = pages[-1]
                return state["active_page"]
            return browser.page

        def _on_new_page(new_page: Any) -> None:
            log.info("Web login: new browser tab/popup opened — focusing it")
            state["active_page"] = new_page
            frame_refresh_event.set()

            def _on_close(_: Any = None) -> None:
                pages = _live_pages()
                if pages:
                    state["active_page"] = pages[0]
                    frame_refresh_event.set()

            try:
                new_page.on("close", _on_close)
            except Exception:
                pass

        browser.context.on("page", _on_new_page)

        # Capture initial frame right away so the first load is instant
        try:
            state["latest_jpeg"] = await browser.page.screenshot(type="jpeg", quality=68)
        except Exception:
            pass

        def _check_token(tok: str) -> None:
            if not secrets.compare_digest(tok or "", token):
                raise HTTPException(status_code=403, detail="Invalid or expired login token")

        login_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        html_page = _build_remote_login_html(provider_name, token)

        @login_app.get("/", include_in_schema=False)
        async def root_redirect():
            # Inside Google Cloud Shell (already gated by Google OAuth Web Preview),
            # redirect `/` straight to the live Chrome login page so Web Preview is 1-click!
            if os.environ.get("CLOUD_SHELL", "").lower() == "true":
                return RedirectResponse(url=f"/login?token={token}")
            raise HTTPException(status_code=403, detail="Open the tokenized /login?token=... URL printed in your terminal.")

        @login_app.get("/login", response_class=HTMLResponse)
        async def get_login_page(tok: str = Query(..., alias="token")):
            _check_token(tok)
            state["last_client_ts"] = time.monotonic()
            frame_refresh_event.set()
            return HTMLResponse(content=html_page)

        @login_app.get("/api/frame")
        async def get_frame(tok: str = Query(..., alias="token")):
            _check_token(tok)
            state["last_client_ts"] = time.monotonic()
            page = _ensure_active_page()
            vp = page.viewport_size or state["viewport"]
            state["viewport"] = vp
            headers = {
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "X-Page-Url": (page.url or "")[:300],
                "X-Viewport-W": str(vp.get("width", 1280)),
                "X-Viewport-H": str(vp.get("height", 720)),
                "X-Logged-In": "1" if state["logged_in"] else "0",
            }
            return Response(content=state["latest_jpeg"], media_type="image/jpeg", headers=headers)

        @login_app.get("/api/status")
        async def get_status(tok: str = Query(..., alias="token")):
            _check_token(tok)
            state["last_client_ts"] = time.monotonic()
            page = _ensure_active_page()
            pages = _live_pages()
            tabs = []
            active_idx = 0
            for idx, p in enumerate(pages):
                if p == page:
                    active_idx = idx
                try:
                    t_title = (await p.title())[:40]
                except Exception:
                    t_title = ""
                tabs.append({"index": idx, "title": t_title, "url": (p.url or "")[:120]})
            return JSONResponse(
                {
                    "done": state["done"],
                    "logged_in": state["logged_in"],
                    "status_text": state["status_text"],
                    "url": page.url or "",
                    "viewport": page.viewport_size or state["viewport"],
                    "tabs": tabs,
                    "active_tab": active_idx,
                }
            )

        @login_app.post("/api/input")
        async def post_input(request: Request, tok: str = Query(..., alias="token")):
            _check_token(tok)
            state["last_client_ts"] = time.monotonic()
            if state["done"]:
                return JSONResponse({"ok": False, "done": True})

            payload = await request.json()
            action = str(payload.get("type") or "").strip().lower()
            page = _ensure_active_page()

            async with action_lock:
                try:
                    if action == "click":
                        x = float(payload.get("x", 0))
                        y = float(payload.get("y", 0))
                        button = str(payload.get("button", "left"))
                        if button not in ("left", "right", "middle"):
                            button = "left"
                        click_count = max(1, min(3, int(payload.get("click_count", 1))))
                        await page.mouse.click(x, y, button=button, click_count=click_count)
                    elif action == "wheel":
                        dx = float(payload.get("dx", 0))
                        dy = float(payload.get("dy", 0))
                        await page.mouse.wheel(dx, dy)
                    elif action == "text":
                        txt = str(payload.get("text", ""))
                        if txt:
                            await page.keyboard.insert_text(txt)
                    elif action == "key":
                        key = str(payload.get("key", ""))
                        if key:
                            await page.keyboard.press(key)
                    elif action == "back":
                        await page.go_back(timeout=8000)
                    elif action == "forward":
                        await page.go_forward(timeout=8000)
                    elif action == "reload":
                        await page.reload(wait_until="domcontentloaded", timeout=15000)
                    elif action == "switch_tab":
                        idx = int(payload.get("index", 0))
                        pages = _live_pages()
                        if 0 <= idx < len(pages):
                            state["active_page"] = pages[idx]
                    elif action == "finish":
                        state["status_text"] = "Saving session..."
                        # Verify if possible, or trust user's explicit save confirmation
                        verified = False
                        for p in _live_pages():
                            if await _quick_logged_in_probe(p):
                                verified = True
                                break
                        state["logged_in"] = True
                        state["done"] = True
                        state["status_text"] = (
                            f"Session saved to {Config.browser_profile_dir()}! You can close this tab."
                            if verified
                            else f"Browser profile saved to {Config.browser_profile_dir()}. You can close this tab."
                        )
                        done_event.set()
                except Exception as e:
                    log.debug(f"Web login input ({action}) note: {e}")

            frame_refresh_event.set()
            return JSONResponse({"ok": True})

        async def _frame_loop() -> None:
            while not state["done"]:
                # Wait briefly or wake immediately when user interacted
                try:
                    await asyncio.wait_for(frame_refresh_event.wait(), timeout=0.35)
                    frame_refresh_event.clear()
                except asyncio.TimeoutError:
                    pass

                if state["done"]:
                    break
                # Only capture screenshots while a browser client has polled recently
                if time.monotonic() - state["last_client_ts"] > 6.0 and state["latest_jpeg"]:
                    continue

                page = _ensure_active_page()
                try:
                    async with action_lock:
                        jpg = await page.screenshot(type="jpeg", quality=65, timeout=4000)
                    if jpg:
                        state["latest_jpeg"] = jpg
                except Exception:
                    pass

        async def _login_poll_loop() -> None:
            while not state["done"]:
                await asyncio.sleep(2.2)
                if state["done"]:
                    break
                try:
                    for p in _live_pages():
                        if await _quick_logged_in_probe(p):
                            # Double-check with full browser login check when on primary page
                            if p == browser.page:
                                if not await browser.is_logged_in():
                                    continue
                            state["logged_in"] = True
                            state["done"] = True
                            state["status_text"] = (
                                f"Logged in to {provider_name}! Session saved — you can close this tab."
                            )
                            done_event.set()
                            return
                except Exception as e:
                    log.debug(f"Web login auto-detect check: {e}")

        uv_config = uvicorn.Config(
            app=login_app,
            host=host,
            port=bind_port,
            log_level="error",
            access_log=False,
        )
        uv_server = uvicorn.Server(uv_config)
        uv_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        server_task = asyncio.create_task(uv_server.serve())
        frame_task = asyncio.create_task(_frame_loop())
        poll_task = asyncio.create_task(_login_poll_loop())

        # Wait briefly for uvicorn socket bind
        await asyncio.sleep(0.45)

        local_url = f"http://localhost:{bind_port}/login?token={token}"
        public_url = f"http://{public_ip}:{bind_port}/login?token={token}" if public_ip else ""
        lan_url = f"http://{lan_ip}:{bind_port}/login?token={token}" if lan_ip and lan_ip != "127.0.0.1" else ""
        try:
            current_user = getpass.getuser()
        except Exception:
            current_user = "root"
        ssh_host = public_ip or lan_ip or "<your-vps-ip>"
        ssh_cmd = f"ssh -L {bind_port}:localhost:{bind_port} {current_user}@{ssh_host}"

        if on_ready is not None:
            on_ready(
                {
                    "port": bind_port,
                    "token": token,
                    "local_url": local_url,
                    "public_url": public_url,
                    "lan_url": lan_url,
                    "ssh_cmd": ssh_cmd,
                    "browser_mode": browser.launch_mode,
                    "provider": provider_name,
                }
            )

        try:
            await asyncio.wait_for(done_event.wait(), timeout=timeout_seconds)
        except asyncio.TimeoutError:
            state["done"] = True
            return False, f"Web login timed out after {timeout_seconds}s."
        except asyncio.CancelledError:
            state["done"] = True
            return False, "Web login cancelled."

        # Give browser UI 2.5s to show the green success screen AND let Chrome flush SQLite cookies
        await asyncio.sleep(2.5)
        if state["logged_in"]:
            return True, f"Logged in to {provider_name}! Session saved to {Config.browser_profile_dir()}"
        return False, "Web login ended before login completed."
    except KeyboardInterrupt:
        return False, "Web login cancelled."
    except Exception as e:
        log.error(f"Web browser login failed: {e}", exc_info=True)
        return False, f"Web login failed: {e}"
    finally:
        for task in (frame_task, poll_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        if uv_server is not None:
            uv_server.should_exit = True
        if server_task is not None and not server_task.done():
            try:
                await asyncio.wait_for(server_task, timeout=3.0)
            except Exception:
                server_task.cancel()
        await browser.close()


def run_web_browser_login(
    host: str = "0.0.0.0",
    port: int = 8000,
    timeout_seconds: int = 600,
    on_ready: Optional[Callable[[dict[str, Any]], None]] = None,
) -> tuple[bool, str]:
    """Synchronous entry point for VPS live web-browser login."""
    try:
        return asyncio.run(
            _run_web_browser_login_async(
                host=host,
                port=port,
                timeout_seconds=timeout_seconds,
                on_ready=on_ready,
            )
        )
    except KeyboardInterrupt:
        return False, "Web login cancelled."
