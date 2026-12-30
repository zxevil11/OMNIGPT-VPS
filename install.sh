#!/usr/bin/env bash
# OmniGPT VPS — 1-Command Linux VPS Installer
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/<YOUR_USER>/OMNIGPT-VPS/main/install.sh | bash
#   # or pin a repo:
#   OMNIGPT_REPO="youruser/OMNIGPT-VPS" bash install.sh
set -euo pipefail

REPO="${OMNIGPT_REPO:-zxevil11/OMNIGPT-VPS}"
INSTALL_DIR="${INSTALL_DIR:-/usr/local/bin}"
BIN_NAME="omnigpt"
ASSET_NAME="omnigpt-linux-x86_64"

echo "============================================================"
echo "  OmniGPT VPS — Linux Binary Installer"
echo "============================================================"

ARCH="$(uname -m)"
if [ "$ARCH" != "x86_64" ] && [ "$ARCH" != "amd64" ]; then
    echo "[WARN] Prebuilt binary targets x86_64 (detected: $ARCH). Falling back to source build."
    echo "       Clone the repo and run ./build_linux.sh instead."
    exit 1
fi

DOWNLOAD_URL="https://github.com/${REPO}/releases/latest/download/${ASSET_NAME}"
TMP_BIN="$(mktemp)"

echo "[1/3] Downloading compiled Linux binary from GitHub Releases..."
echo "      $DOWNLOAD_URL"
if ! curl -fL "$DOWNLOAD_URL" -o "$TMP_BIN"; then
    echo "[ERROR] Could not download $DOWNLOAD_URL."
    echo "        Ensure a GitHub Release exists with asset '$ASSET_NAME' or set OMNIGPT_REPO=owner/repo."
    rm -f "$TMP_BIN"
    exit 1
fi

chmod +x "$TMP_BIN"

echo "[2/3] Installing to ${INSTALL_DIR}/${BIN_NAME}..."
if [ -w "$INSTALL_DIR" ]; then
    mv "$TMP_BIN" "${INSTALL_DIR}/${BIN_NAME}"
else
    sudo mv "$TMP_BIN" "${INSTALL_DIR}/${BIN_NAME}"
fi

echo "[3/3] Bootstrapping headless Chromium & Linux shared libs..."
"${INSTALL_DIR}/${BIN_NAME}" setup

echo ""
echo "============================================================"
echo "  OmniGPT VPS installed successfully!"
echo ""
echo "  Quick Start:"
echo "    omnigpt                 # Launch Claude Code-style interactive CLI"
echo "    omnigpt login --web     # Sign in via live VPS Chrome in your browser"
echo "    omnigpt serve           # Run headless API daemon (for systemd/tmux)"
echo "    omnigpt doctor          # Check VPS environment & DNS"
echo "============================================================"
