# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for the distributable macOS VYNL.app.
#
# Build with macos_app/build_macos.sh (fresh venv + pinned PyInstaller), or
# manually from any directory:  pyinstaller --noconfirm path/to/macos_app/VYNL.spec
# All paths are resolved relative to this spec file (SPECPATH), never the cwd.
import os
import plistlib
import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules

SPEC_DIR = os.path.abspath(SPECPATH)
PROJECT_ROOT = os.path.dirname(SPEC_DIR)
RECEIVER_DIR = os.path.join(PROJECT_ROOT, 'python_receiver')
ENTRY_SCRIPT = os.path.join(RECEIVER_DIR, 'vynl_now_playing.py')
ASSETS_DIR = os.path.join(RECEIVER_DIR, 'assets')
ICON = os.path.join(SPEC_DIR, 'VYNL.icns')
INFO_PLIST = os.path.join(SPEC_DIR, 'Info.plist')
RUNTIME_HOOK = os.path.join(SPEC_DIR, 'pyi_rth_vynl_logging.py')

# Make python_receiver importable for collect_submodules() below (the isolated
# helper process inherits sys.path) as well as for Analysis via pathex.
if RECEIVER_DIR not in sys.path:
    sys.path.insert(0, RECEIVER_DIR)

datas = [(ASSETS_DIR, 'assets')]
binaries = []
hiddenimports = []

# Third-party packages with data files, native modules or lazy imports.
# sounddevice ships the PortAudio dylib (_sounddevice_data); certifi ships the
# CA bundle used for HTTPS; shazamio_core is ShazamIO's native signature module.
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

# The receiver is being split into the `vynl` package (core, recognition,
# outputs, integrations, ui). Collect every submodule when it exists so lazy
# or dynamic imports are bundled; older single-file trees simply skip this.
if os.path.isdir(os.path.join(RECEIVER_DIR, 'vynl')):
    hiddenimports += collect_submodules('vynl')

# PyObjC frameworks imported lazily by the UI (glass window, native artwork).
hiddenimports += ['objc', 'AppKit', 'Foundation', 'CoreFoundation', 'tkinter', 'audioop']

with open(INFO_PLIST, 'rb') as handle:
    info_plist = plistlib.load(handle)
APP_VERSION = info_plist['CFBundleShortVersionString']

a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[RECEIVER_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[RUNTIME_HOOK],
    # Test tooling is never needed in the bundle.
    excludes=['pytest'],
    noarchive=False,
    optimize=0,
)
# sounddevice's data package also ships the Windows PortAudio DLLs; drop them.
a.datas = [entry for entry in a.datas if not entry[0].lower().endswith('.dll')]
a.binaries = [entry for entry in a.binaries if not entry[0].lower().endswith('.dll')]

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
    # UPX corrupts/invalidates signatures of macOS dylibs; keep it off.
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
app = BUNDLE(
    coll,
    name='VYNL.app',
    icon=ICON,
    bundle_identifier=info_plist['CFBundleIdentifier'],
    version=APP_VERSION,
    info_plist=info_plist,
)
