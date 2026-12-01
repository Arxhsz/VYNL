"""VynlGui <-> VYNL device link: connection status, device HTTP, speakers, diagnostics.

Everything here runs on the Tk thread except the ``*_job`` helpers, which run
on ``self.tasks`` worker lanes. Device HTTP goes through one
:class:`~vynl.integrations.device_api.DeviceApi` that follows the receiver
engine's current peer IP and the pairing bearer (contract §8.1).

Connection status is read from ``receiver_snapshot()`` on every poll; the
engine derives the state from recent facts only (contract §1.1), so nothing
here looks at packet totals or a remembered peer address.
"""
import collections
import time

from ..core.connection_state import ConnectionState
from ..core.jitter_buffer import LATENCY_PROFILES
from ..integrations.device_api import ApiResult, DeviceApi

S = ConnectionState

# (badge label, status line) per contract §1.1 state.
STATE_TEXT = {
    S.DISCONNECTED: ("OFFLINE", "Receiver stopped"),
    S.DISCOVERING: ("SEARCHING", "Looking for VYNL on this network…"),
    S.DEVICE_FOUND: ("VYNL FOUND", "VYNL found • waiting for it to accept this Mac"),
    S.CONNECTED: ("CONNECTED", "Connected to VYNL • press Play to start the stream"),
    S.WAITING_FOR_STREAM: ("WAITING", "Connected • waiting for audio from VYNL"),
    S.BUFFERING: ("BUFFERING", "Receiving audio from VYNL • buffering…"),
    S.STREAMING: ("STREAMING", "Streaming from VYNL"),
    S.RECONNECTING: ("RECONNECTING", "VYNL stopped answering • reconnecting…"),
    S.ERROR: ("ERROR", "Receiver error"),
}
FATAL_TEXT = {
    "bind_failed": "UDP port {port} is in use by another app • quit it; retrying every 5 s",
    "not_authorized": ("VYNL does not accept this Mac • Settings: Pair with VYNL to pair again, "
                       "or Forget pairing"),
    "device_unpaired": ("VYNL forgot this Mac • Settings: Pair with VYNL to pair again, "
                        "or Forget pairing"),
}
HINT_TEXT = {
    "pair_required": "This VYNL requires pairing • open Settings > Pair with VYNL",
    "firmware_too_old": ("VYNL is not answering paired requests • update its firmware "
                         "or forget pairing in Settings"),
}
BADGE_COLORS = {
    "ok": ("#a9f4ba", "#21352a", "#63866d"),
    "warn": ("#f5d08a", "#342e1a", "#8a6e30"),
    "error": ("#f4a9b0", "#342028", "#8a3040"),
    "idle": ("#d4ced9", "#302d34", "#625e68"),
}
LINK_STATES = (S.CONNECTED, S.WAITING_FOR_STREAM, S.BUFFERING, S.STREAMING)
SPEAKER_KEEPALIVE_S = 30.0       # §4.3: publish on change and at least every 30 s
SPEAKER_RETRY_S = 5.0
SPEAKER_POLL_TAGGED_S = 10.0     # §4.1 backstop poll; ctl_seq triggers the fast path
SPEAKER_POLL_OPEN_S = 2.0        # untagged (open-mode) leases
SPEAKER_APPLIED_MAX = 32
DIAGNOSTICS_PERIOD_S = 1.0
CONTROL_SETTLE_S = 2.0           # ACK flags (2 Hz) catch up with an HTTP stream request
API_ERROR_TEXT = {
    "unauthorized": "VYNL rejected this Mac • pair again in Settings",
    "receiver_not_found": "VYNL has not accepted this receiver yet",
    "timeout": "VYNL did not answer in time",
    "unreachable": "VYNL is not reachable",
    "no_device": "VYNL not found yet",
}


def describe_api_error(result):
    return API_ERROR_TEXT.get(result.error, result.error or "request failed")


def _state(value):
    if isinstance(value, ConnectionState):
        return value
    try:
        return ConnectionState(value)
    except ValueError:
        return S.DISCONNECTED


