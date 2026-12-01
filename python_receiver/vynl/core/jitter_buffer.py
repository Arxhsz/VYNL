"""Bounded reorder/jitter buffer shared by the GUI and terminal receivers.

v0.14 additions (contract §6):
- latency profiles (``low`` / ``balanced`` / ``max``), ``balanced`` = v0.13 behavior;
- playout through a small frame FIFO so a single frame can be dropped or
  inserted (averaged neighbour) to follow clock drift at <= 10 frames/s,
  driven by an EMA-filtered buffer level with hysteresis;
- the old multi-block trim survives only as a counted safety net (``hard_trims``);
- payloads stay in wire format (S16LE or packed S24LE). ``pop()`` always returns
  exactly 240 frames of the *current session's* format; the output layer reads
  ``fmt`` / ``sample_width`` (or the snapshot) to open the right stream, or
  calls :func:`vynl.core.protocol.s24_to_s16`.
"""
import math
import threading
from array import array
from collections import deque, namedtuple

from .protocol import (BLOCK_MS, FORMAT_NAMES, FORMAT_S16, FRAMES, MASK, PAYLOAD_SIZE,
                       RATE, SAMPLE_WIDTH, SILENCE_BY_FORMAT, distance)

LatencyProfile = namedtuple("LatencyProfile", "id label start_ms max_ms capacity_ms")
LATENCY_PROFILES = {
    "low": LatencyProfile("low", "Low latency", 150, 250, 400),
    "balanced": LatencyProfile("balanced", "Balanced", 300, 450, 650),
    "max": LatencyProfile("max", "Max stability", 450, 600, 900),
}
DEFAULT_PROFILE = "balanced"
SILENCE_RESET_S = 0.75
UNDERFLOW_GROWTH_BLOCKS = 4          # +20 ms
DECAY_AFTER_S = 60.0
SAFETY_MARGIN_BLOCKS = 4

# Drift controller (§6.2)
DRIFT_EMA_ALPHA = 1 / 2000           # tau ~10 s at 200 callbacks/s
DRIFT_SETTLE_S = 10.0
DRIFT_START_MS = 10.0
DRIFT_STOP_MS = 2.5
DRIFT_INTERVAL_S = 0.1               # one frame per 100 ms -> ~208 ppm capacity
DRIFT_FRAME_INDEX = 120
DRIFT_ESTIMATE_WINDOW_S = 120         # sliding window for drift_ppm_est
FADE_IN_FRAMES = 32


def resolve_profile(profile):
    return LATENCY_PROFILES.get(profile or DEFAULT_PROFILE, LATENCY_PROFILES[DEFAULT_PROFILE])


