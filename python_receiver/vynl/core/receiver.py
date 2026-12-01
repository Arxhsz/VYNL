"""Shared UDP receiver engine (contract §1, §3) plus GUI and terminal front ends.

:class:`ReceiverEngine` owns the socket loop: discovery HELLOs (v1/v2,
authenticated when paired), ACK validation, peer tracking, audio validation
into the jitter buffer, clock-jump / reboot / IP-change handling and socket
error recovery. The connection state is derived each iteration by
:func:`vynl.core.connection_state.derive_state`.

The GUI uses :class:`NetworkLoopMixin` (thin adapter keeping ``conn_state``,
``peer_ip`` and the ``("conn-state", state)`` message); the terminal receiver
uses :func:`terminal_main`. Both run the same engine.
"""
import argparse
import contextlib
import errno
import logging
import math
import queue
import secrets
import select
import socket
import sys
import threading
import time
import wave
from collections import deque

from .connection_state import ConnectionState, StateInputs, derive_state
from .jitter_buffer import DEFAULT_PROFILE, LATENCY_PROFILES, JitterBuffer
from .protocol import (ACK_OK, ACK_TIMEOUT_S, ACK_UNAUTHORIZED, AUDIO_RECENT_S, BIND_RETRY_S,
                       BLOCK_MS, CAP_AUDIO_TAG, CAP_CONTROL, CAP_S24, CHANNELS, CLOCK_JUMP_S,
                       DEV_AUDIO_TAG, DEV_PAIR_WINDOW_OPEN, DEV_PAIRED, DEV_STREAM_REQUESTED,
                       DEV_STREAMING, DEVICE_UNPAIRED_AFTER_S, FORMAT_NAMES, FORMAT_S16,
                       FRAMES, HELLO_INTERVAL_S, NOT_AUTHORIZED_COUNT, NOT_AUTHORIZED_WINDOW_S,
                       PEER_LOST_S, RATE, STREAM_PORT, V1_FALLBACK_AFTER_S, ZERO_CHALLENGE,
                       encode_hello_v1, encode_hello_v2, is_ack_v1, parse_ack_v2, parse_audio,
                       s16_to_s24, s24_to_s16)

log = logging.getLogger("vynl.receiver")

TERMINAL_DESCRIPTION = ("VYNL LAN receiver (protocol v1/v2). Header fields are big endian; "
                        "PCM is interleaved S16LE or packed S24LE.")
RECV_BATCH = 128
LOOP_PERIOD_S = 0.05
BURST_HELLOS = 3
BURST_INTERVAL_S = 0.1
RESTORE_STALL_S = 3.0
RESTORE_MIN_INTERVAL_S = 10.0
FIRMWARE_TOO_OLD_S = 10.0
# Paired-mode fatals after which HELLOs are paused (contract §2.6): the device
# forgot this Mac (open mode: every HELLO would capture the lease and make it
# stream to a receiver that drops every packet) or is paired with others.
# Pairing again or forgetting the pairing (set_pairing) resumes discovery.
HELLO_HOLD_FATALS = ("not_authorized", "device_unpaired")
_TRANSIENT_RECV_ERRNOS = {errno.ECONNREFUSED, errno.ECONNRESET, errno.EHOSTUNREACH,
                          errno.ENETUNREACH, errno.EINTR}


def _errno_name(exc):
    code = getattr(exc, "errno", None)
    return errno.errorcode.get(code, str(code)) if code else type(exc).__name__


