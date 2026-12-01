"""PortAudio callback path: output gain/clip guard, censorship muting, level tracking.

Callback budget: one 5 ms block (240 frames). The callback never takes a lock
another thread can hold for long: the Cast feed is a lock-free deque append,
recognition uses a non-blocking try-acquire, and diagnostics are plain counter
updates read (racily, which is fine for statistics) by the UI.

Gain policy (contract §7.1): steps -6/-3/0/+3/+6 dB. At 0 dB and below the
signal is passed through (0 dB) or attenuated with ``audioop.mul`` - no limiter,
since nothing can exceed full scale. Above 0 dB the pre-existing block-peak
guard engages only when ``peak * gain`` would exceed ``OUTPUT_CEILING``: the
gain for that block drops instantly to the safe value (no overshoot, because
the guard sees the whole block before scaling it) and recovers with a ~1 s
release. It never raises gain above the user's setting and adds no
compression or normalisation below the ceiling. Engagements, gain reduction,
peaks and full-scale samples are counted for the diagnostics panel.

24-bit payloads (contract §3.6, format 2): blocks of 1440 bytes are converted
to S16 at the top of the callback with round-half-away-from-zero ``>> 8``
and saturation (mirroring firmware ``pcm16Unity``), and the PortAudio stream stays
``int16``. Chosen over reopening the stream as ``int24`` because it never
reopens PortAudio on a format change (no click/race at session changes), keeps
gain, censorship, Cast MP3, recognition and silence detection on one tested
sample format, and the S16 quantisation floor (-96 dBFS) is far below vinyl
surface noise. The 24-bit link still benefits from the firmware's 24-bit gain
staging and headroom.
"""
import array
import math
import threading
import time
import warnings

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    import audioop

from .protocol import CHANNELS, FRAMES, RATE

OUTPUT_CEILING = 32000
FULL_SCALE_16 = 32767
AUDIO_ACTIVE_RMS = 96
AUDIO_SILENCE_SECONDS = 10.0
LIMITER_RELEASE = .005          # per 5 ms callback: ~1 s time constant
S16_BLOCK_BYTES = FRAMES * CHANNELS * 2
S24_BLOCK_BYTES = FRAMES * CHANNELS * 3
_S16_SILENCE = bytes(S16_BLOCK_BYTES)
_S24_ROUND_LIMIT = 0x7FFF80     # s24 values >= this round to +32768 -> saturate
DBFS_FLOOR = -120.0


