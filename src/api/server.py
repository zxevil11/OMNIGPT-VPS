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
    from src.browser.pool import BrowserWorkerPool
    from src.chatgpt.client import ChatGPTClient
    from src.claude.client import ClaudeClient
    _BROWSER_AVAILABLE = True
except (ImportError, OSError) as _import_err:
    BrowserManager = None  # type: ignore
    BrowserWorkerPool = None  # type: ignore
    _browser_import_error = str(_import_err)

from src.config import Config
from src.api.routes import router, set_client
from src.api.openai_routes import openai_router, set_openai_client, set_openai_pool
from src.api.dashboard_routes import dashboard_router
from src.api.db import (
    init_db,
    hash_key,
    get_api_key_by_hash,
    get_api_key_by_id,
    update_key_usage,
    log_request,
    get_rpm_usage,
    get_daily_usage,
)


from src.log import setup_logging


log = setup_logging("api_server")

# Global instances — needed for lifespan
_browser: BrowserManager | None = None
_client = None
_pool: BrowserWorkerPool | None = None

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
    """Return a snapshot of the live gateway, browser, and concurrent worker pool state."""
    snap = dict(_gateway_state)
    if _pool is not None:
        snap["worker_pool"] = _pool.stats()
    else:
        snap["worker_pool"] = {
            "workers_max": Config.OMNIGPT_WORKERS,
            "workers_active": 0,
            "workers_busy": 0,
            "workers_idle": 0,
            "queue_depth": 0,
            "max_queue": Config.OMNIGPT_MAX_QUEUE,
            "requests_inflight": 0,
        }
    return snap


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
            global _browser, _client, _pool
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

                _pool = BrowserWorkerPool(
                    browser=_browser,
                    primary_client=_client,
                    max_workers=Config.OMNIGPT_WORKERS,
                    max_queue=Config.OMNIGPT_MAX_QUEUE,
                    queue_timeout=Config.OMNIGPT_QUEUE_TIMEOUT,
                )
                set_client(_client, _browser)
                set_openai_client(_client)
                set_openai_pool(_pool)
                _gateway_state.update({
                    "state": "ready",
                    "logged_in": True,
                    "error": "",
                })
                log.info(
                    f"API server ready - invisible browser ({_browser.launch_mode}) logged in to "
                    f"{provider_name} (worker pool max={Config.OMNIGPT_WORKERS})"
                )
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
        _pool = None
        set_openai_pool(None)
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
        rl_limit: int | None = None
        rl_remaining: int | None = None
        rl_reset: int | None = None

        authenticated = False
        auth_error_msg = ""

        if not Config.API_TOKEN and not Config.STRICT_API_AUTH:
            # Explicit permissive mode only when STRICT_API_AUTH=false AND API_TOKEN=""
            authenticated = True
            key_name = "permissive_mode"
        elif provided_token and Config.API_TOKEN and provided_token == Config.API_TOKEN:
            authenticated = True
            key_name = "master_key"
            scope["state"]["api_key_name"] = key_name
        elif provided_token:
            hashed = hash_key(provided_token)
            key_data = get_api_key_by_hash(hashed)
            if key_data:
                if key_data.get("active", 1) == 1:
                    expires_at = key_data.get("expires_at")
                    if expires_at and expires_at < datetime.datetime.utcnow().isoformat():
                        auth_error_msg = "API key has expired"
                    else:
                        rpm_limit = int(key_data.get("rpm_limit") or 60)
                        daily_limit = int(key_data.get("daily_limit") or 0)
                        rpm_ok, rpm_used, rpm_rem, rpm_reset = get_rpm_usage(key_data["id"], rpm_limit)
                        daily_ok, daily_used, daily_rem = get_daily_usage(key_data["id"], daily_limit)
                        rl_limit = rpm_limit
                        rl_remaining = max(0, rpm_rem - 1) if rpm_ok else 0
                        rl_reset = rpm_reset

                        if not rpm_ok or not daily_ok:
                            limit_msg = (
                                f"Rate limit exceeded ({rpm_used}/{rpm_limit} req/min). Retry in {rpm_reset}s."
                                if not rpm_ok
                                else f"Daily request quota exceeded ({daily_used}/{daily_limit} req/day)."
                            )
                            retry_after = str(rpm_reset if not rpm_ok else 3600)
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
                                error=limit_msg,
                            )
                            response = JSONResponse(
                                status_code=429,
                                headers={
                                    "Retry-After": retry_after,
                                    "X-Request-Id": request_id,
                                    "X-RateLimit-Limit-Requests": str(rpm_limit),
                                    "X-RateLimit-Remaining-Requests": "0",
                                    "X-RateLimit-Reset-Requests": f"{rpm_reset}s",
                                },
                                content={
                                    "error": {
                                        "message": limit_msg,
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
                        scope["state"]["rpm_limit"] = rpm_limit
                        scope["state"]["rpm_remaining"] = rl_remaining
                        scope["state"]["rpm_reset"] = rpm_reset
                        scope["state"]["daily_limit"] = daily_limit
                        scope["state"]["daily_remaining"] = max(0, daily_rem - 1) if daily_limit else None
                        update_key_usage(key_id)
                else:
                    auth_error_msg = "API key is disabled"
            elif not Config.STRICT_API_AUTH and provided_token.startswith("sk-"):
                authenticated = True
                key_name = "permissive_sk_fallback"
            else:
                auth_error_msg = "Invalid API key provided. Create a valid sk-omni_... key via 'omnigpt keys create <name>' or /dashboard."
        else:
            auth_error_msg = "Missing Authorization header (expected 'Authorization: Bearer sk-omni_...')."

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
                error=auth_error_msg,
            )
            response = JSONResponse(
                status_code=401,
                headers={"X-Request-Id": request_id},
                content={
                    "error": {
                        "message": auth_error_msg,
                        "type": "authentication_error",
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
                extra_headers = [
                    (b"x-request-id", request_id.encode("ascii")),
                    (b"x-omnigpt-latency-ms", str(int((time.time() - start_time) * 1000)).encode("ascii")),
                ]
                worker_id = scope["state"].get("worker_id")
                if worker_id:
                    extra_headers.append((b"x-omnigpt-worker", str(worker_id).encode("ascii")))
                if rl_limit is not None:
                    extra_headers.append((b"x-ratelimit-limit-requests", str(rl_limit).encode("ascii")))
                    extra_headers.append((b"x-ratelimit-remaining-requests", str(rl_remaining).encode("ascii")))
                    extra_headers.append((b"x-ratelimit-reset-requests", f"{rl_reset}s".encode("ascii")))
                message = dict(message)
                message["headers"] = list(message.get("headers", [])) + extra_headers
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


@app.get("/v1/usage")
async def api_key_usage(request: Request):
    """Return authenticated API key quota, usage, and live concurrent worker pool capacity."""
    key_id = getattr(request.state, "api_key_id", None)
    key_info = get_api_key_by_id(key_id) if key_id else None
    return {
        "authenticated_as": getattr(request.state, "api_key_name", "master_key"),
        "key": key_info,
        "rate_limit": {
            "rpm_limit": getattr(request.state, "rpm_limit", None),
            "rpm_remaining": getattr(request.state, "rpm_remaining", None),
            "rpm_reset_seconds": getattr(request.state, "rpm_reset", None),
            "daily_limit": getattr(request.state, "daily_limit", None),
            "daily_remaining": getattr(request.state, "daily_remaining", None),
        },
        "gateway": get_gateway_state(),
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

    if _pool is not None:
        ps = _pool.stats()
        lines.append("# HELP omnigpt_workers_active Active browser worker tabs")
        lines.append("# TYPE omnigpt_workers_active gauge")
        lines.append(f"omnigpt_workers_active {ps['workers_active']}")
        lines.append("# HELP omnigpt_workers_busy Currently busy browser worker tabs")
        lines.append("# TYPE omnigpt_workers_busy gauge")
        lines.append(f"omnigpt_workers_busy {ps['workers_busy']}")
        lines.append("# HELP omnigpt_queue_depth Requests waiting in worker queue")
        lines.append("# TYPE omnigpt_queue_depth gauge")
        lines.append(f"omnigpt_queue_depth {ps['queue_depth']}")
        lines.append("# HELP omnigpt_requests_inflight Simultaneous requests currently executing")
        lines.append("# TYPE omnigpt_requests_inflight gauge")
        lines.append(f"omnigpt_requests_inflight {ps['requests_inflight']}")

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