class ReceiverEngine:
    """UDP receiver state machine shared by the GUI and terminal receivers.

    Thread model: :meth:`run` (or :meth:`start`) owns the socket. Every
    other public method is thread-safe. Callbacks run on the engine thread,
    outside the engine lock; keep them short and non-blocking:

    - ``on_state_change(old, new)``: ConnectionState changed.
    - ``on_event(kind, value)``: ``peer_found`` (ip), ``peer_lost`` (ip),
      ``ip_changed`` (ip), ``device_reboot`` (boot_id), ``clock_jump`` (seconds),
      ``ctl_seq`` (int), ``bind_failed`` (errno name), ``bind_ok`` (port),
      ``fatal`` (code), ``hint`` (code or None), ``stream_restore`` (ok bool),
      ``pair_candidate`` (ip of a VYNL that answered but does not accept this
      pairing; the target for "Pair again").
    - ``on_tick()``: once per loop iteration (<= 50 ms).
    """

    def __init__(self, jitter, port=STREAM_PORT, device=None, broadcast="255.255.255.255",
                 pairing=None, force_open=False, want_s24=False, want_audio_tag=False,
                 control=False, on_state_change=None, on_event=None, on_tick=None,
                 pairing_path=None, persist_last_ip=False, auto_restore_stream=True,
                 device_port=STREAM_PORT, stop_event=None, bind_retry_s=BIND_RETRY_S,
                 bind_host="0.0.0.0", clock=time.monotonic, wall_clock=time.time,
                 device_api_factory=None):
        self.jitter = jitter
        self.port = port
        self.device = device
        self.broadcast = broadcast
        self.device_port = device_port
        self.force_open = force_open
        self.want_s24 = want_s24
        self.want_audio_tag = want_audio_tag
        self.control = control
        self.on_state_change = on_state_change
        self.on_event = on_event
        self.on_tick = on_tick
        self.pairing_path = pairing_path
        self.persist_last_ip = persist_last_ip
        self.auto_restore_stream = auto_restore_stream
        self.stop_event = stop_event or threading.Event()
        self.bind_retry_s = bind_retry_s
        self.bind_host = bind_host
        self.clock = clock
        self.wall_clock = wall_clock
        self.device_api_factory = device_api_factory

        self._lock = threading.RLock()
        self._events = []
        self._pending_pairing = None
        self._thread = None
        self.pairing = None if force_open else pairing
        self.sock = None
        self.running = False
        self.state = ConnectionState.DISCONNECTED
        self.token = secrets.randbits(32) or 1
        self.counter = 0
        self.fatal = None
        self.fatal_detail = None
        self.hint = None
        self.candidate_ip = None
        self.next_bind = 0.0
        self.stats = {k: 0 for k in (
            "hello_sent", "hello_v1_sent", "hello_errors", "acks", "acks_v1", "invalid",
            "stale_acks", "bad_tags", "foreign_acks", "unauthorized_acks", "untagged_acks",
            "audio_packets", "audio_invalid", "foreign_audio", "device_reboots", "clock_jumps",
            "ip_changes", "peer_losses", "bind_failures", "socket_errors", "stream_restores")}
        self.last_send_error = None
        self._reset_peer(0.0)
        self.boot_id = 0
        self.ctl_seq = 0
        self.last_mono = None
        self.last_wall = None
        self._rate_window = deque(maxlen=11)

    # ------------------------------------------------------------ public API
    @property
    def paired(self):
        return self.pairing is not None

    @property
    def peer_ip(self):
        peer = self.peer
        return peer[0] if peer else None

    @property
    def hello_hold(self):
        """True while HELLOs are paused after device_unpaired / not_authorized."""
        return self.pairing is not None and self.fatal in HELLO_HOLD_FATALS

    def device_ip_hint(self):
        """Best IP for device HTTP (pairing, forget): the current peer, else a
        VYNL that answered without accepting our pairing, else the last known
        IP from pairing.json, else the configured ``device``."""
        pairing = self.pairing
        return (self.peer_ip or self.candidate_ip or
                (pairing.last_ip if pairing is not None else None) or self.device or None)

    def start(self):
        """Run the engine in a daemon thread; returns the thread."""
        self._thread = threading.Thread(target=self.run, name="vynl-receiver", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self, join_timeout=1.0):
        self.stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(join_timeout)

    def set_pairing(self, record):
        """Use a new PairingRecord (or None = open mode). Applied on the engine thread."""
        with self._lock:
            self._pending_pairing = ("set", record)

    def set_options(self, want_s24=None, want_audio_tag=None):
        """Change requested caps; the device starts a new session on caps change."""
        with self._lock:
            if want_s24 is not None:
                self.want_s24 = bool(want_s24)
            if want_audio_tag is not None:
                self.want_audio_tag = bool(want_audio_tag)

    def caps(self):
        caps = CAP_CONTROL if self.control else 0
        if self.want_s24:
            caps |= CAP_S24
        if self.want_audio_tag and self.pairing is not None:
            caps |= CAP_AUDIO_TAG
        return caps

    def snapshot(self):
        """Thread-safe diagnostics dict (no secrets; fingerprint only)."""
        now = self.clock()
        with self._lock:
            ack_age = now - self.last_valid_ack
            audio_age = now - self.last_audio
            flags = self.dev_flags
            snap = {
                "state": self.state.value,
                "running": self.running,
                "socket_ok": self.sock is not None,
                "fatal": self.fatal,
                "fatal_detail": self.fatal_detail,
                "hint": self.hint,
                "port": self.port,
                "peer_ip": self.peer_ip,
                "candidate_ip": self.candidate_ip,
                "hello_hold": self.hello_hold,
                "ack_age": ack_age if math.isfinite(ack_age) else None,
                "ack_stale": not ack_age <= ACK_TIMEOUT_S,
                "audio_age": audio_age if math.isfinite(audio_age) else None,
                "lease_ok": self.lease_ok,
                "hello_version": self.locked_version,
                "auth": "paired" if self.pairing is not None else "open",
                "fingerprint": self.pairing.fingerprint if self.pairing is not None else None,
                "format": FORMAT_NAMES.get(self.granted_format or FORMAT_S16),
                "audio_tag": self.audio_tag_granted,
                "caps": self.caps(),
                "dev_flags": flags,
                "dev_paired": bool(flags & DEV_PAIRED),
                "dev_stream_requested": self.dev_stream_requested,
                "dev_streaming": bool(flags & DEV_STREAMING),
                "pair_window_open": bool(flags & DEV_PAIR_WINDOW_OPEN),
                "boot_id": f"{self.boot_id:08x}",
                "session": f"{self.ack_session:08x}",
                "ctl_seq": self.ctl_seq,
                "counter": self.counter,
                "last_send_error": self.last_send_error,
                "pps": self._pps(),
                "loss_10s": self._loss_10s(),
            }
            snap.update(self.stats)
        snap["jitter"] = self.jitter.snapshot()
        return snap

    # ------------------------------------------------------------ main loop
    def run(self):
        """Blocking loop until ``stop_event`` is set. Never raises on socket errors."""
        now = self.clock()
        with self._lock:
            self.running = True
            self.last_mono = now
            self.last_wall = self.wall_clock()
            self.discover_since = now
        self._update_state()
        try:
            while not self.stop_event.is_set():
                try:
                    self.poll_once()
                except Exception:  # last-resort guard: keep the network thread alive
                    log.exception("receiver loop error")
                    with self._lock:
                        self.stats["socket_errors"] += 1
                        self._close_socket(self.clock())
                    self.stop_event.wait(0.2)
        finally:
            with self._lock:
                self.running = False
                if self.sock is not None:
                    with contextlib.suppress(OSError):
                        self.sock.close()
                    self.sock = None
            self._update_state()

    def poll_once(self, max_wait=LOOP_PERIOD_S):
        now = self.clock()
        wall = self.wall_clock()
        with self._lock:
            self._apply_pending(now)
            self._tick(now, wall)
            sock = self.sock
            wait = max(0.0, min(max_wait, self.next_hello - now))
        if sock is None:
            self.stop_event.wait(max_wait)
        else:
            try:
                readable, _, _ = select.select([sock], [], [], wait)
            except (OSError, ValueError):
                readable = []
                with self._lock:
                    self.stats["socket_errors"] += 1
                    self._close_socket(self.clock())
            if readable:
                with self._lock:
                    self._drain(sock)
        self._update_state()

    def _drain(self, sock):
        for _ in range(RECV_BATCH):
            try:
                data, addr = sock.recvfrom(2048)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in _TRANSIENT_RECV_ERRNOS:
                    continue  # ICMP feedback from an earlier sendto; harmless
                self.stats["socket_errors"] += 1
                self._close_socket(self.clock())
                break
            self.handle_datagram(data, addr, self.clock())

    def _close_socket(self, now):
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.close()
        self.sock = None
        self.next_bind = now  # rebind immediately; bind_failed + back-off if that fails

    def _try_bind(self, now):
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1048576)
            sock.bind((self.bind_host, self.port))
            sock.setblocking(False)
        except OSError as exc:
            if sock is not None:
                sock.close()
            self.stats["bind_failures"] += 1
            detail = _errno_name(exc)
            if self.fatal != "bind_failed":
                self._emit("bind_failed", detail)
                self._emit("fatal", "bind_failed")
                log.warning("UDP bind on port %d failed (%s); retrying every %.0f s",
                            self.port, detail, self.bind_retry_s)
            self.fatal = "bind_failed"
            self.fatal_detail = detail
            self.next_bind = now + self.bind_retry_s
            return
        self.sock = sock
        if self.fatal == "bind_failed":
            self.fatal = None
            self.fatal_detail = None
        self._emit("bind_ok", self.port)
        self.next_hello = now

    # ------------------------------------------------------------ timers
    def _reset_peer(self, now):
        self.peer = None
        self.last_valid_ack = -math.inf
        self.last_tagged_ack = -math.inf
        self.last_audio = -math.inf
        self.lease_ok = False
        self.dev_flags = 0
        self.dev_stream_requested = None
        self.locked_version = None
        self.granted_format = None
        self.audio_tag_granted = False
        self.ack_session = 0
        self.challenge = ZERO_CHALLENGE
        self.highest_echo = getattr(self, "highest_echo", 0)
        self.discover_since = now
        self.next_hello = now
        self.burst_remaining = 0
        self._alt = False
        self._v1_alt = False
        self._unauth = []
        self._untagged_since = None
        self._stall_since = None
        self._last_restore = -math.inf

    def _apply_pending(self, now):
        if self._pending_pairing is None:
            return
        _, record = self._pending_pairing
        self._pending_pairing = None
        self.pairing = None if self.force_open else record
        if self.fatal in ("not_authorized", "device_unpaired"):
            self.fatal = None
        self.hint = None
        self.jitter.reset()
        self._reset_peer(now)
        log.info("pairing changed: %s", "paired fp=" + record.fingerprint if record else "open mode")

    def _tick(self, now, wall):
        # Sleep/wake or clock jump (§1.2): wall clock keeps running across sleep on
        # macOS while time.monotonic() may not; a big mono gap is a stall/jump too.
        if self.last_mono is not None:
            mono_delta = now - self.last_mono
            wall_delta = wall - self.last_wall
            if mono_delta > CLOCK_JUMP_S or (wall_delta - mono_delta) > CLOCK_JUMP_S:
                self._clock_jump(now, max(mono_delta, wall_delta))
        self.last_mono = now
        self.last_wall = wall

        if self.sock is None and now >= self.next_bind:
            self._try_bind(now)

        if (self.peer is not None and now - self.last_valid_ack > PEER_LOST_S and
                now - self.last_audio > AUDIO_RECENT_S):
            lost = self.peer[0]
            self.jitter.reset()
            self._reset_peer(now)
            self.stats["peer_losses"] += 1
            self._emit("peer_lost", lost)

        if self.pairing is not None and self.peer is None and self.fatal is None:
            hint = "firmware_too_old" if now - self.discover_since > FIRMWARE_TOO_OLD_S else None
            if self.stats["acks"] == 0 and hint != self.hint:
                self._set_hint(hint)

        if self.sock is not None and now >= self.next_hello and not self.hello_hold:
            self._send_hello(now)

        if len(self._rate_window) == 0 or now - self._rate_window[-1][0] >= 1.0:
            self._rate_window.append((now, self.jitter.packets, self.jitter.concealed))

        self._check_stream_restore(now)

    def _clock_jump(self, now, seconds):
        self.jitter.reset()
        self.stats["clock_jumps"] += 1
        # "-inf equivalent": ACK stale (reconnecting) but the peer is kept until
        # PEER_LOST_S after wake, so a quick re-ACK resumes without rediscovery.
        if self.peer is not None:
            self.last_valid_ack = now - ACK_TIMEOUT_S - 0.001
        self.last_audio = -math.inf
        self.burst_remaining = BURST_HELLOS
        self.next_hello = now
        self._rate_window.clear()
        self._emit("clock_jump", round(seconds, 3))
        log.info("clock jump/sleep detected (%.1f s); flushing and re-discovering", seconds)

    def _destination(self, now):
        if self.device:
            return self.device
        if self.peer is None:
            return self.broadcast
        if self.burst_remaining == 0 and now - self.last_valid_ack <= ACK_TIMEOUT_S:
            return self.peer[0]
        self._alt = not self._alt
        return self.peer[0] if self._alt else self.broadcast

    def _hello_version(self, now):
        if self.pairing is not None:
            return 2
        if self.locked_version is not None:
            return self.locked_version
        if self.peer is None and now - self.discover_since >= V1_FALLBACK_AFTER_S:
            self._v1_alt = not self._v1_alt
            return 1 if self._v1_alt else 2
        return 2

    def _send_hello(self, now):
        destination = self._destination(now)
        if self._hello_version(now) == 1:
            packet = encode_hello_v1(self.port, self.token)
            self.stats["hello_v1_sent"] += 1
        else:
            self.counter = (self.counter + 1) & 0xFFFFFFFF
            if self.pairing is not None:
                packet = encode_hello_v2(self.caps(), self.port, self.token, self.counter,
                                         self.pairing.receiver_id, self.challenge,
                                         self.pairing.k_udp)
            else:
                packet = encode_hello_v2(self.caps() & ~CAP_AUDIO_TAG, self.port, self.token,
                                         self.counter)
        try:
            self.sock.sendto(packet, (destination, self.device_port))
            self.stats["hello_sent"] += 1
            self.last_send_error = None
        except OSError as exc:
            # Network down / no route: stay in reconnecting/discovering, keep retrying.
            self.stats["hello_errors"] += 1
            self.last_send_error = _errno_name(exc)
        if self.burst_remaining > 0:
            self.burst_remaining -= 1
        self.next_hello = now + (BURST_INTERVAL_S if self.burst_remaining > 0 else HELLO_INTERVAL_S)

    def _check_stream_restore(self, now):
        """Device wants to stream to us (STREAM_REQUESTED, OK lease) but is not
        sending: after a short grace period nudge it with /api/stream/start."""
        flags = self.dev_flags
        stalled = (self.auto_restore_stream and self.peer is not None and
                   self.locked_version == 2 and self.lease_ok and
                   now - self.last_valid_ack <= ACK_TIMEOUT_S and
                   flags & DEV_STREAM_REQUESTED and not flags & DEV_STREAMING and
                   now - self.last_audio > AUDIO_RECENT_S)
        if not stalled:
            self._stall_since = None
            return
        if self._stall_since is None:
            self._stall_since = now
        elif (now - self._stall_since >= RESTORE_STALL_S and
              now - self._last_restore >= RESTORE_MIN_INTERVAL_S):
            self._last_restore = now
            self.stats["stream_restores"] += 1
            ip = self.peer[0]
            bearer = self.pairing.bearer if self.pairing is not None else None
            threading.Thread(target=self._restore_stream, args=(ip, bearer),
                             name="vynl-stream-restore", daemon=True).start()

    def _restore_stream(self, ip, bearer):
        if self.device_api_factory is not None:
            api = self.device_api_factory(ip, bearer)
        else:
            from ..integrations.device_api import DeviceApi
            api = DeviceApi(ip, bearer)
        result = api.stream_start()
        log.info("stream restore request -> %s", "ok" if result.ok else result.error)
        if self.on_event is not None:
            with contextlib.suppress(Exception):
                self.on_event("stream_restore", result.ok)

    # ------------------------------------------------------------ datagrams
    def handle_datagram(self, data, addr, now):
        size = len(data)
        magic = bytes(data[:4])
        if magic == b"VYHL":
            return  # our own broadcast echoed back
        if size == 12 and magic == b"VYOK":
            self._handle_ack_v1(data, addr, now)
        elif size == 56 and magic == b"VYOK":
            self._handle_ack_v2(data, addr, now)
        elif magic == b"VYNL":
            self._handle_audio(data, addr, now)
        else:
            self.stats["invalid"] += 1

    def _ack_source_ok(self, addr):
        return addr[1] == self.device_port and (not self.device or addr[0] == self.device)

    def _set_peer(self, ip, now):
        self.peer = (ip, self.device_port)
        self._emit("peer_found", ip)

    def _handle_ack_v1(self, data, addr, now):
        if not is_ack_v1(data, self.port, self.token) or not self._ack_source_ok(addr):
            self.stats["invalid"] += 1
            return
        if self.pairing is not None or self.locked_version == 2:
            self.stats["invalid"] += 1  # paired desktops speak v2 only; v2 ACK wins
            return
        if self.peer is None:
            self._set_peer(addr[0], now)
        elif addr[0] != self.peer[0]:
            self.stats["foreign_acks"] += 1
            return
        self.locked_version = 1
        self.last_valid_ack = now
        self.lease_ok = True
        self.dev_flags = 0
        self.dev_stream_requested = None
        self.granted_format = FORMAT_S16
        self.audio_tag_granted = False
        self.stats["acks"] += 1
        self.stats["acks_v1"] += 1

    def _note_unauthorized(self, ip, now):
        self.stats["unauthorized_acks"] += 1
        if self._unauth and self._unauth[-1][1] != ip:
            self._unauth = []
        self._unauth = [(t, i) for t, i in self._unauth if now - t <= NOT_AUTHORIZED_WINDOW_S]
        self._unauth.append((now, ip))
        # A tagged ACK in the same window means another (our) VYNL accepts us:
        # never stop discovery because a second device rejects this Mac.
        if (len(self._unauth) >= NOT_AUTHORIZED_COUNT and self.fatal is None and
                now - self.last_tagged_ack > NOT_AUTHORIZED_WINDOW_S):
            self.fatal = "not_authorized"
            self._emit("fatal", "not_authorized")
            log.info("VYNL at %s does not accept this Mac's pairing; HELLOs paused until "
                     "pairing again or forgetting the pairing", ip)

    def _note_untagged(self, now):
        self.stats["untagged_acks"] += 1
        if self._untagged_since is None or self._untagged_since < self.last_tagged_ack:
            self._untagged_since = now
        elif now - self._untagged_since >= DEVICE_UNPAIRED_AFTER_S and self.fatal is None:
            self.fatal = "device_unpaired"
            self._emit("fatal", "device_unpaired")
            log.info("VYNL no longer has this Mac paired (open mode); HELLOs paused so it "
                     "does not stream to this Mac until pairing again or forgetting the pairing")

    def _note_candidate(self, ip):
        if ip != self.candidate_ip:
            self.candidate_ip = ip
            self._emit("pair_candidate", ip)

    def _set_hint(self, hint):
        if hint != self.hint:
            self.hint = hint
            self._emit("hint", hint)

    def _handle_ack_v2(self, data, addr, now):
        paired = self.pairing is not None
        try:
            ack = parse_ack_v2(data, self.pairing.k_udp if paired else None)
        except ValueError:
            self.stats["invalid"] += 1
            return
        if ack.port != self.port or ack.token != self.token or not self._ack_source_ok(addr):
            self.stats["invalid"] += 1
            return
        ip = addr[0]
        if paired:
            if not ack.tagged:
                if 0 < ack.counter <= self.counter:
                    self._note_candidate(ip)          # "Pair again" target
                if ack.status == ACK_UNAUTHORIZED:
                    self._note_unauthorized(ip, now)  # diagnostic only
                else:
                    self._note_untagged(now)          # device_unpaired detection only
                return
            if not ack.tag_valid:
                self.stats["invalid"] += 1
                self.stats["bad_tags"] += 1
                return
        elif ack.tagged:
            self.stats["invalid"] += 1  # tagged ACK for an unauthenticated HELLO
            return
        if not (self.highest_echo < ack.counter <= self.counter):
            self.stats["invalid"] += 1
            self.stats["stale_acks"] += 1
            return
        rebooted = bool(self.boot_id and ack.boot_id and ack.boot_id != self.boot_id)
        if self.peer is None:
            self._set_peer(ip, now)
            self.candidate_ip = ip
        elif ip != self.peer[0]:
            if paired and (now - self.last_valid_ack > ACK_TIMEOUT_S or rebooted):
                self.peer = (ip, self.device_port)
                self.jitter.reset()
                self.stats["ip_changes"] += 1
                self._emit("ip_changed", ip)
                self._persist_last_ip(ip)
            else:
                self.stats["foreign_acks"] += 1
                return
        self.highest_echo = ack.counter
        if rebooted:
            self.jitter.reset(forget_session=True)
            self.stats["device_reboots"] += 1
            self._emit("device_reboot", f"{ack.boot_id:08x}")
        if ack.boot_id:
            self.boot_id = ack.boot_id
        self.last_valid_ack = now
        self.locked_version = 2
        self.lease_ok = ack.status == ACK_OK
        self.dev_flags = ack.flags
        self.dev_stream_requested = bool(ack.flags & DEV_STREAM_REQUESTED)
        self.ack_session = ack.session
        self.stats["acks"] += 1
        if paired:
            self.last_tagged_ack = now
            self.challenge = ack.challenge
            self._unauth = []
            self._untagged_since = None
            if self.fatal in ("not_authorized", "device_unpaired"):
                self.fatal = None
        if ack.status == ACK_OK:
            self.granted_format = ack.format or FORMAT_S16
            self.audio_tag_granted = paired and bool(ack.flags & DEV_AUDIO_TAG)
        if ack.ctl_seq != self.ctl_seq:
            self.ctl_seq = ack.ctl_seq
            self._emit("ctl_seq", ack.ctl_seq)
        if not paired and ack.status == ACK_UNAUTHORIZED and ack.flags & DEV_PAIRED:
            self._set_hint("pair_required")
        elif ack.status == ACK_OK:
            self._set_hint(None)

    def _handle_audio(self, data, addr, now):
        if self.peer is None or addr[0] != self.peer[0] or addr[1] != self.device_port:
            self.stats["foreign_audio"] += 1
            return
        if self.locked_version is None:
            self.stats["audio_invalid"] += 1
            return
        try:
            packet = parse_audio(data, self.locked_version, self.granted_format,
                                 self.audio_tag_granted,
                                 self.pairing.k_audio if self.pairing is not None else None,
                                 self.token, self.boot_id)
        except ValueError:
            self.stats["invalid"] += 1
            self.stats["audio_invalid"] += 1
            return
        self.last_audio = now
        self.stats["audio_packets"] += 1
        self.jitter.push(packet.session, packet.seq, packet.payload, now, packet.format)

    def _persist_last_ip(self, ip):
        if not (self.persist_last_ip and self.pairing is not None):
            return
        path = self.pairing_path
        self.pairing.last_ip = ip

        def save():
            from .pairing import update_last_ip
            update_last_ip(ip, path)
        threading.Thread(target=save, name="vynl-save-ip", daemon=True).start()

    # ------------------------------------------------------------ state / events
    def _emit(self, kind, value):
        self._events.append((kind, value))

    def state_inputs(self, now=None):
        now = self.clock() if now is None else now
        return StateInputs(
            running=self.running, socket_ok=self.sock is not None, fatal=self.fatal,
            peer=self.peer, ack_age=now - self.last_valid_ack, lease_ok=self.lease_ok,
            dev_stream_requested=self.dev_stream_requested,
            audio_age=now - self.last_audio, jitter_playing=self.jitter.playing)

    def _update_state(self):
        with self._lock:
            old = self.state
            new = derive_state(self.state_inputs())
            self.state = new
            events, self._events = self._events, []
        if new != old and self.on_state_change is not None:
            try:
                self.on_state_change(old, new)
            except Exception:
                log.exception("on_state_change callback failed")
        if self.on_event is not None:
            for kind, value in events:
                try:
                    self.on_event(kind, value)
                except Exception:
                    log.exception("on_event callback failed")
        if self.on_tick is not None:
            try:
                self.on_tick()
            except Exception:
                log.exception("on_tick callback failed")

    def _pps(self):
        window = self._rate_window
        if len(window) < 2:
            return 0.0
        (t0, p0, _), (t1, p1, _) = window[-2], window[-1]
        return (p1 - p0) / (t1 - t0) if t1 > t0 else 0.0

    def _loss_10s(self):
        window = self._rate_window
        if len(window) < 2:
            return 0
        return window[-1][2] - window[0][2]


