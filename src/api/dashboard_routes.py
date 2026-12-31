import os
import base64
import secrets
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from pydantic import BaseModel
from typing import Optional

from src.config import Config
from src.api.db import (
    list_api_keys,
    generate_api_key,
    toggle_key_status,
    delete_api_key,
    get_recent_logs,
    get_stats
)

dashboard_router = APIRouter()

# ── Basic Authentication Helper ───────────────────────────────────

def verify_admin_auth(request: Request) -> bool:
    """Check basic auth header against configured admin credentials, or permit open access if ADMIN_USERNAME is empty."""
    if not Config.ADMIN_USERNAME:
        return True

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Basic "):
        return False
    
    try:
        encoded_credentials = auth_header.split(" ")[1]
        decoded = base64.b64decode(encoded_credentials).decode("utf-8")
        username, password = decoded.split(":", 1)
        
        # Prevent timing attacks
        correct_username = secrets.compare_digest(username, Config.ADMIN_USERNAME)
        correct_password = secrets.compare_digest(password, Config.ADMIN_PASSWORD)
        
        return correct_username and correct_password
    except Exception:
        return False

def require_admin(request: Request):
    """Dependency that raises 401 if basic authentication fails."""
    if Config.ADMIN_USERNAME and not verify_admin_auth(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic realm='Omni Gateway Admin Dashboard'"},
        )

# ── HTML Views ────────────────────────────────────────────────────

@dashboard_router.get("/dashboard", response_class=HTMLResponse)
async def get_dashboard(request: Request):
    """Render the dashboard HTML file."""
    if Config.ADMIN_USERNAME and not verify_admin_auth(request):
        return HTMLResponse(
            status_code=401,
            headers={"WWW-Authenticate": "Basic realm='Omni Gateway Admin Dashboard'"},
            content="<h1>401 Unauthorized</h1><p>Invalid credentials</p>"
        )
    
    html_path = str(Config.BUNDLE_ROOT / "src" / "api" / "dashboard.html")
    if not os.path.exists(html_path):
        html_path = os.path.join(os.path.dirname(__file__), "dashboard.html")
    if not os.path.exists(html_path):
        return HTMLResponse("<h1>Dashboard HTML not found</h1>", status_code=404)
        
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read())

@dashboard_router.get("/assets/{filename}")
async def get_dashboard_asset(filename: str):
    """Serve asset files like omnigpt_logo.png."""
    assets_dir = str(Config.BUNDLE_ROOT / "assets")
    file_path = os.path.join(assets_dir, filename)
    if os.path.exists(file_path) and os.path.isfile(file_path):
        return FileResponse(file_path)
    raise HTTPException(status_code=404, detail="Asset not found")

# ── API Endpoints ─────────────────────────────────────────────────

class KeyCreateRequest(BaseModel):
    name: str
    rpm_limit: Optional[int] = 60
    daily_limit: Optional[int] = 1000
    expires_at: Optional[str] = None
    notes: Optional[str] = None
    credits: Optional[float] = 10.0

class ToggleRequest(BaseModel):
    active: bool

@dashboard_router.get("/api/dashboard/stats", dependencies=[Depends(require_admin)])
async def api_stats():
    """Retrieve aggregate status statistics + live concurrent worker pool telemetry."""
    try:
        from src.api.server import get_gateway_state
        stats = get_stats()
        stats["provider"] = Config.PROVIDER
        gw = get_gateway_state()
        stats["gateway_state"] = gw.get("state", "unknown")
        stats["worker_pool"] = gw.get("worker_pool", {})
        return stats
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@dashboard_router.get("/api/dashboard/keys", dependencies=[Depends(require_admin)])
async def api_keys():
    """List all API keys."""
    try:
        return list_api_keys()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@dashboard_router.post("/api/dashboard/keys", dependencies=[Depends(require_admin)])
async def api_create_key(req: KeyCreateRequest):
    """Create a new API key."""
    try:
        result = generate_api_key(
            name=req.name,
            rpm_limit=req.rpm_limit,
            daily_limit=req.daily_limit,
            expires_at=req.expires_at,
            notes=req.notes,
            credits=req.credits
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@dashboard_router.put("/api/dashboard/keys/{key_id}/toggle", dependencies=[Depends(require_admin)])
async def api_toggle_key(key_id: int, req: ToggleRequest):
    """Activate or deactivate an API key."""
    try:
        success = toggle_key_status(key_id, req.active)
        if not success:
            raise HTTPException(status_code=404, detail="Key not found")
        return {"status": "ok"}
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=str(e))

@dashboard_router.delete("/api/dashboard/keys/{key_id}", dependencies=[Depends(require_admin)])
async def api_delete_key(key_id: int):
    """Delete an API key."""
    try:
        success = delete_api_key(key_id)
        if not success:
            raise HTTPException(status_code=404, detail="Key not found")
        return {"status": "ok"}
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=str(e))

@dashboard_router.get("/api/dashboard/logs", dependencies=[Depends(require_admin)])
async def api_logs():
    """Retrieve recent gateway logs."""
    try:
        return get_recent_logs(100)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@dashboard_router.get("/api/dashboard/providers", dependencies=[Depends(require_admin)])
async def api_providers():
    """Return non-blocking cached provider + worker pool health details."""
    try:
        from src.api.server import get_gateway_state
        gw = get_gateway_state()
        browser_active = bool(gw.get("logged_in", False))
        return {
            "providers": [
                {
                    "name": "Browser Automation",
                    "status": "online" if browser_active else "offline",
                    "active": True,
                    "type": Config.PROVIDER,
                    "target_url": Config.provider_url(),
                    "browser_mode": gw.get("browser_mode", "headless"),
                    "worker_pool": gw.get("worker_pool", {}),
                }
            ]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
