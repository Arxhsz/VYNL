"""One model of the desktop's audio outputs (contract §4.2) plus selection.

Entries: ``local`` (this Mac's own built-in output, "This Mac": selecting it
reopens PortAudio on the built-in speakers/headphones even when macOS routes
to AirPlay), ``system`` (the current macOS default output route, e.g. AirPlay
chosen in Sound settings, picked up by reopening PortAudio), Cast devices (``cast:<uuid>``) and Cast groups
(``group:<uuid>``, only when pychromecast reports ``cast_type == "group"``).

The registry does no Tk work. ``add_listener`` callbacks run on worker threads;
UI code must marshal to the Tk thread itself.
"""
import concurrent.futures
import re
import threading
import unicodedata

from .chromecast import (CAST_CONNECTED, CAST_CONNECTING, CAST_DISCONNECTED, CAST_FAILED)

MAX_OUTPUTS = 12
OUTPUT_ID_MAX = 40
OUTPUT_NAME_MAX = 24
OUTPUT_ID_PATTERN = re.compile(r"^[a-z0-9:_.-]{1,40}$")
LOCAL_ID = "local"
SYSTEM_ID = "system"
KINDS = ("local", "system", "cast", "cast_group")
STATES = ("idle", "connecting", "connected", "failed", "disconnected")
LOCAL_NAME = "This Mac"
SYSTEM_FALLBACK_NAME = "System output"


def sanitize_output_name(value, fallback="Speaker"):
    """NFKD, drop combining marks, non-ASCII -> '?', collapse spaces, <= 24 bytes."""
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    decomposed = unicodedata.normalize("NFKD", value)
    characters = []
    for character in decomposed:
        if unicodedata.combining(character):
            continue
        if character.isspace():
            characters.append(" ")
        elif " " <= character <= "~":
            characters.append(character)
        else:
            characters.append("?")
    name = " ".join("".join(characters).split())
    name = name[:OUTPUT_NAME_MAX].rstrip()
    return name or fallback


def valid_output_id(value):
    return (isinstance(value, str) and len(value.encode("ascii", "replace")) <= OUTPUT_ID_MAX
            and OUTPUT_ID_PATTERN.match(value) is not None)


def query_system_output_name():
    """Name of the current default output device as CoreAudio/PortAudio reports it."""
    try:
        import sounddevice as sd
        device = sd.query_devices(kind="output")
        return device.get("name") if isinstance(device, dict) else device["name"]
    except Exception:
        return None


