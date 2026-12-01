#!/usr/bin/env bash
# Build the distributable macOS VYNL.app with PyInstaller.
#
# Creates a fresh, throwaway virtualenv, installs the receiver's pinned runtime
# requirements plus a pinned PyInstaller, and builds VYNL.spec. Output:
#   macos_app/dist/VYNL.app            (override with VYNL_DIST_DIR)
#
# Environment overrides:
#   VYNL_PYTHON      interpreter used to create the venv (default: python3.11;
#                    ShazamIO's native module crashed under Python 3.14)
#   VYNL_BUILD_ROOT  scratch dir for venv + PyInstaller work files
#                    (default: macos_app/build)
#   VYNL_DIST_DIR    output dir for VYNL.app (default: macos_app/dist)
#   PYINSTALLER_VERSION  (default below)
#   VYNL_KEEP_VENV=1 reuse an existing build venv instead of recreating it
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
REQUIREMENTS="$PROJECT_ROOT/python_receiver/requirements-now-playing.txt"
SPEC="$SCRIPT_DIR/VYNL.spec"

PYTHON_BIN="${VYNL_PYTHON:-python3.11}"
PYINSTALLER_VERSION="${PYINSTALLER_VERSION:-6.22.3}"
BUILD_ROOT="${VYNL_BUILD_ROOT:-$SCRIPT_DIR/build}"
DIST_DIR="${VYNL_DIST_DIR:-$SCRIPT_DIR/dist}"
VENV_DIR="$BUILD_ROOT/venv"
WORK_DIR="$BUILD_ROOT/pyinstaller"

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "error: build_macos.sh must run on macOS" >&2
    exit 1
fi
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "error: $PYTHON_BIN not found. Install Python 3.11 (python.org build includes Tk)" >&2
    echo "       or set VYNL_PYTHON=/path/to/python3.x" >&2
    exit 1
fi
"$PYTHON_BIN" - <<'EOF'
import sys
if sys.version_info < (3, 10):
    sys.exit(f"error: Python >= 3.10 required, found {sys.version.split()[0]}")
if sys.version_info >= (3, 14):
    print(f"warning: Python {sys.version.split()[0]}: ShazamIO's native module has crashed under 3.14", file=sys.stderr)
import tkinter  # the UI needs Tk; fail early if this interpreter lacks it
EOF

mkdir -p "$BUILD_ROOT" "$DIST_DIR"
if [[ "${VYNL_KEEP_VENV:-0}" != "1" || ! -x "$VENV_DIR/bin/python" ]]; then
    echo "==> Creating build venv with $("$PYTHON_BIN" -c 'import sys; print(sys.executable, sys.version.split()[0])')"
    rm -rf "$VENV_DIR"
    "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
VPY="$VENV_DIR/bin/python"

echo "==> Installing requirements"
"$VPY" -m pip install --quiet --upgrade pip
"$VPY" -m pip install --quiet -r "$REQUIREMENTS" "pyinstaller==$PYINSTALLER_VERSION"

echo "==> Running PyInstaller"
rm -rf "$DIST_DIR/VYNL.app" "$DIST_DIR/VYNL"
(cd "$SCRIPT_DIR" && "$VPY" -m PyInstaller --noconfirm --clean \
    --workpath "$WORK_DIR" --distpath "$DIST_DIR" "$SPEC")

APP_PATH="$DIST_DIR/VYNL.app"
if [[ ! -x "$APP_PATH/Contents/MacOS/VYNL" ]]; then
    echo "error: build finished but $APP_PATH/Contents/MacOS/VYNL is missing" >&2
    exit 1
fi
# The one-folder COLLECT output duplicates the .app contents; drop it.
rm -rf "$DIST_DIR/VYNL"

echo
echo "Built: $APP_PATH ($(du -sh "$APP_PATH" | cut -f1))"
echo "Note: ad-hoc signed only; not notarized. Logs: ~/Library/Logs/VYNL/vynl.log"
