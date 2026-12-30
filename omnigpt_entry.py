#!/usr/bin/env python3
"""
Top-level entrypoint for OmniGPT VPS (used by PyInstaller single-binary builds and source runs).
"""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path


def _configure_browser_cache_env() -> None:
    """
    Ensure Patchright/Playwright always uses a persistent browser cache path
    instead of PyInstaller's ephemeral /tmp/_MEI* extraction directory.
    """
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH") in (None, "", "0"):
        if sys.platform.startswith("win"):
            local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            cache_dir = Path(local_app) / "ms-playwright"
        elif sys.platform == "darwin":
            cache_dir = Path.home() / "Library" / "Caches" / "ms-playwright"
        else:
            cache_dir = Path.home() / ".cache" / "ms-playwright"
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cache_dir)


def _main() -> None:
    # Required for PyInstaller single-file executables
    multiprocessing.freeze_support()
    _configure_browser_cache_env()
    from src.cli.vps_cli import main

    main()


if __name__ == "__main__":
    _main()
