# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for the Windows VYNL.exe (one-folder build in dist\VYNL\).
#
# Build with windows_app\build_windows.ps1 (fresh venv + pinned PyInstaller), or
# manually from any directory:  pyinstaller --noconfirm path\to\windows_app\VYNL.spec
# All paths are resolved relative to this spec file (SPECPATH), never the cwd.
import os
import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules

APP_VERSION = '0.14.0'

SPEC_DIR = os.path.abspath(SPECPATH)
PROJECT_ROOT = os.path.dirname(SPEC_DIR)
RECEIVER_DIR = os.path.join(PROJECT_ROOT, 'python_receiver')
ENTRY_SCRIPT = os.path.join(RECEIVER_DIR, 'vynl_now_playing.py')
ASSETS_DIR = os.path.join(RECEIVER_DIR, 'assets')
ICON = os.path.join(SPEC_DIR, 'VYNL.ico')
RUNTIME_HOOK = os.path.join(SPEC_DIR, 'pyi_rth_vynl_logging.py')

# Make python_receiver importable for collect_submodules() below (the isolated
# helper process inherits sys.path) as well as for Analysis via pathex.
if RECEIVER_DIR not in sys.path:
    sys.path.insert(0, RECEIVER_DIR)

datas = [(ASSETS_DIR, 'assets')]
binaries = []
hiddenimports = []

for package in (
    'shazamio', 'shazamio_core', 'sounddevice', 'certifi', 'aiohttp_retry',
    'pychromecast', 'zeroconf', 'casttube', 'lameenc', 'PIL',
):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    except Exception as exc:  # optional/transitive package missing
        print(f'VYNL.spec: skipping collect_all({package!r}): {exc}')
        continue
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# Bundle every module of the refactored `vynl` package when present.
if os.path.isdir(os.path.join(RECEIVER_DIR, 'vynl')):
    hiddenimports += collect_submodules('vynl')

hiddenimports += ['tkinter', 'audioop']

a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[RECEIVER_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[RUNTIME_HOOK],
    # macOS-only PyObjC imports are guarded at runtime; never bundle them.
    excludes=['AppKit', 'Foundation', 'CoreFoundation', 'Quartz', 'objc', 'pytest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='VYNL',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX often triggers antivirus false positives and breaks some DLLs.
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[ICON],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='VYNL',
)