class NetworkLoopMixin:
    """Thin GUI adapter over :class:`ReceiverEngine`.

    Keeps the attributes the UI already reads: ``self.conn_state`` (updated
    every loop iteration), ``self.peer_ip`` and ``("conn-state", state)`` /
    ``("status", text)`` messages. New UI code should use
    ``self.receiver_engine`` (``snapshot()``, ``set_pairing()``,
    ``set_options()``) and ``("engine-event", (kind, value))`` messages.
    """

    def create_receiver_engine(self):
        from .pairing import default_pairing_path, load_pairing
        path = default_pairing_path()
        engine = ReceiverEngine(
            self.jitter, port=self.port, device=self.device, broadcast=self.broadcast,
            pairing=load_pairing(path), pairing_path=path, persist_last_ip=True,
            control=True, stop_event=self.stop,
            device_port=getattr(self, "device_port", STREAM_PORT),
            want_s24=bool(getattr(self, "s24_enabled", False)),
            want_audio_tag=bool(getattr(self, "audio_tag_enabled", False)),
            device_api_factory=getattr(self, "_engine_device_api", None),
            on_state_change=self._engine_state_changed, on_event=self._engine_event,
            on_tick=self._engine_tick)
        self.receiver_engine = engine
        return engine

    def network_loop(self):
        engine = getattr(self, "receiver_engine", None) or self.create_receiver_engine()
        engine.run()

    def start_network(self):
        """Start the engine on its own daemon thread (joined by ``engine.stop()``)."""
        engine = getattr(self, "receiver_engine", None) or self.create_receiver_engine()
        return engine.start()

    def receiver_snapshot(self):
        engine = getattr(self, "receiver_engine", None)
        if engine is None:
            return {"state": ConnectionState.DISCONNECTED.value, "jitter": self.jitter.snapshot()}
        return engine.snapshot()

    def _engine_state_changed(self, old, new):
        self.conn_state = new
        self.messages.put(("conn-state", new))

    def _engine_tick(self):
        engine = self.receiver_engine
        self.conn_state = engine.state
        self.peer_ip = engine.peer_ip

    def _engine_event(self, kind, value):
        self.messages.put(("engine-event", (kind, value)))
        if kind == "peer_found":
            self.peer_ip = value
            self.messages.put(("status", f"VYNL found at {value} • waiting for stream"))
        elif kind == "peer_lost":
            self.messages.put(("status", "VYNL connection lost — rediscovering…"))
        elif kind == "ip_changed":
            self.peer_ip = value
            self.messages.put(("status", f"VYNL moved to {value}"))
        elif kind == "bind_failed":
            self.messages.put(("status", f"UDP port {self.port} is busy ({value}) — retrying…"))
        elif kind == "fatal" and value == "not_authorized":
            self.messages.put(("status", "VYNL does not accept this Mac • Settings: Pair with VYNL "
                                         "or Forget pairing"))
        elif kind == "fatal" and value == "device_unpaired":
            self.messages.put(("status", "VYNL forgot this Mac • Settings: Pair with VYNL "
                                         "or Forget pairing"))
        elif kind == "hint" and value == "pair_required":
            self.messages.put(("status", "This VYNL is paired. Pair this Mac from VYNL Settings > Pairing."))
        elif kind == "hint" and value == "firmware_too_old":
            self.messages.put(("status", "VYNL firmware too old for pairing — update or forget pairing."))


