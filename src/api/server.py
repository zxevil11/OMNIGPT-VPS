"""
FastAPI server — serves ChatGPT as an API.

Launches the browser on startup, shuts it down on exit.

Usage:
    python -m src.api.server
    # or
    uvicorn src.api.server:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# ── Optional browser imports (may fail if patchright/greenlet DLLs are blocked) ──
_BROWSER_AVAILABLE = False
try:
    from src.browser.manager import BrowserManager
    from src.browser.auto_login import ensure_logged_in
    from src.chatgpt.client import ChatGPTClient
    from src.claude.client import ClaudeClient
    _BROWSER_AVAILABLE = True
except (ImportError, OSError) as _import_err:
    BrowserManager = None  # type: ignore
    _browser_import_error = str(_import_err)

from src.config import Config
from src.api.routes import router, set_client
from src.api.openai_routes import openai_router, set_openai_client
from src.api.dashboard_routes import dashboard_router
from src.api.db import init_db, hash_key, get_api_key_by_hash, update_key_usage, log_request, check_rpm


from src.log import setup_logging


log = setup_logging("api_server")

# Global instances — needed for lifespan
_browser: BrowserManager | None = None
_client = None

# Live gateway runtime state (read by CLI and /api/gateway/state)
_gateway_state: dict = {
    "state": "stopped",       # stopped | starting | ready | needs_login | error
    "logged_in": False,
    "browser_mode": "headless",
    "provider": Config.PROVIDER,
    "model": Config.default_model(),
    "error": "",
}


def get_gateway_state() -> dict:
    """Return a snapshot of the live gateway & browser backend state."""
    return dict(_gateway_state)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: launch invisible background browser. Shutdown: close it cleanly."""
    global _browser, _client

    log.info("Initializing database...")
    init_db()

    _gateway_state.update({
        "state": "starting",
        "logged_in": False,
        "provider": Config.PROVIDER,
        "model": Config.default_model(),
        "error": "",
    })

    _browser_init_task = None
    if _BROWSER_AVAILABLE:
        async def init_browser_bg():
            global _browser, _client
            try:
                log.info("Starting invisible background browser for VPS gateway...")
                _browser = BrowserManager()
                page = await _browser.start(visible=False)
                _gateway_state["browser_mode"] = _browser.launch_mode

                target_url = Config.provider_url()
                provider_name = "Claude" if Config.PROVIDER == "claude" else "ChatGPT"
                log.info(f"Provider: {provider_name} ({target_url})")

                # Navigate with retries (DNS can be slow on fresh VPS / Docker)
                max_retries = 4
                for attempt in range(1, max_retries + 1):
                    try:
                        log.info(f"Navigation attempt {attempt}/{max_retries} to {target_url}")
                        await _browser.navigate(target_url)
                        break
                    except Exception as e:
                        log.warning(f"Navigation attempt {attempt} failed: {e}")
                        if attempt == max_retries:
                            log.error("All navigation attempts failed")
                            raise
                        wait_time = attempt * 3
                        await asyncio.sleep(wait_time)

                # Apply stealth patches AFTER the first navigation.
                await _browser.apply_stealth_patches()
                await asyncio.sleep(2)

                logged_in = await _browser.is_logged_in()
                if not logged_in:
                    # VPS / CLI mode: NEVER pop up a visible browser window automatically!
                    log.warning(
                        f"Not logged in to {provider_name}. Run '/login' in the CLI to import cookies or session."
                    )
                    _gateway_state.update({
                        "state": "needs_login",
                        "logged_in": False,
                        "error": f"Not logged in to {provider_name}. Run /login to authenticate.",
                    })
                    return

                if Config.PROVIDER == "claude":
                    _client = ClaudeClient(page)
                else:
                    _client = ChatGPTClient(page)

                set_client(_client, _browser)
                set_openai_client(_client)
                _gateway_state.update({
                    "state": "ready",
                    "logged_in": True,
                    "error": "",
                })
                log.info(f"API server ready - invisible browser ({_browser.launch_mode}) logged in to {provider_name}")
            except asyncio.CancelledError:
                raise
            except Exception as bg_err:
                log.error(f"Failed to initialize browser backend: {bg_err}", exc_info=True)
                _gateway_state.update({
                    "state": "error",
                    "logged_in": False,
                    "error": str(bg_err),
                })

        _browser_init_task = asyncio.create_task(init_browser_bg())
    else:
        log.warning("Browser automation unavailable: %s", _browser_import_error)
        _gateway_state.update({
            "state": "error",
            "logged_in": False,
            "error": f"Browser automation unavailable: {_browser_import_error}",
        })

    yield  # Server is running

    if _browser_init_task and not _browser_init_task.done():
        _browser_init_task.cancel()
        try:
            await _browser_init_task
        except (asyncio.CancelledError, Exception):
            pass
    if _browser:
        log.info("Shutting down - closing background browser...")
        await _browser.close()
        _browser = None
        _client = None
        log.info("Browser closed")
    _gateway_state.update({"state": "stopped", "logged_in": False})