class DeviceLinkMixin:
    device_http_port = None       # tests: the fake device's HTTP port (real device: 80)
    pairing_record = None
    stream_control_pending = False
    stream_control_at = -1e9
    _device_api_client = None
    _link_key = None

    def _init_device_link(self):
        self.speakers_rev = 0
        self.speakers_dirty = True
        self.speakers_last_publish = -1e9
        self.speakers_last_poll = -1e9
        self.speakers_poll_due = False
        self.speakers_applied = collections.deque(maxlen=SPEAKER_APPLIED_MAX)
        self._speakers_published_key = None
        self.last_diagnostics = None
        self.last_diagnostics_at = 0.0
        self.link_snapshot = None
        registry = getattr(self, "output_registry", None)
        if registry is not None:
            # Worker-thread callback: a plain flag write, picked up by poll().
            registry.add_listener(lambda _snapshot: setattr(self, "speakers_dirty", True))

    # ---- device HTTP -----------------------------------------------------
    def _http_host(self, ip):
        if not ip:
            return None
        return f"{ip}:{self.device_http_port}" if self.device_http_port else ip

    def _device_host(self):
        return self._http_host(getattr(self, "peer_ip", None))

    def _device_bearer(self):
        record = self.pairing_record
        return record.bearer if record is not None else None

    def _device_api(self):
        api = self._device_api_client
        if api is None:
            api = DeviceApi(host_provider=self._device_host,
                            bearer_provider=self._device_bearer)
            self._device_api_client = api
        return api

    def _engine_device_api(self, ip, bearer):
        """Factory handed to the receiver engine (stream-restore nudges)."""
        return DeviceApi(self._http_host(ip), bearer)

    # ---- transport -------------------------------------------------------
    def command(self, action):
        if action == "identify":
            self.identify.set()
            self.hero.itemconfigure(self.status, text="Listening for a song match…")
            return
        if not getattr(self, "peer_ip", None):
            self.hero.itemconfigure(self.status, text="VYNL not found yet • waiting for it on this network")
            return
        api = self._device_api()
        request = {"start": api.stream_start, "stop": api.stream_stop,
                   "purple": api.led_purple}.get(action)
        if request is None:
            return
        if action in ("start", "stop"):
            if self.stream_control_pending:
                return
            self.stream_control_pending = True
            self.hero.itemconfigure(
                self.status, text="Starting stream…" if action == "start" else "Stopping stream…")
        submitted = self.tasks.submit(
            request, on_result=lambda result, name=action: self._control_done(name, result),
            on_error=lambda exc, name=action: self._control_done(
                name, ApiResult(False, None, None, str(exc) or "failed")))
        if not submitted:
            self._control_done(action, ApiResult(False, None, None, "busy, try again"))

    def toggle_stream(self):
        """One transport control whose glyph follows the device's confirmed state."""
        self.command("stop" if self.ui_streaming else "start")

    def _control_done(self, action, result):
        if action in ("start", "stop"):
            self.stream_control_pending = False
        if not result.ok:
            verb = {"start": "start the stream", "stop": "stop the stream"}.get(action, "reach VYNL")
            self.hero.itemconfigure(self.status,
                                    text=f"Could not {verb}: {describe_api_error(result)}")
            return
        if action not in ("start", "stop"):
            return
        data = result.data if isinstance(result.data, dict) else {}
        self.stream_control_at = time.monotonic()
        requested = data.get("stream_requested")
        self.ui_streaming = bool(requested) if isinstance(requested, bool) else action == "start"
        self.hero.itemconfigure(
            self.status, text="Stream requested • waiting for audio" if self.ui_streaming
            else "Stream stopped")
        self._update_control_state()

    # ---- now playing -----------------------------------------------------
    def _post_now_playing(self, peer_ip, fields):
        """Blocking device POST; runs on the "now-playing" worker lane only."""
        if not peer_ip:
            return None
        return self._device_api().now_playing(
            fields["title"], fields.get("artist", ""), fields.get("duration", 0),
            fields.get("position_ms"), bool(fields.get("playing", 1)))

    # ---- connection status (Tk thread, every poll) -------------------------
    def _refresh_link_status(self):
        snap = self.receiver_snapshot()
        self.link_snapshot = snap
        state = _state(snap.get("state"))
        fatal, hint = snap.get("fatal"), snap.get("hint")
        label, text = STATE_TEXT[state]
        tone = ("ok" if state in LINK_STATES or state == S.DEVICE_FOUND else
                "warn" if state == S.RECONNECTING else
                "error" if state == S.ERROR else "idle")
        if fatal in FATAL_TEXT:
            text = FATAL_TEXT[fatal].format(port=snap.get("port", self.port))
            label = {"bind_failed": "PORT BUSY", "not_authorized": "NOT AUTHORIZED",
                     "device_unpaired": "NOT PAIRED"}[fatal]
            tone = "error"
        elif hint in HINT_TEXT and state not in (S.BUFFERING, S.STREAMING):
            text = HINT_TEXT[hint]
            label = "PAIRING REQUIRED" if hint == "pair_required" else "UPDATE VYNL"
            tone = "warn"
        fill, badge_fill, badge_outline = BADGE_COLORS[tone]
        self.hero.itemconfigure(self.connection, text=f"● {label}", fill=fill)
        self.hero.itemconfigure(self.connection_badge, fill=badge_fill, outline=badge_outline)
        ip = snap.get("peer_ip")
        jitter = snap.get("jitter") or {}
        if state in (S.STREAMING, S.BUFFERING):
            metrics = (f"{label}   •   {ip}   •   {jitter.get('buffer_ms', 0)} ms buffered   •   "
                       f"{jitter.get('underflows', 0)} underruns")
        elif ip and state != S.ERROR:
            metrics = f"{label}   •   {ip}"
        else:
            metrics = label
        self.hero.itemconfigure(self.metrics, text=metrics)
        key = (state, fatal, hint)
        if key != self._link_key:
            self._link_key = key
            self.hero.itemconfigure(self.status, text=text)
            self._refresh_settings_labels()   # "PAIR AGAIN" follows the fatal code
        self._sync_transport_glyph(state, snap)
        return snap

    def _sync_transport_glyph(self, state, snap):
        """Follow the device-reported stream request (ACK v2 flag) when known."""
        if (self.stream_control_pending or
                time.monotonic() - self.stream_control_at < CONTROL_SETTLE_S):
            return
        requested = snap.get("dev_stream_requested")
        if state in (S.DISCONNECTED, S.DISCOVERING, S.ERROR):
            requested = False
        if requested is None or bool(requested) == self.ui_streaming:
            return
        self.ui_streaming = bool(requested)
        self._update_control_state()

    def _handle_engine_event(self, kind, value):
        if kind == "ctl_seq":
            self.speakers_poll_due = True
        elif kind == "device_reboot":
            # §1.2: forget applied speaker request ids; the device lost its list.
            self.speakers_applied.clear()
            self.speakers_dirty = True
            self.hero.itemconfigure(self.status, text="VYNL restarted • reconnecting")
        elif kind in ("peer_found", "ip_changed"):
            self.speakers_dirty = True
        elif kind == "stream_restore" and not value:
            self.hero.itemconfigure(self.status, text="VYNL is not sending audio • retrying")

    # ---- speakers (contract §4) -------------------------------------------
    def _speaker_link_ready(self, snap):
        return (snap is not None and _state(snap.get("state")) in LINK_STATES
                and snap.get("hello_version") == 2 and getattr(self, "peer_ip", None)
                and getattr(self, "output_registry", None) is not None)

    def _speaker_sync_tick(self, snap, now=None):
        if not self._speaker_link_ready(snap):
            return
        now = time.monotonic() if now is None else now
        if self.speakers_dirty or now - self.speakers_last_publish >= SPEAKER_KEEPALIVE_S:
            self.speakers_dirty = False
            self.speakers_last_publish = now
            self.tasks.submit_latest("speakers-publish", self._publish_speakers_job,
                                     on_result=self._speakers_published)
        interval = SPEAKER_POLL_TAGGED_S if snap.get("auth") == "paired" else SPEAKER_POLL_OPEN_S
        if self.speakers_poll_due or now - self.speakers_last_poll >= interval:
            self.speakers_poll_due = False
            self.speakers_last_poll = now
            self.tasks.submit_latest("speakers-poll", self._device_api().speakers_poll,
                                     on_result=self._handle_speaker_poll)

    def _publish_speakers_job(self):
        """Worker lane: snapshot the registry (may query CoreAudio) and POST it."""
        snapshot = self.output_registry.snapshot()
        key = (tuple(tuple(sorted(entry.items())) for entry in snapshot["outputs"]),
               snapshot["active_id"])
        if key != self._speakers_published_key:
            self.speakers_rev = (self.speakers_rev + 1) & 0xFFFFFFFF
        result = self._device_api().speakers_publish(self.speakers_rev, snapshot["active_id"],
                                                     snapshot["outputs"])
        if result.ok:
            self._speakers_published_key = key
        return result

    def _speakers_published(self, result):
        if not result.ok:
            # Retry soon, not every poll.
            self.speakers_last_publish = (time.monotonic() - SPEAKER_KEEPALIVE_S
                                          + SPEAKER_RETRY_S)

    def _handle_speaker_poll(self, result):
        if not result.ok or not isinstance(result.data, dict):
            return
        selection = result.data.get("selection")
        if not isinstance(selection, dict) or selection.get("status") != "pending":
            return
        try:
            request_id = int(selection["request_id"])
        except (KeyError, TypeError, ValueError):
            return
        key = (str(result.data.get("boot_id", "")), request_id)
        if key in self.speakers_applied:
            return
        self.speakers_applied.append(key)
        output_id = str(selection.get("output_id") or "")
        self.hero.itemconfigure(self.status, text="VYNL selected a speaker • switching…")
        try:
            future = self.select_output(output_id)
        except Exception as exc:
            self._report_speaker_result(request_id, {"status": "failed", "message": str(exc)})
            return
        future.add_done_callback(
            lambda done, rid=request_id: self.messages.put(("speaker-result", (rid, done))))

    def _speaker_result_ready(self, request_id, future):
        try:
            outcome = future.result()
        except Exception as exc:
            outcome = {"status": "failed", "message": str(exc) or "failed"}
        self._report_speaker_result(request_id, outcome)

    def _report_speaker_result(self, request_id, outcome):
        status = "connected" if outcome.get("status") == "connected" else "failed"
        message = outcome.get("message") or ""
        self.tasks.submit(self._device_api().speakers_result, request_id, status, message)
        self.speakers_dirty = True
        self.hero.itemconfigure(
            self.status, text="Speaker switched from VYNL" if status == "connected"
            else f"Speaker switch failed: {message or 'unknown error'}")

    # ---- settings: latency / S24 ---------------------------------------------
    def cycle_latency_profile(self):
        order = ("low", "balanced", "max")
        current = self.latency_profile if self.latency_profile in order else "balanced"
        self.latency_profile = order[(order.index(current) + 1) % len(order)]
        # §6.1: a profile change resets the jitter buffer (brief silence).
        self.jitter.set_profile(self.latency_profile)
        label = LATENCY_PROFILES[self.latency_profile].label
        self.hero.itemconfigure(self.status, text=f"Latency: {label} • rebuffering")
        self._save_settings()
        self._refresh_settings_labels()

    def toggle_s24(self):
        self.s24_enabled = not self.s24_enabled
        engine = getattr(self, "receiver_engine", None)
        if engine is not None:
            engine.set_options(want_s24=self.s24_enabled)
        self.hero.itemconfigure(
            self.status, text="24-bit audio requested • VYNL starts a new session"
            if self.s24_enabled else "16-bit audio requested")
        self._save_settings()
        self._refresh_settings_labels()

    def toggle_audio_tag(self):
        """Request per-packet audio authentication (contract §3.4; paired only)."""
        self.audio_tag_enabled = not getattr(self, "audio_tag_enabled", False)
        engine = getattr(self, "receiver_engine", None)
        if engine is not None:
            engine.set_options(want_audio_tag=self.audio_tag_enabled)
        if not self.audio_tag_enabled:
            text = "Audio packet authentication off"
        elif self.pairing_record is None:
            text = "Audio packet authentication applies once this Mac is paired"
        else:
            text = "Audio packet authentication requested • VYNL starts a new session"
        self.hero.itemconfigure(self.status, text=text)
        self._save_settings()
        self._refresh_settings_labels()

    # ---- diagnostics -------------------------------------------------------
    def _diagnostics_tick(self, now=None):
        now = time.monotonic() if now is None else now
        if now - self.last_diagnostics_at < DIAGNOSTICS_PERIOD_S:
            return
        self.last_diagnostics_at = now
        self.last_diagnostics = self.output_diagnostics_snapshot(reset_window=True)
        if getattr(self, "settings_page_open", False):
            self._render_diagnostics()

    def diagnostics_text(self):
        diag = self.last_diagnostics or {}
        snap = self.link_snapshot or {}
        jitter = snap.get("jitter") or {}

        def dbfs(value):
            return "—" if value is None or value <= -120 else f"{value:.1f}"

        reduction = abs(diag.get("window_max_gain_reduction_db") or 0.0)
        auth = (f"PAIRED {snap['fingerprint'][:8]}" if snap.get("fingerprint") else "OPEN")
        line1 = (f"IN {dbfs(diag.get('input_peak_dbfs'))} dBFS   "
                 f"OUT {dbfs(diag.get('output_peak_dbfs'))} dBFS   "
                 f"CLIPS {diag.get('out_clip_samples', 0)}   "
                 f"GAIN REDUCTION {reduction:.1f} dB")
        line2 = (f"DRIFT {jitter.get('drift_ppm_est', 0.0):+.0f} ppm   "
                 f"BUFFER {jitter.get('buffer_ms', 0)}/{jitter.get('target_ms', 0)} ms   "
                 f"LOSS {snap.get('loss_10s', 0)} /10 s   "
                 f"{(snap.get('format') or 'S16').upper()}   {auth}")
        return f"{line1}\n{line2}"