class JitterBuffer:
    """Bounded packet reorder/jitter buffer with concealment and drift control."""

    def __init__(self, latency_ms=None, capacity_ms=None, profile=DEFAULT_PROFILE,
                 drift_correction=True):
        self.lock = threading.Lock()
        self.drift_correction = drift_correction
        self._configure(profile, latency_ms, capacity_ms)
        self.pending = {}
        self.session = None
        self.old_sessions = []
        self.expected = None
        self.highest = None
        self.playing = False
        self.last_received = 0.0
        self._set_format(FORMAT_S16)
        self.fifo = bytearray()
        # counters
        self.packets = 0
        self.concealed = 0
        self.late = 0
        self.reordered = 0
        self.duplicates = 0
        self.resyncs = 0
        self.underflows = 0
        self.callback_misses = 0
        self.trimmed = 0
        self.overruns = 0
        self.drift_corrections = 0      # legacy name: == hard_trims
        self.hard_trims = 0
        self.drift_drops = 0
        self.drift_inserts = 0
        self.session_restarts = 0
        self.format_rejects = 0
        self.invalid = 0
        self.resets = 0
        self.last_good = None
        self.loss_run = 0
        self.last_underflow = 0.0
        self.last_target_change = 0.0
        self._reset_arrival()
        self._reset_drift(0.0)

    # ------------------------------------------------------------ configuration
    def _configure(self, profile, latency_ms, capacity_ms):
        prof = resolve_profile(profile)
        self.profile = prof.id
        start_ms = prof.start_ms if latency_ms is None else latency_ms
        self.base_target = math.ceil(start_ms / BLOCK_MS)
        self.target = self.base_target
        self.max_target = max(math.ceil(prof.max_ms / BLOCK_MS), self.base_target)
        cap_ms = prof.capacity_ms if capacity_ms is None else capacity_ms
        self.capacity = max(math.ceil(cap_ms / BLOCK_MS), self.max_target + 30)

    def set_profile(self, profile, latency_ms=None):
        """Switch latency profile; resets the buffer (brief silence, §6.1)."""
        with self.lock:
            self._configure(profile, latency_ms, None)
            self._flush(now=0.0)
            self.resets += 1

    def _set_format(self, fmt):
        self.fmt = fmt
        self.sample_width = SAMPLE_WIDTH[fmt]
        self.frame_bytes = 2 * self.sample_width
        self.block_bytes = FRAMES * self.frame_bytes
        self.silence = SILENCE_BY_FORMAT[fmt]

    def _reset_arrival(self):
        self.arrival_first_seq = None
        self.arrival_first_time = 0.0
        self.arrival_last_seq = None
        self.arrival_last_time = 0.0
        self.jitter_ms = 0.0
        self.clock_ppm = 0.0

    def _reset_drift(self, now):
        self.level_ema = None
        self.playout_start = now
        self.correcting = 0
        self.last_correction = -math.inf
        self._drift_hist = deque(maxlen=DRIFT_ESTIMATE_WINDOW_S + 1)

    def _flush(self, now):
        self.pending.clear()
        self.fifo.clear()
        self.expected = self.highest = None
        self.playing = False
        self.last_good = None
        self.loss_run = 0
        self.last_received = 0.0
        self._reset_drift(now)

    def reset(self, forget_session=False):
        """Flush buffered audio (peer loss, IP change, sleep/wake, reboot).

        ``forget_session=True`` (device reboot) also retires the current session
        so stale in-flight packets from it are rejected as late.
        """
        with self.lock:
            self._flush(0.0)
            self._reset_arrival()
            if forget_session and self.session is not None:
                self.old_sessions = (self.old_sessions + [self.session])[-8:]
                self.session = None
            self.resets += 1

    def _span(self):
        if self.expected is None or self.highest is None:
            return 0
        return max(0, distance(self.highest, self.expected) + 1)

    # ------------------------------------------------------------ network side
    def push(self, session, seq, payload, now, fmt=FORMAT_S16):
        if len(payload) != PAYLOAD_SIZE.get(fmt, -1):
            self.invalid += 1
            return False
        with self.lock:
            if session != self.session:
                if session in self.old_sessions:
                    self.late += 1
                    return False
                if self.session is not None:
                    self.old_sessions = (self.old_sessions + [self.session])[-8:]
                    self.session_restarts += 1
                self.session = session
                if fmt != self.fmt:
                    self._set_format(fmt)
                self._flush(now)
                self.last_underflow = 0.0
                self._reset_arrival()
            elif fmt != self.fmt:
                # Format may only change together with the session (§1.2).
                self.format_rejects += 1
                return False
            if self.expected is None:
                self.expected = seq
            delta = distance(seq, self.expected)
            if delta < 0:
                self.late += 1
                return False
            if seq in self.pending:
                self.duplicates += 1
                return False
            if delta >= self.capacity:
                # A discontinuity larger than the bounded window is a new playout epoch.
                self.resyncs += 1
                self.overruns += 1
                self.pending.clear()
                self.fifo.clear()
                self.expected = seq
                self.highest = None
                self.playing = False
            if self.highest is not None and distance(seq, self.highest) < 0:
                self.reordered += 1
            elif self.highest is None or distance(seq, self.highest) > 0:
                self.highest = seq
            self.pending[seq] = payload
            self.packets += 1
            self.last_received = now
            if self.arrival_first_seq is None:
                self.arrival_first_seq = self.arrival_last_seq = seq
                self.arrival_first_time = self.arrival_last_time = now
            elif distance(seq, self.arrival_last_seq) > 0:
                advance = distance(seq, self.arrival_last_seq)
                interval = now - self.arrival_last_time
                variation = abs(interval - advance * BLOCK_MS / 1000)
                self.jitter_ms += (variation * 1000 - self.jitter_ms) / 16
                self.arrival_last_seq = seq
                self.arrival_last_time = now
                total_blocks = distance(seq, self.arrival_first_seq)
                elapsed = now - self.arrival_first_time
                if total_blocks >= 1000 and elapsed > 0:
                    measured = total_blocks * BLOCK_MS / 1000
                    self.clock_ppm = (measured / elapsed - 1.0) * 1_000_000
            return True

    # ------------------------------------------------------------ sample helpers
    def _sample(self, data, offset):
        w = self.sample_width
        return int.from_bytes(data[offset:offset + w], "little", signed=True)

    def _conceal(self):
        """Fade from the last sample to zero; avoids a hard-edge click."""
        self.loss_run += 1
        last = self.last_good
        if last is None or self.loss_run > 1 or len(last) != self.block_bytes:
            return self.silence
        w = self.sample_width
        left = self._sample(last, len(last) - 2 * w)
        right = self._sample(last, len(last) - w)
        if not left and not right:
            return self.silence
        if w == 2:
            values = array("h", bytes(self.block_bytes))
            for frame in range(FRAMES):
                remaining = FRAMES - frame - 1
                values[2 * frame] = left * remaining // FRAMES
                values[2 * frame + 1] = right * remaining // FRAMES
            return values.tobytes()
        out = bytearray(self.block_bytes)
        for frame in range(FRAMES):
            remaining = FRAMES - frame - 1
            base = frame * 6
            out[base:base + 3] = (left * remaining // FRAMES).to_bytes(3, "little", signed=True)
            out[base + 3:base + 6] = (right * remaining // FRAMES).to_bytes(3, "little", signed=True)
        return bytes(out)

    def _fade_in(self, payload):
        if not self.loss_run:
            return payload
        self.loss_run = 0
        w = self.sample_width
        if w == 2:
            head = array("h", payload[:FADE_IN_FRAMES * 4])
            for index in range(len(head)):
                head[index] = head[index] * (index // 2) // FADE_IN_FRAMES
            return head.tobytes() + payload[FADE_IN_FRAMES * 4:]
        out = bytearray(payload)
        for index in range(FADE_IN_FRAMES * 2):
            offset = index * 3
            value = self._sample(payload, offset) * (index // 2) // FADE_IN_FRAMES
            out[offset:offset + 3] = value.to_bytes(3, "little", signed=True)
        return bytes(out)

    def _average_frame(self, block, first):
        """Average of frames ``first`` and ``first+1`` as one frame of bytes."""
        w = self.sample_width
        fb = self.frame_bytes
        a = first * fb
        b = a + fb
        left = (self._sample(block, a) + self._sample(block, b)) >> 1
        right = (self._sample(block, a + w) + self._sample(block, b + w)) >> 1
        return left.to_bytes(w, "little", signed=True) + right.to_bytes(w, "little", signed=True)

    def _drop_frame(self, block):
        i = DRIFT_FRAME_INDEX
        fb = self.frame_bytes
        return block[:(i - 1) * fb] + self._average_frame(block, i - 1) + block[(i + 1) * fb:]

    def _insert_frame(self, block):
        i = DRIFT_FRAME_INDEX
        fb = self.frame_bytes
        return block[:(i + 1) * fb] + self._average_frame(block, i) + block[(i + 1) * fb:]

    # ------------------------------------------------------------ playout side
    def _update_level(self, now):
        level_ms = (self._span() * FRAMES + len(self.fifo) // self.frame_bytes) * 1000 / RATE
        if self.level_ema is None:
            self.level_ema = level_ms
        else:
            self.level_ema += (level_ms - self.level_ema) * DRIFT_EMA_ALPHA
        error = self.level_ema - self.target * BLOCK_MS
        if self.correcting == 0:
            if error > DRIFT_START_MS:
                self.correcting = 1
            elif error < -DRIFT_START_MS:
                self.correcting = -1
        elif self.correcting > 0 and error < DRIFT_STOP_MS:
            self.correcting = 0
        elif self.correcting < 0 and error > -DRIFT_STOP_MS:
            self.correcting = 0

    def _next_block(self, now):
        """Next jitter-buffer block (packet or concealment), drift-corrected."""
        span = self._span()
        if span > self.capacity - SAFETY_MARGIN_BLOCKS:
            # Safety net only: persistent drift beyond the controller, or a stall.
            new_expected = (self.highest - self.target - SAFETY_MARGIN_BLOCKS + 1) & MASK
            stale = [seq for seq in self.pending if distance(seq, new_expected) < 0]
            for seq in stale:
                del self.pending[seq]
            self.trimmed += len(stale)
            self.overruns += 1
            self.hard_trims += 1
            self.drift_corrections += 1
            self.expected = new_expected
        result = self.pending.pop(self.expected, None)
        self.expected = (self.expected + 1) & MASK
        if result is None:
            # Packet absent at its playout deadline. Conceal exactly one 5 ms block.
            self.concealed += 1
            if not self.pending or self._span() <= 0:
                self.underflows += 1
                self.last_underflow = now
                if self.target < self.max_target:
                    self.target = min(self.max_target, self.target + UNDERFLOW_GROWTH_BLOCKS)
                    self.last_target_change = now
                self.playing = False
                self.expected = self.highest = None
            return self._conceal()
        faded = self.loss_run > 0
        result = self._fade_in(result)
        self.last_good = result
        if (self.target > self.base_target and self.last_underflow and
                now - self.last_underflow > DECAY_AFTER_S and
                now - self.last_target_change > DECAY_AFTER_S):
            self.target -= 1
            self.last_target_change = now
        if (self.drift_correction and self.correcting and not faded and
                now - self.playout_start >= DRIFT_SETTLE_S and
                now - self.last_correction >= DRIFT_INTERVAL_S):
            self.last_correction = now
            if self.correcting > 0:
                result = self._drop_frame(result)
                self.drift_drops += 1
            else:
                result = self._insert_frame(result)
                self.drift_inserts += 1
        return result

    def pop(self, now):
        # PortAudio callback must never wait on the network thread.
        # push() only holds this lock for dictionary bookkeeping. A bounded
        # 1 ms wait is safer than deliberately inserting a 5 ms dropout when
        # the network thread happens to overlap the callback by microseconds.
        if not self.lock.acquire(timeout=0.001):
            self.callback_misses += 1
            return self._conceal()
        try:
            if self.last_received and now - self.last_received > SILENCE_RESET_S:
                self._flush(now)
                return self.silence

            if not self.playing:
                self.fifo.clear()
                if self._span() < self.target:
                    return self.silence
                # Start at the oldest buffered packet. Do not discard a normal Wi-Fi burst.
                self.playing = True
                self._reset_drift(now)

            if self.drift_correction:
                self._update_level(now)
            need = self.block_bytes
            fifo = self.fifo
            if not fifo:
                block = self._next_block(now)
                if len(block) == need:
                    self._account(now)
                    return block       # fast path: no copy
                fifo += block
            while len(fifo) < need:
                if not self.playing:
                    # Underflow mid-refill: pad the remainder with silence.
                    fifo += self.silence
                    break
                fifo += self._next_block(now)
            out = bytes(fifo[:need])
            del fifo[:need]
            if not self.playing:
                fifo.clear()
            self._account(now)
            return out
        finally:
            self.lock.release()

    def _account(self, now):
        # Once per second record (time, net corrections, filtered level) for the
        # drift estimate: source/sink ppm = (net frames corrected + level growth)
        # over the window. Unlike an EMA of the bang-bang correction rate this
        # does not swing with the controller's on/off duty cycle.
        hist = self._drift_hist
        if self.level_ema is not None and (not hist or now - hist[-1][0] >= 1.0):
            hist.append((now, self.drift_drops - self.drift_inserts, self.level_ema))

    def _drift_ppm(self):
        hist = self._drift_hist
        if len(hist) < 2:
            return 0.0
        (t0, n0, l0), (t1, n1, l1) = hist[0], hist[-1]
        if t1 - t0 < DRIFT_SETTLE_S:
            return 0.0
        frames = (n1 - n0) + (l1 - l0) * RATE / 1000
        return frames / ((t1 - t0) * RATE) * 1_000_000

    # ------------------------------------------------------------ diagnostics
    def snapshot(self):
        with self.lock:
            return {
                "packets": self.packets,
                "concealed": self.concealed,
                "late": self.late,
                "reordered": self.reordered,
                "duplicates": self.duplicates,
                "buffer_ms": self._span() * BLOCK_MS,
                "target_ms": self.target * BLOCK_MS,
                "playing": self.playing,
                "resyncs": self.resyncs,
                "underflows": self.underflows,
                "overruns": self.overruns,
                "callback_misses": self.callback_misses,
                "trimmed": self.trimmed,
                "drift_corrections": self.drift_corrections,
                "session_restarts": self.session_restarts,
                "jitter_ms": self.jitter_ms,
                "clock_ppm": self.clock_ppm,
                # v0.14
                "profile": self.profile,
                "base_target_ms": self.base_target * BLOCK_MS,
                "capacity_ms": self.capacity * BLOCK_MS,
                "format": FORMAT_NAMES[self.fmt],
                "format_id": self.fmt,
                "sample_width": self.sample_width,
                "session": self.session,
                "level_ms": self.level_ema if self.level_ema is not None else 0.0,
                "fifo_frames": len(self.fifo) // self.frame_bytes,
                "drift_drops": self.drift_drops,
                "drift_inserts": self.drift_inserts,
                "drift_ppm_est": self._drift_ppm(),
                "hard_trims": self.hard_trims,
                "format_rejects": self.format_rejects,
                "invalid": self.invalid,
                "resets": self.resets,
            }
