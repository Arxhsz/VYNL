"""Google Cast output: live MP3 HTTP stream (LivePcmStream) and CastController.

Threading model
---------------
* ``LivePcmStream.publish`` runs on the PortAudio callback. It only appends the
  block to a bounded deque (drop-oldest); it takes no lock and never encodes.
* One encoder thread drains the deque every ``ENCODE_TICK_S``, encodes with a
  single LAME encoder, splits the output into whole MP3 frames and pushes them
  to per-listener bounded deques (drop-oldest). If the audio callback stops
  feeding PCM (output stream reopen, device switch) the encoder thread encodes
  real-time digital silence with the *same* encoder so the bitstream and its
  bit reservoir stay continuous.
* Each HTTP listener thread waits on its own event and writes frames. Socket
  writes happen with no lock held and a send timeout, so a stalled speaker can
  only lose its own frames. After any discontinuity (frames dropped, a new
  listener joining mid-stream, or the encoder stalling) the listener first gets
  a bridge frame (see ``mp3.py``) so the decoder never sees a broken reservoir.
* ``CastController`` runs every pychromecast call on short-lived worker threads
  under a deadline, serialised by one dispatcher thread; callers (Tk, registry)
  only receive futures and state callbacks.
"""
import collections
import concurrent.futures
import errno
import http.server
import logging
import socket
import threading
import time
import urllib.parse

from ..core.protocol import CHANNELS, FRAMES, PAYLOAD_BYTES, RATE
from .mp3 import BridgeFrameFactory, FrameSplitter, is_info_frame, main_data_begin

LOG = logging.getLogger("vynl.cast")

CAST_HTTP_PORT = 8766
CAST_HTTP_PORT_ATTEMPTS = 10
STREAM_PATH = "/vynl.mp3"
MP3_BITRATE_KBPS = 192
MP3_QUALITY = 2
MP3_FRAME_SAMPLES = 1152
MP3_FRAME_SECONDS = MP3_FRAME_SAMPLES / RATE  # 24 ms at 48 kHz
BLOCK_SECONDS = FRAMES / RATE

# 100 ms of PCM between the audio callback and the encoder thread. The encoder
# drains it every 10 ms, so it only fills if the encoder thread is starved.
PCM_QUEUE_BLOCKS = 20
ENCODE_TICK_S = .010
# Encode synthetic silence once the callback has not fed PCM for this long.
INPUT_STARVED_S = .100
# Per-listener frame queue: ~0.5 s of audio. Cast keeps its own multi-second
# receive buffer, so a deeper server queue would only add latency.
LISTENER_QUEUE_FRAMES = 21
# A listener with nothing to send for this long gets real-time silence frames.
LISTENER_STALL_S = .300
LISTENER_SEND_TIMEOUT_S = 5.0
# Kernel send buffer per listener (~0.7 s at 192 kbit/s). The macOS default
# auto-tunes to hundreds of KB, which would hide a stalled speaker for tens of
# seconds and add that much latency once it resumes.
LISTENER_SNDBUF_BYTES = 16384


class _PcmQueue(collections.deque):
    """Bounded deque with the small Queue-like surface older callers used."""

    def empty(self):
        return not self

    def qsize(self):
        return len(self)


def _new_encoder():
    import lameenc
    encoder = lameenc.Encoder()
    encoder.set_bit_rate(MP3_BITRATE_KBPS)
    encoder.set_in_sample_rate(RATE)
    encoder.set_channels(CHANNELS)
    encoder.set_quality(MP3_QUALITY)
    try:
        encoder.silence()  # keep LAME's own stdout chatter quiet
    except Exception:
        pass
    return encoder


class _Listener:
    __slots__ = ("frames", "event", "dropped", "address")

    def __init__(self, address):
        # Items are (sequence, frame, previous_frame).
        self.frames = collections.deque(maxlen=LISTENER_QUEUE_FRAMES)
        self.event = threading.Event()
        self.dropped = 0
        self.address = address

    def push(self, items):
        overflow = len(self.frames) + len(items) - LISTENER_QUEUE_FRAMES
        if overflow > 0:
            self.dropped += overflow
        self.frames.extend(items)
        self.event.set()

    def take_all(self):
        items = []
        frames = self.frames
        while True:
            try:
                items.append(frames.popleft())
            except IndexError:
                return items


