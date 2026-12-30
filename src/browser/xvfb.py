"""
Invisible virtual framebuffer (Xvfb) manager for headless Linux VPS environments.

When running on a headless Linux VPS without a desktop monitor:
- Pure headless (--headless=new) works out of the box with zero X11 dependencies.
- Optionally, if VPS_USE_XVFB=true (or "auto" when HEADLESS=false on Linux),
  this manager launches a completely invisible Xvfb display in the background
  so Chromium can run headed inside a virtual framebuffer with zero visible
  window and zero taskbar entry, then cleans it up cleanly on exit.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from typing import Optional

from src.log import setup_logging

log = setup_logging("xvfb")


class VirtualDisplay:
    """Manages an invisible background Xvfb process on Linux."""

    def __init__(self, width: int = 1280, height: int = 720, depth: int = 24) -> None:
        self.width = width
        self.height = height
        self.depth = depth
        self._proc: Optional[subprocess.Popen] = None
        self.display: Optional[str] = None
        self._prev_display: Optional[str] = None
        self._prev_wayland: Optional[str] = None
        self._prev_xdg_session: Optional[str] = None

    @staticmethod
    def is_available() -> bool:
        return sys.platform.startswith("linux") and shutil.which("Xvfb") is not None

    def _pick_free_display(self) -> str:
        for num in range(99, 140):
            lock_file = f"/tmp/.X{num}-lock"
            if not os.path.exists(lock_file):
                return f":{num}"
        return ":99"

    def start(self) -> Optional[str]:
        if not self.is_available():
            return None
        if self._proc and self._proc.poll() is None:
            return self.display

        disp = self._pick_free_display()
        cmd = [
            "Xvfb",
            disp,
            "-screen",
            "0",
            f"{self.width}x{self.height}x{self.depth}",
            "-ac",
            "-nolisten",
            "tcp",
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            time.sleep(0.6)
            if self._proc.poll() is not None:
                log.warning("Xvfb exited unexpectedly on startup")
                self._proc = None
                return None

            self._prev_display = os.environ.get("DISPLAY")
            self._prev_wayland = os.environ.pop("WAYLAND_DISPLAY", None)
            self._prev_xdg_session = os.environ.get("XDG_SESSION_TYPE")
            os.environ["DISPLAY"] = disp
            os.environ["XDG_SESSION_TYPE"] = "x11"
            self.display = disp
            log.info(f"Started invisible background Xvfb on DISPLAY={disp} (Wayland disabled)")
            return disp
        except Exception as e:
            log.warning(f"Failed to start Xvfb: {e}")
            self._proc = None
            return None

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            finally:
                self._proc = None
                log.info(f"Stopped background Xvfb ({self.display})")

        if self._prev_display is not None:
            os.environ["DISPLAY"] = self._prev_display
        elif self.display and os.environ.get("DISPLAY") == self.display:
            os.environ.pop("DISPLAY", None)
        if self._prev_wayland is not None:
            os.environ["WAYLAND_DISPLAY"] = self._prev_wayland
        if self._prev_xdg_session is not None:
            os.environ["XDG_SESSION_TYPE"] = self._prev_xdg_session
        elif os.environ.get("XDG_SESSION_TYPE") == "x11":
            os.environ.pop("XDG_SESSION_TYPE", None)
        self.display = None
