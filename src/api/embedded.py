"""
Silent embedded FastAPI/Uvicorn gateway controller.

Runs the OmniGPT FastAPI server + invisible headless Chromium backend in a
background thread inside the single CLI binary process, routing all server logs
to disk so the interactive Claude Code-style CLI stays completely clean.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import urllib.request
from typing import Optional

import uvicorn

from src.config import Config
from src.log import suppress_console_logs


def _port_in_use(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((check_host, port)) == 0


def _build_silent_uvicorn_log_config() -> dict:
    """Route all uvicorn & FastAPI logs cleanly into DATA_ROOT/logs/gateway_http.log."""
    Config.ensure_dirs()
    log_path = str(Config.LOG_DIR / "gateway_http.log")
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "format": "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
                "datefmt": "%Y-%m-%d %H:%M:%S",
            },
        },
        "handlers": {
            "file": {
                "class": "logging.FileHandler",
                "filename": log_path,
                "encoding": "utf-8",
                "formatter": "default",
            },
        },
        "loggers": {
            "uvicorn": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.error": {"handlers": ["file"], "level": "INFO", "propagate": False},
            "uvicorn.access": {"handlers": ["file"], "level": "INFO", "propagate": False},
        },
    }


class EmbeddedGateway:
    """Manages the hidden in-process FastAPI + headless Chrome server."""

    def __init__(self, host: Optional[str] = None, port: Optional[int] = None) -> None:
        self.host = host or Config.API_HOST
        self.port = int(port or Config.API_PORT)
        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._started_at: float = 0.0
        self._error: str = ""
        self._external_mode: bool = False

    @property
    def base_url(self) -> str:
        connect_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{connect_host}:{self.port}"

    @property
    def is_running(self) -> bool:
        if self._external_mode:
            return self.check_health()
        return self._thread is not None and self._thread.is_alive()

    @property
    def uptime_seconds(self) -> int:
        return int(time.time() - self._started_at) if self._started_at else 0

    def check_health(self, timeout: float = 1.5) -> bool:
        try:
            with urllib.request.urlopen(f"{self.base_url}/healthz", timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    def get_state(self) -> dict:
        """Query live gateway + browser state via /api/gateway/state (or local fallback)."""
        try:
            import json

            with urllib.request.urlopen(f"{self.base_url}/api/gateway/state", timeout=3.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
        return {
            "state": "error" if self._error else ("starting" if self.is_running else "stopped"),
            "logged_in": False,
            "browser_mode": "headless",
            "provider": Config.PROVIDER,
            "model": Config.default_model(),
            "error": self._error,
        }

    def start(self, wait_seconds: float = 10.0) -> tuple[bool, str]:
        """Start the silent background API server + invisible Chrome."""
        if self.is_running and self.check_health():
            return True, f"Gateway already running at {self.base_url}"

        # If another OmniGPT instance is already healthy on this port, attach cleanly
        if _port_in_use(self.host, self.port):
            if self.check_health():
                self._external_mode = True
                self._started_at = time.time()
                return True, f"Attached to existing OmniGPT gateway at {self.base_url}"
            return False, f"Port {self.port} is already in use by another process."

        suppress_console_logs()
        self._error = ""
        self._external_mode = False

        # Import app lazily after console suppression so no startup logs leak to terminal
        from src.api.server import app

        uv_config = uvicorn.Config(
            app=app,
            host=self.host,
            port=self.port,
            log_config=_build_silent_uvicorn_log_config(),
            access_log=True,
            timeout_keep_alive=600,
        )
        self._server = uvicorn.Server(uv_config)
        # Prevent uvicorn from hijacking the CLI's Ctrl+C signal handler
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def _runner() -> None:
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(self._server.serve())
            except Exception as exc:
                self._error = str(exc)
                logging.getLogger("embedded_gateway").error("Embedded server error: %s", exc, exc_info=True)

        self._thread = threading.Thread(target=_runner, name="omnigpt-gateway", daemon=True)
        self._thread.start()
        self._started_at = time.time()

        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if self.check_health(timeout=0.8):
                return True, f"Gateway started silently at {self.base_url}"
            if self._error:
                return False, f"Gateway failed to start: {self._error}"
            time.sleep(0.25)

        return False, f"Timed out waiting for gateway on {self.base_url} (check /logs)"

    def stop(self, timeout: float = 8.0) -> None:
        """Gracefully stop the background server and close invisible Chrome."""
        if self._external_mode:
            self._external_mode = False
            self._started_at = 0.0
            return
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._server = None
        self._thread = None
        self._started_at = 0.0

    def restart(self) -> tuple[bool, str]:
        self.stop()
        time.sleep(0.5)
        self.host = Config.API_HOST
        self.port = Config.API_PORT
        return self.start()