class LivePcmStream:
    """Bounded MP3 encoder and HTTP fan-out for Google Cast receivers."""

    # One pre-encoded, self-contained (main_data_begin = 0) silent MP3 frame at
    # the live encoder's exact bitrate/sample rate/channel mode. Lazily built
    # so lameenc only loads when Cast is used.
    _silence_mp3: bytes = b""
    _bridge_factory = None

    @classmethod
    def _make_silence_mp3(cls) -> bytes:
        """Return one valid, self-contained silent MP3 frame (cached)."""
        if cls._silence_mp3:
            return cls._silence_mp3
        encoder = _new_encoder()
        splitter = FrameSplitter()
        frames = []
        for _ in range(64):  # ~320 ms: well past LAME's start-up frames
            frames.extend(splitter.feed(encoder.encode(bytes(PAYLOAD_BYTES))))
        candidates = [frame for frame in frames[2:]
                      if not is_info_frame(frame) and main_data_begin(frame) == 0]
        if not candidates:
            raise RuntimeError("LAME produced no self-contained silent frame")
        cls._silence_mp3 = candidates[len(candidates) // 2]
        cls._bridge_factory = BridgeFrameFactory(cls._silence_mp3)
        return cls._silence_mp3

    @classmethod
    def _bridge(cls, previous_frame=None):
        if cls._bridge_factory is None:
            cls._make_silence_mp3()
        return cls._bridge_factory.bridge(previous_frame)

    def __init__(self, stop_event, port=CAST_HTTP_PORT):
        self.stop_event = stop_event
        self.port = port
        self.preferred_port = port
        self.lock = threading.Lock()  # guards listeners + lifecycle; never held for I/O
        self.listeners = set()
        self.server = None
        self.pcm_queue = _PcmQueue(maxlen=PCM_QUEUE_BLOCKS)
        self._has_listeners = False
        self._halt = threading.Event()
        self._encoder_thread = None
        self._server_thread = None
        self.stats = collections.Counter()

    # ---- lifecycle -----------------------------------------------------
    def start(self):
        """Start the HTTP server and encoder (idempotent). Raises OSError if no port binds."""
        with self.lock:
            if self.server is not None:
                return self.port
            self._make_silence_mp3()
            server = self._bind_server()
            self.server = server
            self.port = server.server_address[1]
            self._halt.clear()
            self.pcm_queue.clear()
            self._server_thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": .25},
                name="vynl-cast-http", daemon=True)
            self._server_thread.start()
            self._encoder_thread = threading.Thread(
                target=self._encode_loop, name="vynl-cast-mp3", daemon=True)
            self._encoder_thread.start()
            return self.port

    @property
    def running(self):
        return self.server is not None

    def stream_url(self, local_ip):
        return f"http://{local_ip}:{self.port}{STREAM_PATH}"

    def _bind_server(self):
        handler = self._handler_class()

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True
            request_queue_size = 8

        last_error = None
        candidates = [self.preferred_port + offset for offset in range(CAST_HTTP_PORT_ATTEMPTS)]
        candidates.append(0)  # finally let the OS choose a free port
        for port in candidates:
            try:
                return Server(("0.0.0.0", port), handler)
            except OSError as exc:
                last_error = exc
                if exc.errno not in (errno.EADDRINUSE, errno.EACCES):
                    raise
        raise last_error

    def close(self):
        """Stop serving: wake and drop listeners, stop the encoder, close the socket."""
        with self.lock:
            server = self.server
            self.server = None
            self._halt.set()
            listeners = tuple(self.listeners)
            self.listeners.clear()
            self._has_listeners = False
        for listener in listeners:
            listener.event.set()
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()
        thread = self._encoder_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._encoder_thread = None
        self.pcm_queue.clear()

    def _stopping(self):
        return self._halt.is_set() or self.stop_event.is_set()

    # ---- audio path ----------------------------------------------------
    def publish(self, pcm):
        """Hand one S16 block to the encoder. O(1), lock-free, never blocks."""
        if self._has_listeners:
            self.pcm_queue.append(pcm)  # deque(maxlen): drops oldest when full

    # ---- listeners -----------------------------------------------------
    def _add_listener(self, listener):
        with self.lock:
            if self.server is None:
                return False
            self.listeners.add(listener)
            self._has_listeners = True
        self.stats["listeners_connected"] += 1
        return True

    def _remove_listener(self, listener):
        with self.lock:
            self.listeners.discard(listener)
            self._has_listeners = bool(self.listeners)
        self.stats["listener_frames_dropped"] += listener.dropped

    def listener_count(self):
        with self.lock:
            return len(self.listeners)

    def _handler_class(self):
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "VYNL"
            sys_version = ""

            def _send_stream_headers(inner):
                inner.send_response(200)
                inner.send_header("Content-Type", "audio/mpeg")
                inner.send_header("Cache-Control", "no-cache, no-store")
                inner.send_header("Pragma", "no-cache")
                inner.send_header("Connection", "close")
                inner.send_header("Accept-Ranges", "none")
                inner.send_header("icy-name", "VYNL Live")
                inner.end_headers()

            def _route_ok(inner):
                if urllib.parse.urlparse(inner.path).path != STREAM_PATH:
                    inner.send_error(404)
                    return False
                return True

            def do_HEAD(inner):
                if inner._route_ok():
                    inner._send_stream_headers()
                inner.close_connection = True

            def do_GET(inner):
                if not inner._route_ok():
                    return
                inner.close_connection = True
                listener = _Listener(inner.client_address[0])
                if not owner._add_listener(listener):
                    inner.send_error(503)
                    return
                try:
                    inner.connection.settimeout(LISTENER_SEND_TIMEOUT_S)
                    try:
                        inner.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF,
                                                    LISTENER_SNDBUF_BYTES)
                    except OSError:
                        pass
                    inner._send_stream_headers()
                    owner._serve_listener(listener, inner.wfile)
                except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                    pass
                finally:
                    owner._remove_listener(listener)

            def log_message(inner, _format, *_args):
                return

        return Handler

    def _serve_listener(self, listener, wfile):
        last_sequence = None
        last_frame = None
        needs_bridge = True  # joining mid-stream: the reservoir is unknown
        stalled_since = None
        while not self._stopping():
            if not listener.event.wait(LISTENER_STALL_S if stalled_since is None
                                       else MP3_FRAME_SECONDS):
                if self._stopping():
                    break
                # The encoder stalled: keep the speaker fed with silence frames
                # at roughly real-time rate, each preserving the reservoir.
                stalled_since = stalled_since or time.monotonic()
                wfile.write(self._bridge(last_frame))
                wfile.flush()
                self.stats["silence_frames_inserted"] += 1
                needs_bridge = False  # bridge already carries last_frame's tail
                continue
            listener.event.clear()
            items = listener.take_all()
            if not items:
                continue
            stalled_since = None
            out = []
            for sequence, frame, previous in items:
                if needs_bridge or (last_sequence is not None and sequence != last_sequence + 1):
                    out.append(self._bridge(previous))
                    self.stats["bridge_frames"] += 1
                    needs_bridge = False
                out.append(frame)
                last_sequence = sequence
                last_frame = frame
            wfile.write(b"".join(out))
            wfile.flush()
            self.stats["frames_sent"] += len(items)

    # ---- encoder thread ------------------------------------------------
    def _drain_pcm(self):
        blocks = []
        queue = self.pcm_queue
        while True:
            try:
                blocks.append(queue.popleft())
            except IndexError:
                return blocks

    def _encode_loop(self):
        encoder = None
        splitter = FrameSplitter()
        sequence = 0
        previous = None
        last_fed = time.monotonic()
        silence_block = bytes(PAYLOAD_BYTES)
        while not self._stopping():
            time.sleep(ENCODE_TICK_S)
            if not self._has_listeners:
                if encoder is not None:
                    # Session over: flush and drop the encoder so the next
                    # listener starts from a fresh, consistent bitstream.
                    try:
                        encoder.flush()
                    except Exception:
                        pass
                    encoder = None
                    splitter.reset()
                    previous = None
                self.pcm_queue.clear()
                continue
            if encoder is None:
                try:
                    encoder = _new_encoder()
                except Exception as exc:  # lameenc missing/broken
                    LOG.warning("MP3 encoder unavailable: %s", exc)
                    self.stats["encoder_errors"] += 1
                    time.sleep(1.0)
                    continue
                last_fed = time.monotonic()
            now = time.monotonic()
            blocks = self._drain_pcm()
            if blocks:
                last_fed = now
            elif now - last_fed >= INPUT_STARVED_S:
                count = int((now - last_fed) / BLOCK_SECONDS)
                blocks = [silence_block] * count
                last_fed += count * BLOCK_SECONDS
                self.stats["synthetic_silence_blocks"] += count
            if not blocks:
                continue
            started = time.perf_counter()
            try:
                encoded = encoder.encode(b"".join(blocks))
            except Exception as exc:
                LOG.warning("MP3 encode failed: %s", exc)
                self.stats["encoder_errors"] += 1
                encoder = None
                splitter.reset()
                continue
            self.stats["encode_us_total"] += int((time.perf_counter() - started) * 1e6)
            self.stats["pcm_blocks_encoded"] += len(blocks)
            frames = splitter.feed(encoded)
            if not frames:
                continue
            items = []
            for frame in frames:
                if is_info_frame(frame):
                    continue
                items.append((sequence, frame, previous))
                previous = frame
                sequence += 1
            if not items:
                continue
            self.stats["frames_encoded"] += len(items)
            with self.lock:
                listeners = tuple(self.listeners)
            for listener in listeners:
                listener.push(items)
        if encoder is not None:
            try:
                encoder.flush()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Cast control