# ---------------------------------------------------------------- terminal receiver
def _build_parser():
    parser = argparse.ArgumentParser(description=TERMINAL_DESCRIPTION)
    parser.add_argument("--device", help="VYNL IPv4 address; default is broadcast discovery")
    parser.add_argument("--broadcast", default="255.255.255.255", help="LAN broadcast address")
    parser.add_argument("--port", type=int, default=5004, help="receiver UDP port")
    parser.add_argument("--latency-profile", choices=sorted(LATENCY_PROFILES), default=DEFAULT_PROFILE,
                        help="jitter-buffer profile (default balanced = 300 ms)")
    parser.add_argument("--latency-ms", type=int, default=None, metavar="80..600",
                        help="override the profile's start target")
    parser.add_argument("--output-device", help="sounddevice output name or index")
    parser.add_argument("--list-devices", action="store_true")
    parser.add_argument("--no-playback", action="store_true", help="exercise paced jitter buffer without speakers")
    parser.add_argument("--record", help="write playout PCM to a WAV (16- or 24-bit)")
    parser.add_argument("--seconds", type=float, default=0, help="exit after this duration (0 = continuous)")
    parser.add_argument("--s24", action="store_true", help="request 24-bit audio (format 2)")
    parser.add_argument("--audio-tag", action="store_true", help="request per-packet audio tags (paired only)")
    parser.add_argument("--pairing", metavar="PATH", help="pairing.json path (default: app support dir)")
    parser.add_argument("--open", action="store_true", help="force open mode (ignore pairing.json)")
    parser.add_argument("--pair", action="store_true", help="pair with VYNL (open Settings > Pairing on the device)")
    parser.add_argument("--forget-pairing", action="store_true", help="forget the stored pairing and exit")
    return parser


