"""
Centralized configuration for OmniGPT VPS Edition.

Supports both source execution and PyInstaller frozen single-binary execution.
All writable user state (browser_data, logs, SQLite DB, .env) lives in DATA_ROOT
so a standalone binary works cleanly from anywhere on a VPS.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from dotenv import load_dotenv


def _resolve_bundle_root() -> Path:
    """Read-only root containing bundled source/assets (supports PyInstaller _MEIPASS)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def _resolve_data_root() -> Path:
    """Writable directory for persistent session cookies, DB, logs, and .env."""
    env_home = os.getenv("OMNIGPT_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()

    cwd = Path.cwd()
    # If running from source checkout, keep data inside the checkout
    if not getattr(sys, "frozen", False):
        code_root = Path(__file__).resolve().parent.parent
        if (cwd / "src").exists():
            return cwd
        return code_root

    # Frozen single binary: store state in ~/.omnigpt-vps by default
    # unless a local .env already exists in the current directory.
    if (cwd / ".env").exists():
        return cwd
    return (Path.home() / ".omnigpt-vps").resolve()


_BUNDLE_ROOT = _resolve_bundle_root()
_DATA_ROOT = _resolve_data_root()
_DATA_ROOT.mkdir(parents=True, exist_ok=True)

# Load .env from CWD first, then DATA_ROOT (override=False so explicit env vars win)
if (Path.cwd() / ".env").exists():
    load_dotenv(Path.cwd() / ".env", override=False)
if (_DATA_ROOT / ".env").exists():
    load_dotenv(_DATA_ROOT / ".env", override=False)


def _resolve_path(env_key: str, default_rel: str) -> Path:
    raw = os.getenv(env_key, "").strip()
    if not raw:
        return (_DATA_ROOT / default_rel).resolve()
    p = Path(raw).expanduser()
    return p.resolve() if p.is_absolute() else (_DATA_ROOT / p).resolve()


class Config:
    """All project settings in one place."""

    # Roots
    BUNDLE_ROOT: Path = _BUNDLE_ROOT
    DATA_ROOT: Path = _DATA_ROOT
    PROJECT_ROOT: Path = _DATA_ROOT
    ENV_FILE: Path = _DATA_ROOT / ".env"

    # Writable Paths
    BROWSER_DATA_DIR: Path = _resolve_path("BROWSER_DATA_DIR", "browser_data")
    LOG_DIR: Path = _resolve_path("LOG_DIR", "logs")
    DB_DIR: Path = _resolve_path("DB_DIR", "data")
    IMAGES_DIR: Path = _resolve_path("IMAGES_DIR", "downloads/images")

    # VPS / Invisible Browser defaults
    VPS_MODE: bool = os.getenv("VPS_MODE", "true").lower() == "true"
    HEADLESS: bool = os.getenv("HEADLESS", "true").lower() == "true"
    # On Linux VPS, optional invisible Xvfb virtual framebuffer ("auto" | "true" | "false")
    VPS_USE_XVFB: str = os.getenv("VPS_USE_XVFB", "false").lower()
    SLOW_MO: int = int(os.getenv("SLOW_MO", "0"))
    CHATGPT_URL: str = os.getenv("CHATGPT_URL", "https://chatgpt.com")
    CLAUDE_URL: str = os.getenv("CLAUDE_URL", "https://claude.ai")

    # Provider selection: "chatgpt" or "claude"
    PROVIDER: str = os.getenv("PROVIDER", "chatgpt").lower()

    # Timeouts (ms)
    RESPONSE_TIMEOUT: int = int(os.getenv("RESPONSE_TIMEOUT", "600000"))
    SELECTOR_TIMEOUT: int = int(os.getenv("SELECTOR_TIMEOUT", "10000"))

    # Human simulation (ms)
    TYPING_SPEED_MIN: int = int(os.getenv("TYPING_SPEED_MIN", "0"))
    TYPING_SPEED_MAX: int = int(os.getenv("TYPING_SPEED_MAX", "0"))
    THINKING_PAUSE_MIN: int = int(os.getenv("THINKING_PAUSE_MIN", "0"))
    THINKING_PAUSE_MAX: int = int(os.getenv("THINKING_PAUSE_MAX", "0"))
    POLL_INTERVAL_MS: int = int(os.getenv("POLL_INTERVAL_MS", "50"))

    # Logging (quiet console by default in VPS CLI mode — logs go to file)
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    VERBOSE: bool = os.getenv("VERBOSE", "false").lower() == "true"

    # API Server
    API_HOST: str = os.getenv("API_HOST", "0.0.0.0")
    API_PORT: int = int(os.getenv("API_PORT", "8000"))
    RATE_LIMIT_SECONDS: int = int(os.getenv("RATE_LIMIT_SECONDS", "5"))
    API_TOKEN: str = os.getenv("API_TOKEN", "dummy123")

    # Dashboard Admin Auth
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")
    GENERATED_PASSWORD: str = ""

    # VNC (optional legacy compatibility)
    VNC_PASSWORD: str = os.getenv("VNC_PASSWORD", "omnigpt")

    # Viewport base (will be jittered +-20px)
    VIEWPORT_WIDTH: int = 1280
    VIEWPORT_HEIGHT: int = 720

    @classmethod
    def provider_url(cls) -> str:
        """Return the target URL for the active provider."""
        if cls.PROVIDER == "claude":
            return cls.CLAUDE_URL
        return cls.CHATGPT_URL

    @classmethod
    def default_model(cls) -> str:
        return "claude-browser" if cls.PROVIDER == "claude" else "omnigpt-browser"

    @classmethod
    def browser_profile_dir(cls) -> Path:
        """Use separate profile subdirectories per provider if default dir is used."""
        if cls.PROVIDER == "claude" and not os.getenv("BROWSER_DATA_DIR"):
            return (cls.DATA_ROOT / "browser_data_claude").resolve()
        return cls.BROWSER_DATA_DIR

    @classmethod
    def ensure_dirs(cls) -> None:
        """Create required writable directories if they don't exist."""
        cls.DATA_ROOT.mkdir(parents=True, exist_ok=True)
        cls.browser_profile_dir().mkdir(parents=True, exist_ok=True)
        cls.LOG_DIR.mkdir(parents=True, exist_ok=True)
        cls.DB_DIR.mkdir(parents=True, exist_ok=True)
        cls.IMAGES_DIR.mkdir(parents=True, exist_ok=True)

    @classmethod
    def save_setting(cls, key: str, value: str) -> None:
        """Persist a KEY=VALUE setting into DATA_ROOT/.env and update runtime Config."""
        key = key.strip().upper()
        value = str(value).strip()
        os.environ[key] = value

        cls.DATA_ROOT.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        found = False
        if cls.ENV_FILE.exists():
            lines = cls.ENV_FILE.read_text(encoding="utf-8").splitlines()
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k = stripped.split("=", 1)[0].strip()
                    if k == key:
                        lines[idx] = f"{key}={value}"
                        found = True
                        break
        if not found:
            lines.append(f"{key}={value}")
        cls.ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Update live class attributes
        if key == "PROVIDER":
            cls.PROVIDER = value.lower()
        elif key == "API_HOST":
            cls.API_HOST = value
        elif key == "API_PORT":
            cls.API_PORT = int(value)
        elif key == "API_TOKEN":
            cls.API_TOKEN = value
        elif key == "HEADLESS":
            cls.HEADLESS = value.lower() == "true"
        elif key == "VPS_USE_XVFB":
            cls.VPS_USE_XVFB = value.lower()
        elif key == "LOG_LEVEL":
            cls.LOG_LEVEL = value.upper()
        elif key == "ADMIN_USERNAME":
            cls.ADMIN_USERNAME = value
        elif key == "ADMIN_PASSWORD":
            cls.ADMIN_PASSWORD = value

    @classmethod
    def as_dict(cls) -> dict[str, str]:
        return {
            "DATA_ROOT": str(cls.DATA_ROOT),
            "PROVIDER": cls.PROVIDER,
            "API_HOST": cls.API_HOST,
            "API_PORT": str(cls.API_PORT),
            "API_TOKEN": cls.API_TOKEN,
            "HEADLESS": str(cls.HEADLESS).lower(),
            "VPS_USE_XVFB": cls.VPS_USE_XVFB,
            "BROWSER_DATA_DIR": str(cls.browser_profile_dir()),
            "LOG_LEVEL": cls.LOG_LEVEL,
        }