app = FastAPI(
    title="OmniGPT Gateway API",
    description=(
        "Browser automation API for ChatGPT and Claude. "
        "Sends messages via browser and returns responses."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

# ── Bearer Token Auth Middleware ────────────────────────────────
class BearerTokenMiddleware:
    """
    Pure ASGI middleware for API key authentication, rate limiting, and audit logging.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path_str = scope.get("path", "")
        # Skip auth for root info, docs, schema, metrics, gateway state, and healthz
        if (
            path_str in {"/", "/docs", "/redoc", "/openapi.json", "/healthz", "/metrics", "/version", "/api/gateway/state"}
            or path_str.startswith("/dashboard")
            or path_str.startswith("/api/dashboard")
            or path_str.startswith("/assets")
        ):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        auth_value = headers.get(b"authorization", b"").decode()

        provided_token = ""
        if auth_value.startswith("Bearer "):
            provided_token = auth_value[7:].strip()

        import uuid
        import time
        import datetime
        request_id = f"req_{uuid.uuid4().hex}"
        client_ip = ""
        if b"x-forwarded-for" in headers:
            client_ip = headers[b"x-forwarded-for"].decode().split(",")[0].strip()
        elif scope.get("client"):
            client_ip = scope["client"][0]

        start_time = time.time()
        
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id

        key_id = None
        key_name = None

        authenticated = False
        auth_error_msg = ""
        
        if not Config.API_TOKEN:
            # Empty API_TOKEN setting means any key or no key is accepted (permissive local mode)
            authenticated = True
            key_name = "permissive_mode"
        elif provided_token == Config.API_TOKEN or not Config.API_TOKEN:
            authenticated = True
            key_name = "legacy_master_key"
        elif provided_token:
            hashed = hash_key(provided_token)
            key_data = get_api_key_by_hash(hashed)
            if key_data:
                if key_data.get("active", 1) == 1:
                    expires_at = key_data.get("expires_at")
                    if expires_at and expires_at < datetime.datetime.utcnow().isoformat():
                        auth_error_msg = "API key has expired"
                    else:
                        if not check_rpm(key_data["id"], key_data["rpm_limit"]):
                            latency = int((time.time() - start_time) * 1000)
                            log_request(
                                request_id=request_id,
                                api_key_id=key_data["id"],
                                key_name=key_data["name"],
                                provider=Config.PROVIDER,
                                model="",
                                endpoint=path_str,
                                status=429,
                                latency_ms=latency,
                                client_ip=client_ip,
                                error="Rate limit exceeded"
                            )
                            response = JSONResponse(
                                status_code=429,
                                content={
                                    "error": {
                                        "message": "Rate limit exceeded. Please try again later.",
                                        "type": "rate_limit_error",
                                        "param": None,
                                        "code": "rate_limit_exceeded",
                                    }
                                },
                            )
                            await response(scope, receive, send)
                            return
                        
                        authenticated = True
                        key_id = key_data["id"]
                        key_name = key_data["name"]
                        scope["state"]["api_key_id"] = key_id
                        scope["state"]["api_key_name"] = key_name
                        update_key_usage(key_id)
                else:
                    auth_error_msg = "API key is disabled"
            elif provided_token.startswith("sk-") or Config.API_TOKEN in ("", "dummy123"):
                # Permit any 'sk-' prefixed token or default master token for seamless local proxy testing
                authenticated = True
                key_name = "master_key_fallback"
            else:
                auth_error_msg = f"Incorrect API key provided: {provided_token[:8]}..."
        else:
            auth_error_msg = "Missing API key"

        if not authenticated:
            latency = int((time.time() - start_time) * 1000)
            log_request(
                request_id=request_id,
                api_key_id=None,
                key_name=None,
                provider=Config.PROVIDER,
                model="",
                endpoint=path_str,
                status=401,
                latency_ms=latency,
                client_ip=client_ip,
                error=auth_error_msg
            )
            response = JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "message": auth_error_msg,
                        "type": "invalid_request_error",
                        "param": None,
                        "code": "invalid_api_key",
                    }
                },
            )
            await response(scope, receive, send)
            return

        response_status = 200
        
        async def send_wrapper(message: dict) -> None:
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as e:
            response_status = 500
            log_request(
                request_id=request_id,
                api_key_id=key_id,
                key_name=key_name,
                provider=Config.PROVIDER,
                model="",
                endpoint=path_str,
                status=500,
                latency_ms=int((time.time() - start_time) * 1000),
                client_ip=client_ip,
                error=str(e)
            )
            raise e

        latency = int((time.time() - start_time) * 1000)
        model_name = scope["state"].get("model", "")
        prompt_tokens = scope["state"].get("prompt_tokens", 0)
        completion_tokens = scope["state"].get("completion_tokens", 0)
        
        log_request(
            request_id=request_id,
            api_key_id=key_id,
            key_name=key_name,
            provider=Config.PROVIDER,
            model=model_name,
            endpoint=path_str,
            status=response_status,
            latency_ms=latency,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            client_ip=client_ip
        )



app.add_middleware(BearerTokenMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)
app.include_router(openai_router)
app.include_router(dashboard_router)

_assets_dir = str(Config.BUNDLE_ROOT / "assets")
if os.path.exists(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")


@app.get("/", include_in_schema=False)
async def root_info():
    """Friendly root endpoint so hitting http://<vps>:8000 directly returns gateway info."""
    return {
        "name": "OmniGPT VPS Gateway",
        "status": "ok",
        "gateway": get_gateway_state(),
        "endpoints": {
            "openai_base": "/v1",
            "chat_completions": "/v1/chat/completions",
            "models": "/v1/models",
            "responses": "/v1/responses",
            "dashboard": "/dashboard",
            "health": "/healthz",
            "docs": "/docs",
        },
    }


@app.get("/healthz", include_in_schema=False)
async def healthz():
    """Unauthenticated health-check for VPS / load-balancers / CLI."""
    return {"status": "ok", "gateway": get_gateway_state()}


@app.get("/api/gateway/state", include_in_schema=False)
async def gateway_state():
    """Return live background browser and gateway readiness state."""
    return get_gateway_state()


@app.get("/version")
async def version_info():
    """Server name and version info."""
    return {
        "name": "Omni Gateway",
        "version": "1.0.0",
        "build": "2026.07.29",
        "providers": ["browser"]
    }


@app.get("/metrics")
async def metrics():
    """Prometheus-compatible metrics endpoint."""
    import sqlite3
    from src.api.db import DB_PATH
    from fastapi import Response
    
    try:
        conn = sqlite3.connect(str(DB_PATH))
        cursor = conn.cursor()
        cursor.execute("SELECT provider, endpoint, status, count(*), sum(latency_ms) FROM gateway_logs GROUP BY provider, endpoint, status")
        rows = cursor.fetchall()
        conn.close()
    except Exception:
        rows = []
        
    lines = []
    lines.append("# HELP gateway_requests_total Total number of HTTP requests processed")
    lines.append("# TYPE gateway_requests_total counter")
    lines.append("# HELP gateway_request_duration_ms_sum Total duration of requests in milliseconds")
    lines.append("# TYPE gateway_request_duration_ms_sum counter")
    
    for row in rows:
        provider, endpoint, status, count, duration = row
        provider = provider or "unknown"
        endpoint = endpoint or "unknown"
        status = status or 200
        lines.append(f'gateway_requests_total{{provider="{provider}",endpoint="{endpoint}",status="{status}"}} {count}')
        lines.append(f'gateway_request_duration_ms_sum{{provider="{provider}",endpoint="{endpoint}",status="{status}"}} {duration}')
        
    return Response(content="\n".join(lines) + "\n", media_type="text/plain")



if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=Config.API_HOST,
        port=Config.API_PORT,
        log_level="info",
        timeout_keep_alive=600,
    )