def _discover_device(args, timeout=10.0):
    """Broadcast discovery in open mode; returns the device IP or None."""
    jitter = JitterBuffer()
    engine = ReceiverEngine(jitter, port=args.port, device=args.device, broadcast=args.broadcast,
                            force_open=True, auto_restore_stream=False)
    engine.start()
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if engine.peer_ip:
                return engine.peer_ip
            snap = engine.snapshot()
            if snap["fatal"] == "bind_failed":
                print(f"UDP port {args.port} is busy ({snap['fatal_detail']}).", flush=True)
            engine.stop_event.wait(0.2)
    finally:
        engine.stop()
    return None


def _terminal_pair(args, path):
    from .pairing import start_pairing
    ip = args.device
    if not ip:
        print("Searching for VYNL…", flush=True)
        ip = _discover_device(args)
        if not ip:
            print("No VYNL found. Use --device IP.", file=sys.stderr)
            return 1
    print(f"Pairing with VYNL at {ip}. On VYNL open Settings > Pairing > Pair Receiver.", flush=True)
    session = start_pairing(ip, path=path)
    if session.step != "enter_code":
        print(f"Pairing failed: {session.message}", file=sys.stderr)
        return 1
    try:
        code = input("Code shown on VYNL (6 digits): ")
    except (EOFError, KeyboardInterrupt):
        session.cancel()
        print("\nPairing cancelled.")
        return 1
    result = session.confirm(code, on_awaiting_button=lambda r: print(r.message, flush=True))
    if not result.ok:
        print(f"Pairing failed: {result.message}", file=sys.stderr)
        return 1
    print(f"Paired. Fingerprint {result.fingerprint}", flush=True)
    return 0


