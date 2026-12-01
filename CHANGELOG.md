# Changelog

## v0.14.0 — 2026-11-30 (stabilization branch `v0.14.0-stabilization`, not hardware-validated)

Status: all code is committed and passes the automated suites listed in
[docs/VALIDATION.md](docs/VALIDATION.md). **None of it has run on the ESP32
hardware yet.** Treat this as a release candidate until the hardware acceptance
checklist in that file passes.

### Added

- **Pairing** (firmware + desktop): DH group 14 key agreement, 6-digit code shown
  on the OLED and typed on the Mac, knob-press confirmation; up to 4 receivers in
  NVS (`vynl_pair`). OLED **Settings > Pairing** (Pair Receiver, Forget All with
  a second-press confirm). Boot recovery: hold the knob 5 s during boot to forget
  all pairings (Wi-Fi kept). Mac **Settings**: PAIR WITH VYNL, FORGET PAIRING,
  HOME ASSISTANT TOKEN (copies `Bearer <token>`). Terminal: `--pair`,
  `--forget-pairing`, `--pairing PATH`, `--open`.
- **Protocol v2**: 56-byte authenticated HELLO/ACK (HMAC, challenge + counter
  replay protection, `BUSY`/`UNAUTHORIZED`/`CHALLENGE` statuses, `boot_id`,
  `ctl_seq`), open-mode v1 compatibility, desktop v1 fallback for v0.13 devices.
- **24-bit (S24) stream option**, negotiated per lease (Mac: Settings > 24-BIT
  AUDIO; terminal `--s24`). Default off.
- **Optional per-packet audio tags** (terminal `--audio-tag`; paired only).
- **HTTP bearer auth** on all mutating routes in paired mode; `POST /api/gain`,
  speaker endpoints, pairing endpoints; `/api/status` `api: 2` with `state`,
  `pairing`, `lease`, `stream`, `audio`, `security`, `speakers`, `now_playing`.
  See [docs/API.md](docs/API.md).
- **OLED speaker menus**: Speakers > Select Speaker / Groups list the outputs
  published by the Mac (This Mac, System output, Cast devices, Cast groups);
  selection is applied by the Mac and reported back (`SWITCHING...`,
  `CONNECTED`, `FAILED: …`, `NO RESPONSE FROM MAC`).
- **Now Playing screensaver** (fourth screensaver) and local now-playing clock
  extrapolation on the device.
- **Latency profiles** Low / Balanced / Max (Mac Settings > LATENCY; terminal
  `--latency-profile`).
- **Drift correction** by single averaged-frame drop/insert (≤10 frames/s).
- **Shared `ReceiverEngine`** for GUI and terminal with an explicit connection
  state machine (`discovering … streaming`, `reconnecting`, `error`).
- Device diagnostics: dBFS peak/RMS, DC offset, balance, headroom, ADC
  near-full-scale (counted while idle too), digital clip, output peak, tag cost;
  heap/stack/Wi-Fi counters on Serial. Desktop diagnostics panel in Settings.
- Serial `t`: runs the contract crypto test vectors on the device's mbedTLS.
- Task watchdog on the capture and sender tasks.
- macOS (`macos_app/build_macos.sh`) and Windows (`windows_app/build_windows.ps1`)
  build scripts with fresh venvs; per-user log files.

### Changed

- Firmware NORMAL gain default **0 dB** (was +5 dB); cycle 0 → +3 → +6 → −3 →
  −6 dB (Serial `g`, or `POST /api/gain`). RAM-only, resets to 0 dB on boot.
- Desktop output gain default **0 dB** (was +6), steps −6/−3/0/+3/+6 dB; +9 dB
  removed (stored +9 migrates to +6; a stored +6 is kept). Bit-exact at 0 dB; the
  peak guard only engages above 0 dB.
- One firmware state (`deriveFirmwareState()`) now drives the OLED, LED and
  `/api/status` (new `stream_paused` state shown as `PAUSED NO RX`). LED
  patterns themselves are unchanged; earlier docs wrongly described the
  setup-portal pulse as purple (it is blue) and a "purple heartbeat" that the
  code never had.
- Serial `NET` line starts with the lowercase firmware state and adds
  `fmt`, `ver`, `auth`, `tag`, `rej`, `chal`, `replay`, heap/Wi-Fi fields; `AUDIO`
  adds `dc`, `bal`, `peakdB`, `nearFS1s`, `headroom`.
- Desktop now has an ACK timeout (3.5 s → `reconnecting`; v0.13 had no ACK
  timeout or peer invalidation); peer invalidated after 10 s; rediscovery by broadcast.
- Now-playing POSTs: on change, play/pause, >1.5 s drift, and a 15 s keep-alive
  (was every 2 s).
- UI click beeps are muted while streaming (buzzer PWM near the analog path).
- Recognition: a confirmed needle reposition or a repeat play may now move the
  clock backward (two agreeing matches required for repositions).
- GUI plays S24 streams as S16 (round-to-nearest) through an `int16` PortAudio
  stream; the terminal plays them as `int24`.
- Desktop app split into the `vynl` package (`core`, `recognition`, `outputs`,
  `integrations`, `ui`).

