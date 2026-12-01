# VYNL desktop receivers

Two front ends share one engine (`vynl.core.receiver.ReceiverEngine`):

| Entry point | Use | Dependencies |
|---|---|---|
| `vynl_now_playing.py` | Mac/Windows GUI: playback, recognition, lyrics, AirPlay route, Google Cast, OLED speaker sync, pairing | `requirements-now-playing.txt` (Python 3.11 recommended) |
| `vynl_receiver.py` | Terminal receiver for bench tests and WAV capture | `requirements.txt` (`sounddevice` only) |

Run only one receiver per machine at a time (both bind UDP 5004). The device
serves one receiver lease at a time. Allow local-network access and inbound UDP
on the receiver port when macOS/Windows asks; no client isolation on the Wi-Fi.

Architecture, thread model and module map: [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md).
Protocol: [docs/PROTOCOL.md](../docs/PROTOCOL.md). Problems: [docs/TROUBLESHOOTING.md](../docs/TROUBLESHOOTING.md).

## Terminal receiver (`vynl_receiver.py`)

```sh
cd VYNL/python_receiver
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
python vynl_receiver.py
```

| Option | Meaning |
|---|---|
| `--device IP` | Skip broadcast discovery (use the address in OLED Settings > Network) |
| `--broadcast ADDR` | Broadcast address (default 255.255.255.255) |
| `--port N` | Receiver UDP port, 1024..65535 (default 5004) |
| `--latency-profile {low,balanced,max}` | 150 / 300 / 450 ms start target (default balanced) |
| `--latency-ms 80..600` | Override the profile's start target |
| `--output-device NAME/INDEX`, `--list-devices` | Choose / list PortAudio outputs |
| `--no-playback`, `--seconds N` | Exercise the jitter buffer without audio; stop after N s |
| `--record FILE.wav` | Write the actual playout (16-bit, or 24-bit with `--s24`) |
| `--s24` | Request 24-bit audio (played as `int24`) |
| `--audio-tag` | Request per-packet audio tags (paired only) |
| `--pair` | Pair with VYNL (open Settings > Pairing > Pair Receiver on the device first) |
| `--forget-pairing` | Remove the stored pairing (and this receiver's record on the device if reachable) |
| `--pairing PATH` | Use another `pairing.json` |
| `--open` | Ignore `pairing.json` (open mode) |

Once per second it prints one status line: `State=` (connection state),
`Packets`, `Lost` (concealed), `Late`, `Reordered`, `Duplicate`, `Buffer`/`Target`,
`Jitter`, `Clock`/`Drift` ppm, `DriftDrop`/`DriftInsert`, `HardTrim` (should stay
0), `Underflow`, `Overrun`, `SessionRestart`, `CallbackMiss`, `OutputStatus`,
`ACK`/`ACKAge`, `Ver`, `Fmt`, `Auth` (`paired fp=…` or `open`), `Invalid`,
`RecordDrops`, and `Fatal=` when in error. Events (`peer_found`, `ip_changed`,
`device_reboot`, `clock_jump`, `hint`) are printed as they happen. Ctrl-C stops the
receiver; the device keeps capturing and resumes the requested stream when a
receiver returns.

## Mac app (`vynl_now_playing.py`)

```sh
cd VYNL/python_receiver
python3.11 -m venv .venv-now-playing && source .venv-now-playing/bin/activate
python -m pip install -r requirements-now-playing.txt
python vynl_now_playing.py            # --device IP, --port N, --demo
```

Python 3.11 is the validated interpreter (ShazamIO's native module crashed under
3.14). Packaged build: `../macos_app/build_macos.sh` → `macos_app/dist/VYNL.app`
(ad-hoc signed, not notarized; logs to `~/Library/Logs/VYNL/vynl.log`).

Hover or click the VYNL record (top right) for Now Playing, Speakers, Identify,
Lyrics and Settings. Keys: `S` Speakers, `L` Lyrics, `M` menu, `G` cycle output
gain, `F` follow live lyrics, arrows/Page Up/Down scroll lyrics, `Esc` close,
`Return` connect the selected Cast device, `R` refresh Cast discovery, `X` stop
Cast. The status line reflects the engine's connection state (discovering,
connected, buffering, streaming, reconnecting, …). The Play/Pause button sends
`POST /api/stream/start|stop` with the pairing bearer when paired.

### Settings

| Row | Values | Notes |
|---|---|---|
| OUTPUT GAIN | 0 → +3 → +6 → −3 → −6 dB (default 0) | Mac/Cast playback only. Bit-exact at 0 dB; above 0 dB a peak guard reduces gain per block instead of clipping (counted). Stored +9 dB migrates to +6; a stored +6 is kept |
| LATENCY | Low (150 ms) / Balanced (300 ms) / Max stability (450 ms) | Changing it resets the buffer (brief silence) |
| 24-BIT AUDIO | off (default) / on | Requests S24 from VYNL (new session). Played through an `int16` stream after round-to-nearest conversion |
| AUTO IDENTIFY | on (default) | First check after 10 s of audio |
| RECOGNITION RATE | 6 / 8 / 10 s | |
| SPOTIFY SYNC | off (default) | See below |
| CENSOR EXPLICIT WORDS | off (default) | Only with synced lyrics |
| PAIR WITH VYNL | — | Opens the pairing panel |
| FORGET PAIRING | click twice within 4 s | Removes `pairing.json` and asks VYNL to drop this Mac |
| HOME ASSISTANT TOKEN | COPY | Copies `Bearer <token>` to the clipboard (paired only) |

