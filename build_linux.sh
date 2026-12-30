#!/usr/bin/env bash
# Build standalone Linux x86_64 binary (dist/omnigpt) for VPS or WSL.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "============================================================"
echo "  OmniGPT VPS — Linux Standalone Binary Builder"
echo "============================================================"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "[ERROR] python3 not found. Install python3, python3-venv, and binutils first."
    exit 1
fi

VENV_DIR="$SCRIPT_DIR/.venv-build"
if [ ! -d "$VENV_DIR" ]; then
    echo "[1/4] Creating clean Linux build venv..."
    "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "[2/4] Installing dependencies & PyInstaller..."
pip install --upgrade pip >/dev/null
pip install -r requirements.txt

echo "[3/4] Compiling standalone Linux binary with PyInstaller..."
rm -rf build dist
pyinstaller --clean --noconfirm omnigpt.spec

chmod +x dist/omnigpt

echo "[4/4] Running Linux binary smoke test..."
./dist/omnigpt version
./dist/omnigpt doctor

echo ""
echo "============================================================"
echo "  SUCCESS! Standalone Linux binary created at:"
echo "    $SCRIPT_DIR/dist/omnigpt"
echo ""
echo "  Deploy on any Linux VPS:"
echo "    scp dist/omnigpt user@your-vps:/usr/local/bin/omnigpt"
echo "    ssh user@your-vps 'omnigpt setup && omnigpt'"
echo "============================================================"