# ---------------------------------------------------------------------------

CAST_IDLE = "idle"
CAST_DISCOVERING = "discovering"
CAST_CONNECTING = "connecting"
CAST_CONNECTED = "connected"
CAST_FAILED = "failed"
CAST_DISCONNECTED = "disconnected"
CAST_STATES = (CAST_IDLE, CAST_DISCOVERING, CAST_CONNECTING, CAST_CONNECTED,
               CAST_FAILED, CAST_DISCONNECTED)

DISCOVERY_TIMEOUT_S = 5.0
CONNECT_TIMEOUT_S = 20.0
PLAYBACK_START_TIMEOUT_S = 12.0
STOP_TIMEOUT_S = 6.0
RECOVERY_TIMEOUT_S = 20.0
DEFAULT_MEDIA_RECEIVER = "CC1AD845"
ENDED_IDLE_REASONS = ("CANCELLED", "INTERRUPTED", "FINISHED", "ERROR")


class CastDevice:
    """Immutable-ish description of a discovered Cast target."""

    __slots__ = ("output_id", "name", "kind", "uuid", "host", "model", "cast")

    def __init__(self, output_id, name, kind, uuid, host, model, cast):
        self.output_id = output_id
        self.name = name
        self.kind = kind
        self.uuid = uuid
        self.host = host
        self.model = model
        self.cast = cast

    @property
    def is_group(self):
        return self.kind == "cast_group"

    def __repr__(self):
        return f"CastDevice({self.output_id!r}, {self.name!r}, {self.kind!r})"


