"""One-time Python logging setup for the GUI and terminal entry points.

INFO and above go to ``sys.stderr`` as resolved at call time; the bundled
macOS app's runtime hook has already redirected stderr to
``~/Library/Logs/VYNL/vynl.log`` by then. VYNL log calls never include
pairing keys, bearers or HELLO tokens (fingerprints only).
"""
import logging
import sys

LOG_FORMAT = "%(asctime)s %(levelname).1s %(name)s: %(message)s"
DATE_FORMAT = "%H:%M:%S"
# Chatty third-party libraries stay at WARNING.
QUIET_LOGGERS = ("pychromecast", "zeroconf", "urllib3", "asyncio", "PIL")
_HANDLER_NAME = "vynl-stderr"


def configure_logging(level=logging.INFO, stream=None):
    """Attach one stderr handler to the root logger (idempotent)."""
    root = logging.getLogger()
    for handler in root.handlers:
        if handler.get_name() == _HANDLER_NAME:
            return handler
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
    root.addHandler(handler)
    root.setLevel(level)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return handler
