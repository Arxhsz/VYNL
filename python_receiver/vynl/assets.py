"""Bundled asset resolution for source runs and PyInstaller bundles."""
import os
import sys

# Source runs keep assets/ beside the entry scripts (python_receiver/assets),
# one level above this package. PyInstaller copies them to sys._MEIPASS/assets.
_SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def bundled_asset(*parts):
    """Resolve an asset in source runs and inside the PyInstaller bundle."""
    base = getattr(sys, "_MEIPASS", _SOURCE_ROOT)
    return os.path.join(base, "assets", *parts)