def cast_device_from_pychromecast(cast):
    info = cast.cast_info
    uuid_hex = str(info.uuid).replace("-", "").lower()
    is_group = getattr(info, "cast_type", None) == "group"
    kind = "cast_group" if is_group else "cast"
    output_id = ("group:" if is_group else "cast:") + uuid_hex
    return CastDevice(output_id, info.friendly_name or info.model_name or "Google Cast",
                      kind, uuid_hex, info.host, info.model_name, cast)


def _local_ip_for(host):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((host, 8009))
        return probe.getsockname()[0]


class CastOperationTimeout(Exception):
    pass


class CastController:
    """Discovery, connect, stop and recovery for Google Cast, off the UI/audio threads.

    Public API (thread-safe; nothing here blocks the caller except ``shutdown``,
    which is bounded by its ``timeout``):
      discover(timeout=5.0) -> Future[list[CastDevice]]
      connect(output_id)    -> Future[(state, message)]
      stop()                -> Future[(state, message)]
      shutdown(timeout=2.0)
      snapshot()            -> dict(state, message, active_id, target_id, devices)
      devices               -> list[CastDevice] from the last discovery
      add_listener(fn)      -> fn(snapshot) on every state change (worker thread)

    ``set_local_muted(bool)`` is called with True only once the speaker reports
    PLAYING/BUFFERING for our stream and with False as soon as Cast is stopped,
    fails, drops, or is superseded, so the Mac is never left silent.
    """

    def __init__(self, stream, set_local_muted=None, stop_event=None, *,
                 cast_module=None, local_ip_for=_local_ip_for,
                 discovery_timeout=DISCOVERY_TIMEOUT_S, connect_timeout=CONNECT_TIMEOUT_S,
                 playback_timeout=PLAYBACK_START_TIMEOUT_S, stop_timeout=STOP_TIMEOUT_S,
                 recovery_timeout=RECOVERY_TIMEOUT_S, quit_settle_s=.75):
        self.stream = stream
        self._set_local_muted = set_local_muted or (lambda _muted: None)
        self._external_stop = stop_event
        self._cast_module = cast_module
        self._local_ip_for = local_ip_for
        self.discovery_timeout = discovery_timeout
        self.connect_timeout = connect_timeout
        self.playback_timeout = playback_timeout
        self.stop_timeout = stop_timeout
        self.recovery_timeout = recovery_timeout
        self.quit_settle_s = quit_settle_s
        self._lock = threading.RLock()
        self._jobs = collections.deque()
        self._wake = threading.Event()
        self._listeners = []
        self._closed = False
        self.state = CAST_IDLE
        self.message = ""
        self.devices = []
        self.active = None        # CastDevice whose speaker is playing our stream
        self.target_id = ""       # output id of the latest connect request
        self._browser = None
        # Every connect/stop/shutdown request takes a new token when it is
        # *submitted*; work and callbacks carrying an older token are stale.
        self._session = 0
        self._media_event = threading.Event()
        self._player_state = None
        self._stream_url = None
        self._recovering = False
        self._dispatcher = threading.Thread(target=self._dispatch_loop,
                                            name="vynl-cast-control", daemon=True)
        self._dispatcher.start()

    # ---- public --------------------------------------------------------
    def add_listener(self, callback):
        with self._lock:
            self._listeners.append(callback)

    def snapshot(self):
        with self._lock:
            active_id = self.active.output_id if (self.active and self.state == CAST_CONNECTED) else ""
            return {"state": self.state, "message": self.message, "active_id": active_id,
                    "target_id": self.target_id, "devices": list(self.devices)}

    def device(self, output_id):
        with self._lock:
            for device in self.devices:
                if device.output_id == output_id:
                    return device
        return None

    def discover(self, timeout=None):
        timeout = self.discovery_timeout if timeout is None else timeout
        return self._submit("discover", lambda: self._do_discover(timeout), timeout + 5.0)

    def connect(self, output_id):
        with self._lock:
            self.target_id = output_id
            token = self._new_session()
        return self._submit("connect", lambda: self._do_connect(output_id, token),
                            self.connect_timeout + self.playback_timeout + 5.0)

    def stop(self):
        with self._lock:
            token = self._new_session()  # in-flight connects become stale now
        self._set_local_muted(False)     # restore the Mac before the speaker answers
        return self._submit("stop", lambda: self._do_stop(token), self.stop_timeout * 2 + 2.0)

    def shutdown(self, timeout=2.0):
        """Stop Cast playback and discovery; waits at most ``timeout`` seconds."""
        if self._closed:
            return
        with self._lock:
            token = self._new_session()
        self._set_local_muted(False)
        future = self._submit("shutdown", lambda: self._do_shutdown(token), max(timeout, 3.0))
        try:
            future.result(timeout=timeout)
        except Exception:
            pass
        self._closed = True
        self._wake.set()

    # ---- dispatcher ----------------------------------------------------
    def _new_session(self):
        self._session += 1
        return self._session

    def _current(self, token):
        return token == self._session

    def _submit(self, name, function, deadline):
        future = concurrent.futures.Future()
        if self._closed:
            future.set_exception(RuntimeError("Cast controller is shut down"))
            return future
        self._jobs.append((name, function, deadline, future))
        self._wake.set()
        return future

    def _dispatch_loop(self):
        while not self._closed:
            self._wake.wait(.25)
            self._wake.clear()
            if self._external_stop is not None and self._external_stop.is_set():
                # The app is closing: tidy up the speaker in the background.
                self._external_stop = None
                with self._lock:
                    token = self._new_session()
                self._set_local_muted(False)
                self._jobs.append(("shutdown", lambda: self._do_shutdown(token), 4.0,
                                   concurrent.futures.Future()))
            while self._jobs:
                name, function, deadline, future = self._jobs.popleft()
                if future.set_running_or_notify_cancel():
                    self._run_with_deadline(name, function, deadline, future)

    def _run_with_deadline(self, name, function, deadline, future):
        """Run ``function`` on a disposable thread; abandon it after ``deadline``."""
        outcome = {}

        def runner():
            try:
                outcome["value"] = function()
            except BaseException as exc:  # reported through the future
                outcome["error"] = exc

        worker = threading.Thread(target=runner, name=f"vynl-cast-{name}", daemon=True)
        worker.start()
        worker.join(deadline)
        if worker.is_alive():
            LOG.warning("Cast %s timed out after %.1f s", name, deadline)
            with self._lock:
                self._new_session()  # whatever the stuck worker does later is ignored
            if name == "connect":
                self._fail("speaker did not respond")
            elif name == "discover":
                self._set_state(CAST_CONNECTED if self.active else CAST_FAILED,
                                "Discovery timed out")
            else:
                self._finish_stop("Google Cast stopped • Mac output restored")
            future.set_exception(CastOperationTimeout(f"{name} timed out"))
        elif "error" in outcome:
            future.set_exception(outcome["error"])
        else:
            future.set_result(outcome.get("value"))

    # ---- state helpers -------------------------------------------------
    def _set_state(self, state, message="", force=False):
        with self._lock:
            changed = force or (state, message) != (self.state, self.message)
            self.state = state
            self.message = message
            listeners = tuple(self._listeners)
            snapshot = self.snapshot()
        if changed:
            for callback in listeners:
                try:
                    callback(snapshot)
                except Exception:
                    LOG.exception("Cast state listener failed")

    def _fail(self, message):
        self._set_local_muted(False)
        self._set_state(CAST_FAILED, message)
        return CAST_FAILED, message

    def _finish_stop(self, message):
        self._set_local_muted(False)
        with self._lock:
            self.active = None
        self._set_state(CAST_DISCONNECTED, message)
        return CAST_DISCONNECTED, message

    def _module(self):
        if self._cast_module is None:
            import pychromecast
            self._cast_module = pychromecast
        return self._cast_module

    # ---- operations (worker threads) ----------------------------------
    def _do_discover(self, timeout):
        previous_state = self.state
        if previous_state not in (CAST_CONNECTED, CAST_CONNECTING):
            self._set_state(CAST_DISCOVERING, "Looking for Google speakers…")
        try:
            casts, browser = self._module().get_chromecasts(timeout=timeout)
        except Exception as exc:
            if self.state == CAST_DISCOVERING:
                self._set_state(CAST_FAILED, f"Discovery failed: {exc}")
            raise
        devices, seen = [], set()
        for cast in casts:
            try:
                device = cast_device_from_pychromecast(cast)
            except Exception:
                continue
            if device.output_id not in seen:
                seen.add(device.output_id)
                devices.append(device)
        devices.sort(key=lambda item: (item.is_group, item.name.casefold()))
        with self._lock:
            old_browser, self._browser = self._browser, browser
            if self.active is not None:
                # Keep the live session's Chromecast object (it owns the socket).
                devices = [self.active if device.output_id == self.active.output_id else device
                           for device in devices]
            self.devices = devices
            active = self.active
        if old_browser is not None and old_browser is not browser and active is None:
            self._stop_browser(old_browser)
        if self.state == CAST_DISCOVERING:
            count = len(devices)
            self._set_state(CAST_IDLE, f"Found {count} Google speaker{'s' if count != 1 else ''}.")
        else:
            self._set_state(self.state, self.message, force=True)  # device list changed
        return devices

    @staticmethod
    def _stop_browser(browser):
        try:
            browser.stop_discovery()
        except Exception:
            pass

    def _usable_cast(self, device):
        """Chromecast objects cannot restart after disconnect(); recreate if needed."""
        cast = device.cast
        socket_client = getattr(cast, "socket_client", None)
        if socket_client is None or not getattr(socket_client, "is_stopped", False):
            return cast
        module = self._module()
        zconf = getattr(self._browser, "zc", None)
        fresh = module.get_chromecast_from_cast_info(cast.cast_info, zconf)
        device.cast = fresh
        return fresh

    def _do_connect(self, output_id, token):
        if not self._current(token):
            return CAST_FAILED, "superseded"
        device = self.device(output_id)
        if device is None:
            return self._fail("unknown output")
        if self.active is not None and self.active.output_id == output_id and self.state == CAST_CONNECTED:
            return CAST_CONNECTED, self.message
        if self.active is not None:  # switching speakers
            previous = self.active
            self._set_local_muted(False)
            with self._lock:
                self.active = None
            self._stop_cast(previous)
        self._set_state(CAST_CONNECTING, f"Connecting to {device.name}…")
        try:
            cast = self._usable_cast(device)
            self.stream.start()
            cast.wait(timeout=self.connect_timeout)
            if not self._current(token):
                return CAST_FAILED, "superseded"
            self._register_listeners(cast, device)
            # A Nest speaker may still hold a Bluetooth session. End that
            # receiver before loading the default media receiver.
            cast.quit_app()
            if self.quit_settle_s:
                time.sleep(self.quit_settle_s)
            if not self._current(token):
                return CAST_FAILED, "superseded"
            self._start_playback(cast, device)
            playing = self._wait_playing(token, self.playback_timeout)
        except Exception as exc:
            if not self._current(token):
                self._stop_cast(device)
                return CAST_FAILED, "superseded"
            self._stop_cast(device)
            return self._fail(str(exc) or exc.__class__.__name__)
        if not self._current(token):
            # Stop/another connect arrived while this speaker was starting.
            self._stop_cast(device)
            return CAST_FAILED, "superseded"
        if not playing:
            self._stop_cast(device)
            return self._fail("speaker did not start playback")
        with self._lock:
            self.active = device
        self._set_local_muted(True)
        message = f"Streaming to {device.name} • Mac muted"
        self._set_state(CAST_CONNECTED, message)
        return CAST_CONNECTED, message

    def _start_playback(self, cast, device):
        url = self.stream.stream_url(self._local_ip_for(device.host))
        self._stream_url = url
        self._player_state = None
        self._media_event.clear()
        cast.media_controller.play_media(url, "audio/mpeg", title="VYNL Live",
                                         stream_type="LIVE")

    def _wait_playing(self, token, timeout):
        deadline = time.monotonic() + timeout
        while self._current(token):
            if self._player_state in ("PLAYING", "BUFFERING"):
                return True
            if self._player_state == "ENDED":
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._media_event.wait(min(.25, remaining))
            self._media_event.clear()
        return False

    def _register_listeners(self, cast, device):
        controller = self

        class MediaListener:
            def new_media_status(self, status):
                controller._on_media_status(device, status)

            def load_media_failed(self, *_args):
                controller._on_media_ended(device, "speaker could not load the stream")

        class ConnectionListener:
            def new_connection_status(self, status):
                controller._on_connection_status(device, getattr(status, "status", ""))

        class StatusListener:
            def new_cast_status(self, status):
                controller._on_cast_status(device, status)

        if getattr(cast, "_vynl_listeners", False):
            return  # registered on an earlier session; callbacks resolve via self.active
        try:
            cast.media_controller.register_status_listener(MediaListener())
        except Exception:
            pass
        for method, listener in (("register_connection_listener", ConnectionListener()),
                                 ("register_status_listener", StatusListener())):
            register = getattr(cast, method, None)
            if register is not None:
                try:
                    register(listener)
                except Exception:
                    pass
        try:
            cast._vynl_listeners = True
        except Exception:
            pass

    def _stop_cast(self, device, disconnect=False):
        """Best-effort: stop our media and release the speaker. Bounded by timeouts."""
        cast = device.cast
        try:
            cast.media_controller.stop(timeout=self.stop_timeout)
        except Exception:
            pass
        try:
            cast.quit_app(timeout=self.stop_timeout)
        except TypeError:
            try:
                cast.quit_app()
            except Exception:
                pass
        except Exception:
            pass
        if disconnect:
            try:
                cast.disconnect(timeout=self.stop_timeout)
            except Exception:
                pass

    def _do_stop(self, token):
        with self._lock:
            device = self.active
            self.active = None
        if device is not None:
            self._stop_cast(device)
        elif self.state not in (CAST_CONNECTING, CAST_CONNECTED, CAST_FAILED):
            self._set_local_muted(False)
            return self.state, "Google Cast is not active."
        return self._finish_stop("Google Cast stopped • Mac output restored")

    def _do_shutdown(self, token):
        with self._lock:
            device = self.active
            self.active = None
            browser, self._browser = self._browser, None
        if device is not None:
            self._stop_cast(device, disconnect=True)
            self._finish_stop("Google Cast stopped • Mac output restored")
        if browser is not None:
            self._stop_browser(browser)
        try:
            self.stream.close()
        except Exception:
            pass
        return self.state, self.message

    # ---- pychromecast callbacks (socket threads): record, hand off ----
    def _relevant(self, device):
        """Callbacks matter for the speaker we are starting or playing on."""
        return device is self.active or (self.state == CAST_CONNECTING and
                                         device.output_id == self.target_id)

    def _on_media_status(self, device, status):
        if not self._relevant(device):
            return
        content_id = getattr(status, "content_id", None)
        if content_id and self._stream_url and content_id != self._stream_url:
            return  # status of whatever app/media ran before ours
        state = getattr(status, "player_state", None)
        reason = getattr(status, "idle_reason", None)
        if state == "IDLE" and reason in ENDED_IDLE_REASONS:
            if self.state == CAST_CONNECTED or (reason == "ERROR" and content_id):
                self._on_media_ended(device, f"speaker ended playback ({reason.lower()})")
            return
        self._player_state = state
        self._media_event.set()

    def _on_cast_status(self, device, status):
        if device is not self.active or self.state != CAST_CONNECTED:
            return
        app_id = getattr(status, "app_id", None)
        if app_id and app_id != DEFAULT_MEDIA_RECEIVER:
            self._on_media_ended(device, "another app took over the speaker")

    def _on_media_ended(self, device, reason):
        if not self._relevant(device):
            return
        self._player_state = "ENDED"
        self._media_event.set()
        if self.state == CAST_CONNECTED and device is self.active:
            with self._lock:
                token = self._new_session()
            self._set_local_muted(False)
            self._submit("ended", lambda: self._handle_ended(device, token, reason),
                         self.stop_timeout * 2 + 2.0)

    def _handle_ended(self, device, token, reason):
        if not self._current(token):
            return None
        with self._lock:
            if self.active is device:
                self.active = None
        self._stop_cast(device)
        return self._finish_stop(f"{device.name}: {reason} • Mac output restored")

    def _on_connection_status(self, device, status):
        if device is not self.active:
            if status == "CONNECTED":
                self._media_event.set()
            return
        if status in ("LOST", "FAILED", "DISCONNECTED", "FAILED_RESOLVE") and self.state == CAST_CONNECTED:
            # Speaker dropped: make the Mac audible right away, then try to
            # re-establish the stream when pychromecast reconnects.
            self._set_local_muted(False)
            self._set_state(CAST_CONNECTING, f"{device.name} dropped • reconnecting…")
            if not self._recovering:
                self._recovering = True
                with self._lock:
                    token = self._session
                self._submit("recover", lambda: self._recover(device, token),
                             self.recovery_timeout + self.playback_timeout +
                             self.stop_timeout * 2 + 5.0)

    def _recover(self, device, token):
        try:
            deadline = time.monotonic() + self.recovery_timeout
            while self._current(token) and time.monotonic() < deadline:
                cast = device.cast
                socket_client = getattr(cast, "socket_client", None)
                connected = socket_client is not None and getattr(socket_client, "is_connected", False)
                if connected:
                    try:
                        self.stream.start()
                        self._start_playback(cast, device)
                        if self._wait_playing(token, self.playback_timeout):
                            self._set_local_muted(True)
                            self._set_state(CAST_CONNECTED, f"Streaming to {device.name} • Mac muted")
                            return CAST_CONNECTED, self.message
                    except Exception:
                        pass
                time.sleep(.5)
            if not self._current(token):
                return None
            with self._lock:
                self._new_session()
                if self.active is device:
                    self.active = None
            self._stop_cast(device)
            return self._finish_stop(f"{device.name} disconnected • Mac output restored")
        finally:
            self._recovering = False