### Fixed

- Wi-Fi never retried after `AUTH_FAIL`/`ASSOC_FAIL` or an association without
  DHCP; now any non-connected status held 10 s triggers a reconnect.
- UDP socket kept a stale binding after a DHCP address change; it now rebinds and
  requires a fresh HELLO. mDNS is restarted on IP change and retried on failure.
- `millis()` rollover could break deadlines (now rollover-safe `Deadline`).
- Heap fragmentation from `Print::printf` on long Serial lines and String use in
  OLED redraws (static buffers now).
- Encoder quadrature decoder could lose its phase; it re-anchors.
- Desktop state used historical totals; it now derives state from recent ACK and
  audio age only, invalidates a silent peer and rediscovers.
- Recovery after device reboot (`boot_id`), device IP change, Mac sleep/wake
  (clock jump), and UDP bind failure (retry every 5 s); stream auto-restore.
- Cast MP3 stream was cut at arbitrary byte boundaries; it is now frame-aligned
  with encoded-silence bridge frames so decoders never see a broken bit
  reservoir. Bounded per-listener queues and send timeouts stop one stalled
  speaker from growing latency or blocking others.
- Cast control ran on the Tk thread; it now runs on a dispatcher with deadlines,
  and local audio is restored on Cast stop, failure or drop.
- Choosing an AirPlay route in macOS Sound did not take effect; PortAudio is now
  re-initialized on "Use Selected Output".
- Artwork, metadata, lyrics, Spotify and device publishing ran on the Tk thread;
  moved to background workers with stale-result rejection.
- Lyrics: LRC `[offset:]`, multi-timestamp lines, word tags, instrumental gaps;
  wrong-edition guard; censorship labels distinguish verified from estimated.
- Spotify: OAuth `state` check, token refresh, stricter catalog matching,
  reliable volume restore; skips are shown as skips.
- Removed the Quartz `CGColor` dependency that could abort the app.
- Desktop gain could double-apply with firmware gain (cumulative clipping); both
  defaults are now 0 dB.

### Removed

- PCM1808 clock-halt reset on stream start (`resyncPCM1808`): on the real module
  it produced a transient and then held DOUT low.
- Desktop +9 dB gain step.

### UI

- New original icon family (`vynl/ui/icons.py`): one 20-unit grid, 2-unit
  stroke, round caps/joins for Now Playing, Speakers, Identify, Lyrics (speech
  bubble with a note) and Settings. macOS draws them as Quartz vector items
  (sharp on Retina); Windows/Linux use 8x-supersampled Lanczos rasters. The app
  no longer loads the Icons8 PNGs (files and attribution kept).
- Launcher menu card restyled: concentric rounded card/rows, subtle outline,
  row hover highlight, aligned icon/label columns; animation and record spin
  unchanged.
- Play/Pause: filled, optically centred glyphs (play offset right), crisp at
  every window size and on Retina.
- Speakers page: AirPlay and Google Cast are matching cards with equal-width
  buttons (one primary per card); in-card empty state instead of a blank box;
  the Cast list grows with its devices; Cast status sits under its title and
  system-output status in the AirPlay card.
- Settings and pairing: same content inset and heading rhythm as Speakers;
  pairing card fits its content; pairing buttons match the Speakers style.
- App icons: Windows `.ico` (16-256 px, incl. 20/40) and the macOS iconset/
  `.icns` are generated from the same 1024 px master by
  `tools/generate_ui_icons.py`; sizes up to 48 px use a pixel-hinted redraw so
  the record and tonearm stay legible. The Windows app sets an
  AppUserModelID and its window/taskbar icon from the bundled `.ico`; the Tk
  window icon on macOS uses the same master.

### Security

- Paired mode rejects v1 and unauthenticated v2 HELLOs and unauthenticated
  mutating HTTP. Open mode (no pairings) is unchanged and unauthenticated.
- Keys, bearer, SAS and DH secrets are never logged; only a 16-hex fingerprint.
- `pairing.json` / `settings.json` written atomically with mode 0600 in a 0700
  directory.
- CORS only on GET; `OPTIONS` preflights unanswered.
- Accepted limitations: audio unencrypted; HTTP bearer is replayable by a LAN
  sniffer; NVS unencrypted; no Keychain storage. Details:
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#security-model).

### Known limitations

- **Not run on ESP32 hardware**: pairing, v2 HELLO, S24, audio tags, OLED speaker
  menus, LED patterns, Wi-Fi recovery, watchdog and diagnostics are host-tested only.
- No 30-minute or 2-hour soak, no reboot/Wi-Fi/DHCP/sleep test on real devices.
- Google Cast has never played to a real speaker; Spotify never called live.
- macOS app built ad-hoc signed, not notarized, not installed on a clean machine.
  Windows build never run.
- The GUI does not offer the "Authenticate audio packets" option (terminal only).
- One pairing per desktop; a stale `pairing.json` after the device forgot it must
  be removed with FORGET PAIRING before re-pairing (see
  [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)).
- `platformio.ini` header comment still says `v0.12.0` (cosmetic; firmware
  version comes from `VYNL_VERSION` in `src/config.h`).
