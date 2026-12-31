# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for OmniGPT VPS — single standalone executable.

Compiles into:
  - Linux / WSL: dist/omnigpt  (ELF x86_64 binary for VPS)
  - Windows:     dist/omnigpt.exe
"""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

block_cipher = None
ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "src" / "api" / "dashboard.html"), "src/api"),
]
logo_path = ROOT / "assets" / "omnigpt_logo.png"
if logo_path.exists():
    datas.append((str(logo_path), "assets"))

binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "anyio._backends._asyncio",
    "greenlet",
    "sqlite3",
    "src.api.server",
    "src.api.routes",
    "src.api.openai_routes",
    "src.api.dashboard_routes",
    "src.api.db",
    "src.api.embedded",
    "src.browser.manager",
    "src.browser.stealth",
    "src.browser.xvfb",
    "src.browser.session_auth",
    "src.browser.web_login",
    "src.browser.pool",
    "src.chatgpt.client",
    "src.chatgpt.detector",
    "src.claude.client",
    "src.claude.detector",
    "src.cli.vps_cli",
]

# Collect Patchright (node driver + bundled scripts), playwright_stealth (JS payloads), rich, and typer
for pkg in ("patchright", "playwright_stealth", "rich", "typer", "starlette", "fastapi", "pydantic"):
    try:
        pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        binaries += pkg_bins
        hiddenimports += pkg_hidden
    except Exception:
        pass

hiddenimports += collect_submodules("src")

a = Analysis(
    [str(ROOT / "omnigpt_entry.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "scipy", "pandas", "PIL"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="omnigpt",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