Below the rows a diagnostics panel (1 s refresh) shows input/output peak dBFS,
output clips, gain reduction, drift ppm, buffer/target, loss in the last 10 s,
format and `PAIRED <fingerprint>` / `OPEN`.

Saved atomically (mode 0600) in `settings.json` under
`~/Library/Application Support/VYNL/` (Windows `%APPDATA%\VYNL\`).

### Pairing panel

1. On VYNL: Settings > Pairing > Pair Receiver.
2. Settings > PAIR WITH VYNL > **START PAIRING** (the app must already see VYNL).
3. Type the 6 digits shown on the OLED (keyboard digits or paste) → CONFIRM CODE.
4. "Press the knob on VYNL to confirm." → press it → paired; the panel shows the
   fingerprint only.

A code mismatch cancels on both sides; do not press the knob. `pairing.json`
(same folder as settings, 0600) holds the key; only its fingerprint is ever
displayed or logged. If VYNL was reset while this Mac stayed paired, the status
reads "VYNL is no longer paired with this Mac": use FORGET PAIRING, then pair
again.

### Speakers, AirPlay and Google Cast

- **CHOOSE OUTPUT** opens macOS Sound settings (Windows: `ms-settings:sound`).
  Pick an AirPlay speaker there, then **USE SELECTED OUTPUT**: VYNL
  re-initializes PortAudio so the new route takes effect. AirPlay credentials
  stay in macOS.
- **REFRESH / CAST / STOP** discover, start and stop Google Cast speakers and
  groups. Cast receives a live 48 kHz stereo MP3 (192 kbit/s) from VYNL's HTTP
  server at `http://<mac-ip>:8766/vynl.mp3` (if busy: 8767–8775, then any free port).
  The stream is frame-aligned with silent bridge frames after any gap;
  the encoder queue holds ≤ 100 ms of PCM and each speaker ≤ ~0.5 s of frames.
  While Cast is playing, the Mac output gets digital silence; it is restored
  automatically on STOP, on failure, or if the speaker drops. Cast adds its own
  multi-second buffering, so it lags the Mac. Not yet tested against a real
  Cast speaker.
- The same outputs (This Mac, System output, Cast devices, Cast groups; max 12)
  are published to VYNL for the OLED **Speakers** menus; a selection made on the
  OLED is applied once and reported back. Selecting This Mac or System output
  stops Cast; System output also re-initializes PortAudio on the current OS route.

### Recognition, clock and lyrics

Recognition sends a rolling 10 s excerpt to Shazam's online service (ShazamIO)
from a background worker; artwork, metadata, lyrics and device publishing also
run off the Tk thread, and results for a track that is no longer current are
discarded. The track clock uses Shazam's match offset and small bounded
corrections. A different track must be seen twice on one consistent timeline
unless it is a natural transition, the first match after silence, or a strongly
self-consistent match. A **needle reposition** (forward or backward) is applied
after two agreeing matches; a **repeat** near the start after the track ended
restarts the clock. Ten seconds of digital silence pauses the clock.

Lyrics: LRCLIB (exact/fuzzy), lyrics.ovh and recognition metadata; LRC
`[offset:]`, multi-timestamp lines and word tags are honored; plain lyrics get a
labelled estimated timeline. Scrolling enters manual mode; `F` follows again.
**Censor Explicit Words** mutes only word windows from trustworthy synced lyrics
(labelled verified vs estimated); recognition keeps the uncensored audio; Mac and
Cast get the censored stream. `--demo` shows a lyrics demo without network audio.

The device's OLED now-playing is updated on track change, play/pause, > 1.5 s
drift, and every 15 s.

### Spotify activity sync (optional, off by default)

VYNL never streams vinyl to Spotify. With Spotify Sync on, a confident match is
played muted for a moment on this computer's Spotify client so Spotify's activity
reflects the record, then paused and the volume restored. Setup: create a Spotify
Web API app with redirect URI `http://127.0.0.1:8765/callback`, write
`{"client_id": "YOUR_CLIENT_ID"}` to `spotify.json` in the settings folder,
enable SPOTIFY SYNC and authorize in the browser (PKCE, no client secret; tokens
stored 0600). Playback control needs Spotify Premium. Never exercised against
the live Spotify API in v0.14 (mocked tests only).

Icons: VYNL's own icon family, defined in `vynl/ui/icons.py` and regenerated
(with the app icons `.ico`/`.icns`) by `tools/generate_ui_icons.py`. The
earlier Icons8 and Lucide files under `assets/icons/icons8/` and
`assets/icons/lucide/` are no longer used by the app and are kept only for
reference with their attribution/licence.

## Tests

```sh
cd VYNL/python_receiver
.venv-now-playing/bin/python -m unittest discover -s . -v   # full suite (272 tests)
.venv/bin/python -m unittest test_receiver -v               # terminal-only venv (17 tests)
```