class OutputRegistry:
    """Model + selection API for local, system-route and Google Cast outputs.

    Args:
      cast_controller: ``CastController`` (or a compatible fake).
      reopen_system_output: callable() that reopens PortAudio on the current OS
        default route and returns that device's name. Runs on a worker thread.
      reopen_local_output: callable() that moves PortAudio to this Mac's
        built-in output (no-op when already there) and returns its name. Runs
        on a worker thread. Without it ``local`` only stops Cast.
      system_output_name: callable() -> str | None for the current route name.

    API:
      outputs() -> list[dict(id, name, kind, state)]  (sanitized, ordered, <= 12)
      snapshot() -> {"outputs": [...], "active_id": str}
      select(output_id) -> Future[{"output_id", "status", "message"}] where status
        is "connected" or "failed" (contract §4.3 result values)
      refresh(timeout=5.0) -> Future (Cast rediscovery)
      add_listener(fn) -> fn(snapshot) after every change (worker thread)
    """

    def __init__(self, cast_controller, reopen_system_output=None,
                 system_output_name=query_system_output_name, reopen_local_output=None):
        self.cast = cast_controller
        self._reopen_system_output = reopen_system_output
        self._reopen_local_output = reopen_local_output
        self._system_output_name = system_output_name
        self._lock = threading.Lock()
        self._listeners = []
        self._route = LOCAL_ID          # which non-Cast entry is audible
        self._route_state = "connected"
        self._system_name = None
        self._last_snapshot = None
        if cast_controller is not None:
            cast_controller.add_listener(lambda _snapshot: self._changed())

    # ---- model ---------------------------------------------------------
    def add_listener(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def _cast_snapshot(self):
        if self.cast is None:
            return {"state": "idle", "active_id": "", "target_id": "", "devices": []}
        return self.cast.snapshot()

    def outputs(self):
        return self.snapshot()["outputs"]

    def snapshot(self):
        cast = self._cast_snapshot()
        system_name = self._system_name
        if system_name is None:
            system_name = self._system_output_name() if self._system_output_name else None
            self._system_name = system_name
        cast_active = cast["active_id"]
        entries = []

        def route_state(entry_id):
            if cast_active:
                return "idle"
            return self._route_state if self._route == entry_id else "idle"

        entries.append({"id": LOCAL_ID, "name": LOCAL_NAME, "kind": "local",
                        "state": route_state(LOCAL_ID)})
        entries.append({"id": SYSTEM_ID,
                        "name": sanitize_output_name(system_name, SYSTEM_FALLBACK_NAME),
                        "kind": "system", "state": route_state(SYSTEM_ID)})
        devices, groups, seen = [], [], {LOCAL_ID, SYSTEM_ID}
        for device in cast["devices"]:
            output_id = getattr(device, "output_id", "")
            kind = getattr(device, "kind", "cast")
            if not valid_output_id(output_id) or output_id in seen or kind not in ("cast", "cast_group"):
                continue
            seen.add(output_id)
            state = "idle"
            if output_id == cast_active:
                state = "connected"
            elif output_id == cast["target_id"] and cast["state"] in (
                    CAST_CONNECTING, CAST_FAILED, CAST_DISCONNECTED):
                state = cast["state"]
            entry = {"id": output_id, "name": sanitize_output_name(device.name, "Google Cast"),
                     "kind": kind, "state": state}
            (groups if kind == "cast_group" else devices).append(entry)
        devices.sort(key=lambda entry: entry["name"].casefold())
        groups.sort(key=lambda entry: entry["name"].casefold())
        entries = (entries + devices + groups)[:MAX_OUTPUTS]
        if cast_active and any(entry["id"] == cast_active for entry in entries):
            active_id = cast_active
        elif cast_active:
            active_id = cast_active  # truncated away but still playing
        else:
            active_id = self._route if self._route_state == "connected" else ""
        return {"outputs": entries, "active_id": active_id}

    def _changed(self):
        snapshot = self.snapshot()
        with self._lock:
            if snapshot == self._last_snapshot:
                return
            self._last_snapshot = snapshot
            listeners = tuple(self._listeners)
        for callback in listeners:
            try:
                callback(snapshot)
            except Exception:
                pass

    def mark_route(self, output_id, name=None):
        """Record that PortAudio now plays on ``local``/``system`` (UI-driven switch)."""
        if output_id not in (LOCAL_ID, SYSTEM_ID):
            raise ValueError(output_id)
        with self._lock:
            self._route = output_id
            self._route_state = "connected"
        if output_id == SYSTEM_ID:
            self._system_name = name or None
        self._changed()

    def invalidate_system_name(self):
        """Re-read the OS route name on the next snapshot (e.g. after a route change)."""
        self._system_name = None
        self._changed()

    # ---- selection -----------------------------------------------------
    def refresh(self, timeout=None):
        if self.cast is None:
            future = concurrent.futures.Future()
            future.set_result([])
            return future
        return self.cast.discover(timeout)

    def select(self, output_id):
        """Apply a selection; always resolves (never raises through the future)."""
        result = concurrent.futures.Future()

        def finish(status, message=""):
            if not result.done():
                result.set_result({"output_id": output_id, "status": status,
                                   "message": message})
            self._changed()

        snapshot = self.snapshot()
        known = {entry["id"]: entry for entry in snapshot["outputs"]}
        if output_id not in known and not (
                self.cast is not None and valid_output_id(output_id)
                and self.cast.device(output_id) is not None):
            finish("failed", "unknown output")
            return result
        # ``local`` is re-checked even when marked active: the stream may have
        # been opened on a non-built-in default (e.g. AirPlay at launch).
        if output_id == snapshot["active_id"] and not (
                output_id == LOCAL_ID and self._reopen_local_output is not None):
            finish("connected", "already active")
            return result
        if output_id in (LOCAL_ID, SYSTEM_ID):
            threading.Thread(target=self._select_route, args=(output_id, finish),
                             name="vynl-output-select", daemon=True).start()
            return result

        future = self.cast.connect(output_id)

        def cast_done(done):
            try:
                state, message = done.result()
            except Exception as exc:
                finish("failed", str(exc) or "speaker did not respond")
                return
            if state == CAST_CONNECTED:
                finish("connected", message)
            else:
                finish("failed", message)

        future.add_done_callback(cast_done)
        return result

    def _select_route(self, output_id, finish):
        try:
            if self.cast is not None and self._cast_snapshot()["state"] in (
                    CAST_CONNECTED, CAST_CONNECTING):
                try:
                    self.cast.stop().result(timeout=20)
                except Exception:
                    pass  # the Mac is unmuted by stop() regardless
            name = None
            reopen = (self._reopen_system_output if output_id == SYSTEM_ID
                      else self._reopen_local_output)
            if reopen is not None:
                with self._lock:
                    self._route_state = "connecting"
                name = reopen()
            with self._lock:
                self._route = output_id
                self._route_state = "connected"
            if output_id == SYSTEM_ID:
                self._system_name = name or None
            finish("connected", name or "")
        except Exception as exc:
            with self._lock:
                self._route_state = "connected"  # the previous stream keeps playing
            finish("failed", str(exc) or "could not switch output")