def s24_to_s16(pcm):
    """Packed S24LE -> S16LE, round half away from zero, with saturation.

    Matches firmware ``pcm16Unity``: ``(s + 128) >> 8`` except that negative
    exact halves (low byte 0x80) round toward -inf, e.g. -128 -> -1.
    """
    if audioop.max(pcm, 3) < _S24_ROUND_LIMIT:
        widened = audioop.lin2lin(pcm, 3, 4)            # s << 8 in 32 bits
        rounded = audioop.bias(widened, 4, 128 << 8)    # cannot overflow here
        out = audioop.lin2lin(rounded, 4, 2)            # floor((s + 128) / 256)
        low = pcm[0::3]
        index = low.find(0x80)
        if index < 0:
            return out
        # Negative exact halves rounded up above; move them away from zero.
        fixed = array.array("h", out)
        while index >= 0:
            if pcm[index * 3 + 2] & 0x80:
                fixed[index] -= 1
            index = low.find(0x80, index + 1)
        return fixed.tobytes()
    # Rare: near positive full scale. Exact per-sample path.
    out = array.array("h", bytes(len(pcm) // 3 * 2))
    for index in range(len(out)):
        offset = index * 3
        value = pcm[offset] | (pcm[offset + 1] << 8) | (pcm[offset + 2] << 16)
        if value & 0x800000:
            value -= 0x1000000
        value = (value + 128) // 256 if value >= 0 else -((-value + 128) // 256)
        out[index] = 32767 if value > 32767 else (-32768 if value < -32768 else value)
    return out.tobytes()


# Names CoreAudio gives this Mac's own outputs (built-in speakers, or the
# built-in headphone jack, which replaces the speakers while plugged in).
LOCAL_OUTPUT_SPEAKER_HINTS = ("macbook", "imac", "mac mini", "mac studio", "mac pro",
                              "built-in output", "built-in speaker", "internal speakers")
LOCAL_OUTPUT_OTHER_HINTS = ("external headphones", "built-in headphones", "headphones")
_LOCK_INIT = threading.Lock()


def find_local_output_device(sd):
    """``(index, name)`` of this Mac's built-in output, or None if not found."""
    try:
        devices = list(sd.query_devices())
    except Exception:
        return None
    best = None
    for index, device in enumerate(devices):
        try:
            name = str(device["name"])
            channels = int(device.get("max_output_channels", 0))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if channels < 1:
            continue
        lowered = name.casefold()
        if "airplay" in lowered:
            continue
        if any(hint in lowered for hint in LOCAL_OUTPUT_SPEAKER_HINTS):
            rank = 0
        elif any(hint in lowered for hint in LOCAL_OUTPUT_OTHER_HINTS):
            rank = 1
        else:
            continue
        if best is None or rank < best[0]:
            best = (rank, index, name)
    return (best[1], best[2]) if best else None


def _default_output_name(sd):
    try:
        device = sd.query_devices(kind="output")
        return device.get("name") if isinstance(device, dict) else device["name"]
    except Exception:
        return None


def _stream_device_name(sd, stream):
    try:
        return str(sd.query_devices(stream.device)["name"])
    except Exception:
        return None


def _dbfs(peak):
    return DBFS_FLOOR if peak <= 0 else max(DBFS_FLOOR, 20 * math.log10(peak / 32768))


class AudioEngineMixin:
    """VynlGui audio callback helpers; operate on the GUI's playback state."""

    # Class-level defaults so partially constructed objects (tests,
    # ``VynlGui.__new__``) work; the callback rebinds them per instance.
    output_gain = 1.0
    limiter_gain = 1.0
    local_output_muted = False
    out_clip_samples = 0          # post-gain samples at 16-bit full scale (cumulative)
    limiter_engagements = 0       # transitions into gain reduction (cumulative)
    limiter_blocks = 0            # callbacks with gain reduction active (cumulative)
    s24_blocks = 0                # 24-bit blocks converted (cumulative)
    callback_count = 0
    _limiter_active = False
    _win_in_peak = 0
    _win_out_peak = 0
    _win_clip_samples = 0
    _win_min_gain = None
    _diag_last_snapshot = None
    _stream_lock = None
    output_device = None          # PortAudio device index; None = OS default output

    # ---- PortAudio callback -------------------------------------------
    def callback(self, outdata, frames, timing, status):
        if frames != FRAMES:
            outdata[:] = bytes(len(outdata))
            return
        now = time.monotonic()
        pcm = self.jitter.pop(now)
        if len(pcm) == S24_BLOCK_BYTES:
            pcm = s24_to_s16(pcm)
            self.s24_blocks += 1
        output_pcm = self._apply_output_gain(pcm)
        output_pcm = self._apply_censorship(output_pcm, now)
        # Mac and Cast get the identical post-gain, post-censorship block;
        # recognition below keeps the untouched ``pcm``.
        outdata[:] = _S16_SILENCE if self.local_output_muted else output_pcm
        self.pcm_stream.publish(output_pcm)
        self._track_signal_level(pcm, now)
        self.callback_count += 1
        # Recognition is best-effort and must never delay PortAudio. If its
        # worker is copying the window, skip this 5 ms recognition-only block.
        if self.samples_lock.acquire(blocking=False):
            try:
                self.samples.append(pcm)
                self.sample_blocks += 1
            finally:
                self.samples_lock.release()

    def _new_output_stream(self):
        import sounddevice as sd
        return sd.RawOutputStream(samplerate=RATE, channels=CHANNELS, dtype="int16",
                                  blocksize=FRAMES, latency="high", callback=self.callback,
                                  device=self.output_device)

    def _output_lock(self):
        with _LOCK_INIT:
            if self._stream_lock is None:
                self._stream_lock = threading.Lock()
        return self._stream_lock

    def _reopen_locked(self, sd, refresh_devices, local):
        old_stream = getattr(self, "stream", None)
        if old_stream is not None:
            try:
                old_stream.stop()
            finally:
                old_stream.close()
        if refresh_devices:
            try:
                sd._terminate()
                sd._initialize()
            except Exception:
                pass
        # Device indices change on re-initialisation: resolve after the refresh.
        found = find_local_output_device(sd) if local else None
        self.output_device = found[0] if found else None
        self.stream = self._new_output_stream()
        self.stream.start()
        if found:
            return found[1]
        return _default_output_name(sd) or "system output"

    def reopen_output_stream(self, refresh_devices=True):
        """Reopen PortAudio on the current OS default output; returns its name.

        PortAudio snapshots the device list (and the default device) at
        initialisation, so picking up a route changed in macOS Sound settings
        (e.g. AirPlay) requires re-initialising it. Safe from any non-callback
        thread; serialised so two switches cannot interleave. This is the
        ``system`` output (contract §4.2): "whatever macOS currently uses".
        """
        import sounddevice as sd
        with self._output_lock():
            return self._reopen_locked(sd, refresh_devices, local=False)

    def open_local_output(self):
        """Play on this Mac's own output (``local``, "This Mac"); returns its name.

        ``local`` is the built-in speakers (or the built-in headphone jack when
        something is plugged in), independent of an AirPlay/other route chosen
        as the macOS default. The stream is reopened only when it is not
        already playing on that device. Without a recognisable built-in device
        (e.g. a desktop Mac with only external outputs) it falls back to the
        current default output. Runs on a worker thread.
        """
        import sounddevice as sd
        with self._output_lock():
            found = find_local_output_device(sd)
            stream = getattr(self, "stream", None)
            if found and stream is not None and _stream_device_name(sd, stream) == found[1]:
                self.output_device = found[0]
                return found[1]
            return self._reopen_locked(sd, True, local=True)

    def _mac_output_pcm(self, pcm):
        """Mute only the Mac sink while preserving the Cast encoder feed."""
        if not self.local_output_muted:
            return pcm
        return _S16_SILENCE if len(pcm) == S16_BLOCK_BYTES else bytes(len(pcm))

    # ---- censorship ----------------------------------------------------
    def _apply_censorship(self, pcm, now):
        """Mute only scheduled word windows; recognition continues on raw PCM."""
        if (not self.censor_mode or not self.censor_intervals or
                self.match_started_at is None or self.audio_paused_at is not None):
            return pcm
        block_start = self._playout_track_position(now)
        block_end = block_start + FRAMES / RATE
        fade = .018
        relevant = [(start, end) for start, end in self.censor_intervals
                    if start - fade <= block_end and end + fade >= block_start]
        if not relevant:
            return pcm
        for start, end in relevant:
            if start <= block_start and block_end <= end:
                return _S16_SILENCE if len(pcm) == S16_BLOCK_BYTES else bytes(len(pcm))
        samples = array.array("h")
        samples.frombytes(pcm)
        for frame in range(FRAMES):
            position = block_start + frame / RATE
            gain = 1.0
            for start, end in relevant:
                if start <= position <= end:
                    gain = 0.0
                    break
                if start - fade < position < start:
                    gain = min(gain, (start - position) / fade)
                elif end < position < end + fade:
                    gain = min(gain, (position - end) / fade)
            if gain < 1.0:
                offset = frame * CHANNELS
                samples[offset] = round(samples[offset] * gain)
                samples[offset + 1] = round(samples[offset + 1] * gain)
        return samples.tobytes()

    # ---- level tracking ------------------------------------------------
    def _track_signal_level(self, pcm, now=None):
        """Detect sustained digital silence without reacting to musical pauses."""
        now = time.monotonic() if now is None else now
        rms = audioop.rms(pcm, 2)
        self.last_audio_rms = rms
        if rms >= AUDIO_ACTIVE_RMS:
            self.last_audio_signal = now
            if not self.capture_has_audio:
                self.capture_has_audio = True
                self.messages.put(("audio-active", now))
        elif (self.capture_has_audio and self.last_audio_signal and
              now - self.last_audio_signal >= AUDIO_SILENCE_SECONDS):
            self.capture_has_audio = False
            self.messages.put(("audio-silence", now))

    # ---- gain / clip guard ---------------------------------------------
    def set_output_gain_db(self, gain_db):
        """Apply a validated desktop gain step (see settings.GAIN_STEPS_DB)."""
        from ..settings import normalize_gain_db
        value = normalize_gain_db(gain_db)
        if value is None:
            raise ValueError(f"unsupported output gain {gain_db!r}")
        self.output_gain_db = value
        self.output_gain = 10 ** (value / 20)
        self.limiter_gain = min(self.limiter_gain, self.output_gain)
        return value

    def _apply_output_gain(self, pcm):
        """Apply output gain; above 0 dB guard the block peak against clipping."""
        target = self.output_gain
        peak = audioop.max(pcm, 2)
        if peak > self._win_in_peak:
            self._win_in_peak = peak
        if target <= 1.0:
            # 0 dB and below: no limiter, cannot exceed full scale.
            self.limiter_gain = target
            if self._limiter_active:
                self._limiter_active = False
            if target > .9999:
                out_peak, out = peak, pcm
            else:
                out_peak, out = int(peak * target), audioop.mul(pcm, 2, target)
        else:
            safe_gain = target if peak * target <= OUTPUT_CEILING else OUTPUT_CEILING / peak
            gain = self.limiter_gain
            if safe_gain < gain:
                gain = safe_gain                      # instant: no overshoot
            else:
                gain += (safe_gain - gain) * LIMITER_RELEASE
            self.limiter_gain = gain
            reducing = gain < target * .999
            if reducing:
                self.limiter_blocks += 1
                if not self._limiter_active:
                    self.limiter_engagements += 1
                if self._win_min_gain is None or gain / target < self._win_min_gain:
                    self._win_min_gain = gain / target
            self._limiter_active = reducing
            out_peak = int(peak * gain)
            out = pcm if abs(gain - 1.0) < .001 else audioop.mul(pcm, 2, gain)
        if out_peak > self._win_out_peak:
            self._win_out_peak = out_peak
        if out_peak >= FULL_SCALE_16:
            self._count_full_scale(out)
        return out

    def _count_full_scale(self, pcm):
        """Rare path: only blocks whose peak reaches 16-bit full scale."""
        samples = array.array("h")
        samples.frombytes(pcm)
        clipped = sum(1 for value in samples if value >= FULL_SCALE_16 or value <= -32768)
        self.out_clip_samples += clipped
        self._win_clip_samples += clipped

    def output_diagnostics_snapshot(self, reset_window=True):
        """Counters for the diagnostics panel / terminal ``OutClip=`` ``Limiter=``.

        Cumulative fields never reset; ``window_*`` fields cover the time since
        the previous snapshot (poll it once per second for the contract's 1 s
        window). Safe to call from the Tk thread.
        """
        now = time.monotonic()
        last = self._diag_last_snapshot
        in_peak, out_peak = self._win_in_peak, self._win_out_peak
        clip_window, min_gain = self._win_clip_samples, self._win_min_gain
        if reset_window:
            self._win_in_peak = 0
            self._win_out_peak = 0
            self._win_clip_samples = 0
            self._win_min_gain = None
            self._diag_last_snapshot = now
        target = self.output_gain
        current_reduction = 0.0
        if target > 1.0 and self.limiter_gain < target:
            current_reduction = 20 * math.log10(self.limiter_gain / target)
        return {
            "output_gain_db": round(20 * math.log10(target), 2) if target > 0 else DBFS_FLOOR,
            "limiter_enabled": target > 1.0,
            "limiter_active": self._limiter_active,
            "gain_reduction_db": round(current_reduction, 2),
            "window_max_gain_reduction_db": round(20 * math.log10(min_gain), 2) if min_gain else 0.0,
            "window_seconds": round(now - last, 3) if last is not None else None,
            "input_peak": in_peak,
            "input_peak_dbfs": round(_dbfs(in_peak), 1),
            "output_peak": out_peak,
            "output_peak_dbfs": round(_dbfs(out_peak), 1),
            "out_clip_samples": self.out_clip_samples,
            "window_clip_samples": clip_window,
            "limiter_engagements": self.limiter_engagements,
            "limiter_blocks": self.limiter_blocks,
            "s24_blocks": self.s24_blocks,
            "callbacks": self.callback_count,
            "local_output_muted": bool(self.local_output_muted),
        }