def _terminal_forget(args, path):
    from ..integrations.device_api import DeviceApi
    from .pairing import forget_pairing, load_pairing
    record = load_pairing(path)
    api = None
    if record is not None and (args.device or record.last_ip):
        api = DeviceApi(args.device or record.last_ip, record.bearer)
    removed, device_result = forget_pairing(path, api)
    if device_result is not None:
        print("Device record removed." if device_result.ok
              else f"Device did not confirm ({device_result.error}); use Forget All on VYNL if needed.")
    print("Local pairing removed." if removed else "No local pairing stored.")
    return 0


def terminal_main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535 or args.seconds < 0:
        parser.error("port must be 1024..65535 and seconds must be nonnegative")
    if args.latency_ms is not None and not 80 <= args.latency_ms <= 600:
        parser.error("--latency-ms must be 80..600")
    for address in (args.device, args.broadcast):
        if address:
            try:
                socket.inet_pton(socket.AF_INET, address)
            except OSError:
                parser.error("--device and --broadcast must be IPv4 addresses")

    from ..log_config import configure_logging
    configure_logging()
    from .pairing import default_pairing_path, load_pairing
    pairing_path = args.pairing or default_pairing_path()
    if args.forget_pairing:
        return _terminal_forget(args, pairing_path)
    if args.pair:
        return _terminal_pair(args, pairing_path)

    sd = None
    if not args.no_playback or args.list_devices:
        try:
            import sounddevice as sd
        except ImportError:
            parser.error("Install dependencies: python -m pip install -r requirements.txt")
    if args.list_devices:
        print(sd.query_devices())
        return 0
    if sys.byteorder != "little":
        parser.error("PCM playback currently requires a little-endian host")

    pairing = None if args.open else load_pairing(pairing_path)
    jitter = JitterBuffer(args.latency_ms, profile=args.latency_profile)
    out_width = 3 if args.s24 else 2
    recording = queue.Queue(maxsize=400)  # 2 seconds; disk I/O never runs in callback.
    output_status = 0
    record_drops = 0

    def render():
        nonlocal record_drops
        pcm = jitter.pop(time.monotonic())
        # The device may decline S24 (or a session may change format): convert
        # to the output stream's sample width.
        if out_width == 2 and len(pcm) != FRAMES * CHANNELS * 2:
            pcm = s24_to_s16(pcm)
        elif out_width == 3 and len(pcm) != FRAMES * CHANNELS * 3:
            pcm = s16_to_s24(pcm)
        if args.record:
            try:
                recording.put_nowait(pcm)
            except queue.Full:
                record_drops += 1
        return pcm

    def callback(outdata, frames, timing, status):
        nonlocal output_status
        if status:
            output_status += 1
        if frames != FRAMES:
            outdata[:] = bytes(len(outdata))
            output_status += 1
            return
        outdata[:] = render()

    stop = threading.Event()
    engine = ReceiverEngine(jitter, port=args.port, device=args.device, broadcast=args.broadcast,
                            pairing=pairing, force_open=args.open, want_s24=args.s24,
                            want_audio_tag=args.audio_tag, pairing_path=pairing_path,
                            persist_last_ip=False, stop_event=stop)
    found = []
    engine.on_event = lambda kind, value: found.append((kind, value))

    with contextlib.ExitStack() as stack:
        wav = None
        if args.record:
            wav = stack.enter_context(wave.open(args.record, "wb"))
            wav.setparams((CHANNELS, out_width, RATE, 0, "NONE", "not compressed"))

        if not args.no_playback:
            device = args.output_device
            if device and device.isdecimal():
                device = int(device)
            stream = stack.enter_context(sd.RawOutputStream(
                samplerate=RATE, channels=CHANNELS, dtype="int24" if args.s24 else "int16",
                blocksize=FRAMES, latency="high", device=device, callback=callback))
            print(f"Output: {sd.query_devices(stream.device)['name']}; host latency {stream.latency * 1000:.1f} ms")

        auth = f"paired fp={pairing.fingerprint}" if pairing else "open"
        print(f"VYNL receiver | UDP {args.port} | 48 kHz / stereo / {'S24LE' if args.s24 else 'S16LE'} | "
              f"profile {jitter.profile} | jitter target {jitter.base_target * BLOCK_MS} ms | {auth}", flush=True)
        print("Select Stream > Start Stream on VYNL. Ctrl-C stops receiver.", flush=True)
        engine.start()
        stack.callback(engine.stop)
        start = next_play = time.monotonic()
        next_report = start + 0.25  # first line after the engine has bound and ticked
        try:
            while not args.seconds or time.monotonic() - start < args.seconds:
                now = time.monotonic()
                if args.no_playback and now >= next_play:
                    render()
                    next_play += BLOCK_MS / 1000
                    if now - next_play > 0.25:
                        next_play = now + BLOCK_MS / 1000

                if wav:
                    # Disk writes happen in the main thread, never in PortAudio's callback.
                    for _ in range(128):
                        try:
                            wav.writeframesraw(recording.get_nowait())
                        except queue.Empty:
                            break

                while found:
                    kind, value = found.pop(0)
                    if kind == "peer_found":
                        print(f"Device: {value} — receiver found", flush=True)
                    elif kind == "fatal" and value in HELLO_HOLD_FATALS:
                        what = ("forgot this Mac" if value == "device_unpaired"
                                else "does not accept this Mac's pairing")
                        print(f"VYNL {what}; discovery paused. Run with --pair to pair again, "
                              "or --forget-pairing (then restart) to use open mode.", flush=True)
                    elif kind in ("peer_lost", "ip_changed", "device_reboot", "clock_jump",
                                  "bind_failed", "fatal", "hint"):
                        print(f"Event: {kind} {value}", flush=True)

                if now >= next_report:
                    snap = engine.snapshot()
                    stats = snap["jitter"]
                    ack_age = snap["ack_age"]
                    print(
                        f"State={snap['state']} Packets={stats['packets']} Lost={stats['concealed']} "
                        f"Late={stats['late']} Reordered={stats['reordered']} "
                        f"Duplicate={stats['duplicates']} "
                        f"Buffer={stats['buffer_ms']}ms Target={stats['target_ms']}ms "
                        f"Jitter={stats['jitter_ms']:.1f}ms Clock={stats['clock_ppm']:+.0f}ppm "
                        f"Drift={stats['drift_ppm_est']:+.0f}ppm DriftDrop={stats['drift_drops']} "
                        f"DriftInsert={stats['drift_inserts']} HardTrim={stats['hard_trims']} "
                        f"Audio={'playing' if stats['playing'] else 'waiting'} Resync={stats['resyncs']} "
                        f"Trimmed={stats['trimmed']} Underflow={stats['underflows']} "
                        f"Overrun={stats['overruns']} DriftCorrection={stats['drift_corrections']} "
                        f"SessionRestart={stats['session_restarts']} "
                        f"CallbackMiss={stats['callback_misses']} "
                        f"OutputStatus={output_status} ACK={snap['acks']} "
                        f"ACKAge={ack_age * 1000 if ack_age is not None else 0:.0f}ms "
                        f"Ver={snap['hello_version'] or '-'} Fmt={stats['format']} Auth={snap['auth']} "
                        f"Invalid={snap['invalid']} HelloErrors={snap['hello_errors']} "
                        f"RecordDrops={record_drops}"
                        + (f" Fatal={snap['fatal']}" if snap["fatal"] else ""),
                        flush=True,
                    )
                    next_report = now + 1
                timeout = (max(0.0, min(0.02, next_play - time.monotonic()))
                           if args.no_playback else 0.02)
                stop.wait(timeout)
        finally:
            stop.set()
    return 0
