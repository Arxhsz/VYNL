# PyInstaller runtime hook for the Windows VYNL.exe build.
#
# A windowed (console=False) .exe has no usable stdout/stderr, so the
# receiver's diagnostic prints and any uncaught traceback would be lost. This
# hook runs before vynl_now_playing.py and redirects both streams to
# %LOCALAPPDATA%\VYNL\logs\vynl.log. It also moves the
# working directory to the user's home so nothing can be written next to, or
# inside, the install folder (often read-only under Program Files).
import os
import sys
import time


def _redirect_to_user_log():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    log_dir = os.path.join(base, "VYNL", "logs")
    log_path = os.path.join(log_dir, "vynl.log")
    try:
        os.makedirs(log_dir, exist_ok=True)
        # Keep a single previous log instead of growing forever.
        if os.path.exists(log_path) and os.path.getsize(log_path) > 5 * 1024 * 1024:
            os.replace(log_path, log_path + ".1")
        stream = open(log_path, "a", encoding="utf-8", buffering=1, errors="replace")
    except OSError:
        return
    stream.write(f"\n--- VYNL started {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} ---\n")
    sys.stdout = stream
    sys.stderr = stream


if getattr(sys, "frozen", False):
    if os.environ.get("VYNL_LOG_TO_CONSOLE") != "1":
        _redirect_to_user_log()
    try:
        os.chdir(os.path.expanduser("~"))
    except OSError:
        pass
