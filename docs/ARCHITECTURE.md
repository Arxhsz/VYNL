# VYNL architecture (v0.14.0)

Describes the code as committed on `v0.14.0-stabilization`. Wire formats:
[PROTOCOL.md](PROTOCOL.md); HTTP: [API.md](API.md); normative v2 details:
[V014_CONTRACT.md](V014_CONTRACT.md).

## Audio pipeline

```
Turntable headphone out ──► PCM1808 ADC (24-bit, 48 kHz, MCLK 256fs, I2S master RX on the C6)
   │  DMA, 6 bytes/frame packed LE24
   ▼
[ESP32 capture task, prio 5]  decode24 → 240-frame block → 1 s stats (peak/RMS/DC/near-FS)
   │  FreeRTOS queue, 12 blocks = 60 ms (new block dropped if full, counted)
   ▼
[ESP32 sender task, prio 3]   stale (>60 ms) drop → mode: NORMAL gain (Q15, 24-bit domain,
   │                          clamp + digitalClip count) | RAW | DIGITAL_ZERO
   │                          → S16 (round >>8, saturate) or packed S24 → optional 8-byte tag
   ▼  UDP 5004 → receiver port, 200 pkt/s, DSCP EF, up to 11 retry ticks
[Desktop ReceiverEngine thread]  ACK/peer validation → parse_audio (version/format/tag/peer)
   ▼
JitterBuffer (reorder, conceal, profile target, frame FIFO with ±1-frame drift correction)
   ▼
PortAudio callback (5 ms, never blocks)
   ├─ S24 → S16 (GUI always plays int16; terminal --s24 plays int24)
   ├─ output gain (−6..+6 dB; bit-exact at 0 dB; peak guard only above 0 dB)
   ├─ censorship mute windows (optional, synced lyrics only)
   ├─► Mac output (default device or macOS route; digital silence while Cast is playing)
   │      AirPlay = macOS Sound route + "Use Selected Output" (PortAudio re-init)
   ├─► LivePcmStream.publish → bounded deque → MP3 encoder thread (LAME 192 kbit/s)
   │      → frame splitter → per-listener queues → HTTP :8766/vynl.mp3 → Google Cast
   └─► recognition window (raw pre-gain PCM, try-lock; skipped rather than block)
          → Shazam worker (10 s excerpt, online) → tracking arbiter → UI, lyrics,
            device now-playing POST, optional Spotify activity pulse
Terminal receiver only: --record → bounded queue (2 s) → WAV writer on the main thread
```

Notes:

- The PCM1808 runs continuously from boot. v0.13's clock-halt resync on stream
  start was removed (it produced a transient and then held DOUT low on the real
  module).
- Mac and Cast receive the same post-gain, post-censorship block. Recognition
  receives the untouched block.
- Cast adds the speaker's own multi-second buffering; it is not latency-matched
  to the Mac output.

## ESP32-C6 task model (single core)

| Task | Priority | Stack | Work | Watchdog |
|---|---|---|---|---|
| `audio_capture` | 5 | 4096 | I2S DMA read, decode, stats, enqueue | task WDT |
| `network_audio` | 3 | 4096 | socket lifecycle/rebind, HELLO/ACK v1+v2, lease, packet build/tag/send, 1-tick yield per packet | task WDT |
| Arduino `loop` | 1 | default | state derivation, LED, OLED (only redraws changed frames, every 150 ms), encoder/button, Serial, HTTP server, mDNS, WiFiManager, Wi-Fi watchdog (reconnect after 10 s down), pairing window, speaker timeouts, 1 s diagnostics | — |
| Encoder ISR | — | — | quadrature decode on GPIO change | — |

Cross-task data is exchanged through snapshots under `portMUX` critical sections
(`audioSnapshot`, `networkSnapshot`, `deviceState`). Pairing DH modexp runs in
the loop task; audio tasks are not blocked by it. Pairing credentials are copied
to the sender only when the pairing generation changes.

### Firmware state

`deriveFirmwareState()` (`src/device_state.h`) feeds the OLED Status line, the
LED and `/api/status.state`. First match wins:

| State | Condition | OLED | LED |
|---|---|---|---|
| `error` | I2S or sender task not running | `ERROR` | red double blink |
| `wifi_setup` | WiFiManager portal open | `AP: VYNL-Setup` | blue pulse (on ~950 ms of 1.4 s) |
| `wifi_connecting` | never connected since boot | `WIFI...` | blue 1 Hz blink |
| `wifi_lost` | was connected, now not | `WIFI LOST` | blue double flash |
| `streaming` | sending to lease | `STREAMING` | solid purple (red+blue static GPIO, no PWM) |
| `stream_paused` | requested, no receiver | `PAUSED NO RX` | solid blue |
| `receiver_ready` | lease held | `RECEIVER FOUND` | solid blue |
| `idle` | connected, no receiver | `IDLE` | solid blue |

Before the first state: solid red (power-on). Transient overlays (non-streaming
states only): receiver found = blue double flash; stream started = short purple;
stream stopped = short blue; error = red flashes. `transport_error` adds ` ERR`
to the OLED Status line without changing state.

## Desktop thread model (`python_receiver/`)

| Thread | Owner | Must never |
|---|---|---|
| Tk main thread | `vynl.ui.app.VynlGui` | block on network/disk; results arrive via `tasks.drain` / message queue |
| `vynl-receiver` | `ReceiverEngine.run` (50 ms loop) | touch Tk |
| PortAudio callback | `AudioEngineMixin.callback` | take a contended lock, encode, or do I/O |
| `vynl-bg-0..3` + latest-wins lanes | `ui.background` pool (bounded 32 jobs) | deliver stale results (generation tokens) |
| `vynl-recognition` | Shazam loop | hold the sample lock while recognizing |
| `vynl-cast-mp3`, `vynl-cast-http` (+1 per listener) | `LivePcmStream` | block the callback (lock-free publish, drop-oldest) |
| `vynl-cast-control` + short-lived workers | `CastController` (deadlined pychromecast calls) | be called from Tk directly |
| `vynl-output-select`, `vynl-stream-restore`, `vynl-save-ip` | registry / engine | — |

## Module map: `python_receiver/vynl/`

| Module | Responsibility |
|---|---|
| `settings.py` | App-support paths (`~/Library/Application Support/VYNL`, `%APPDATA%\VYNL`), `settings.json` schema/validation, gain steps and +9→+6 migration, atomic save |
| `assets.py` | Bundled asset lookup (source tree or PyInstaller bundle) |
| `core/protocol.py` | Constants, v1/v2 HELLO/ACK encode/parse, audio parse/validation, S24↔S16 |
| `core/crypto.py` | DH group 14, HKDF, pairing transcript/SAS/key/confirm derivations, key derivations |
| `core/pairing.py` | Pairing client flow over HTTP, `pairing.json` (0600, atomic), forget |
| `core/connection_state.py` | Pure `derive_state()` (contract §1.1) |
| `core/receiver.py` | `ReceiverEngine` (socket loop, discovery, v1 fallback, ACK validation, peer/IP-change/reboot/sleep handling, bind retry, stream auto-restore), GUI adapter, terminal CLI |
| `core/jitter_buffer.py` | Latency profiles, reorder/conceal, frame FIFO drift control, stats |
| `core/audio_engine.py` | PortAudio callback, output gain and diagnostics, censorship mute, silence detection, PortAudio re-init |
| `integrations/device_api.py` | Stdlib HTTP client for every device endpoint, bearer injection, 2 s timeouts, sanitizing |
| `integrations/spotify.py` | Optional PKCE Spotify activity sync (muted pulse, volume restore) |
| `outputs/mp3.py` | MP3 frame parser/splitter and bit-reservoir-safe silent bridge frames |
| `outputs/chromecast.py` | `LivePcmStream` (encoder + HTTP server) and `CastController` |
| `outputs/registry.py` | Output list (`local`, `system`, Cast, groups) and selection for the OLED speaker menus |
| `recognition/shazam.py` | ShazamIO recognition of the 10 s window |
| `recognition/tracking.py` | Track/position arbitration (new track, correction, confirmed reposition, repeat), now-playing send policy |
| `recognition/metadata.py`, `enrichment.py` | Catalog duration/artwork lookups |
| `recognition/lyrics.py` | LRC/enhanced-LRC parsing, provider lookup, estimated timing, censor intervals |
| `ui/*` | Tk app, navigation, lyrics, speakers, settings, pairing panel, device link (status/control/speaker sync/diagnostics), background workers, window chrome |

Entry points: `vynl_now_playing.py` (GUI) and `vynl_receiver.py` (terminal;
imports only `vynl.core` + `device_api`, so it runs without GUI/Shazam/Cast
dependencies).

## Desktop connection state

`derive_state()` is recomputed every loop from recent facts only:
`disconnected → discovering → device_found / connected / waiting_for_stream →
buffering → streaming`, with `reconnecting` when ACKs are older than 3.5 s and
no audio is arriving, and `error` for `bind_failed` (retried every 5 s),
`not_authorized` (3 `UNAUTHORIZED` in 5 s while paired) or `device_unpaired`
(5 s of untagged ACKs while paired). Audio recency outranks ACK age. Full table:
contract §1.1–§1.2.

## Speaker sync (OLED ↔ desktop)

The desktop publishes its output list (`POST /api/speakers`) on change and at
least every 30 s. An OLED selection increments `ctl_seq`, which rides in every
tagged ACK; the desktop fetches (`GET /api/speakers`) on change, otherwise every
10 s (2 s for untagged/open leases), applies each `(boot_id, request_id)` once,
and reports `POST /api/speakers/result`. No result in 20 s → OLED `NO RESPONSE
FROM MAC`. Selecting `local`/`system` stops an active Cast session; `system`
re-initializes PortAudio to follow the current macOS output route.

## Security model

| Protected (once paired) | Not protected |
|---|---|
| Lease theft / stream redirection by an unpaired LAN host | Audio confidentiality (never encrypted) |
| Mutating HTTP from unpaired hosts | Replay of a sniffed HTTP bearer (plain HTTP) — re-pair to rotate |
| Passive eavesdropping of the pairing key (ephemeral DH 2048-bit) | Audio injection by IP spoofing unless audio tags are on (default off; GUI never requests them) |
| Active MITM during pairing (10⁻⁶ per attempt; visible failure) | DoS, Wi-Fi jamming, spoofed `UNAUTHORIZED` |
| HELLO replay (challenge + counter) | Physical access: NVS is not encrypted; boot-hold reset is by design |
| | A user who presses the knob despite a code mismatch |
| | Local processes reading `pairing.json` (0600, not Keychain) |

Open mode (no records) is fully unauthenticated, exactly like v0.13. Keys are
never printed; only the 16-hex fingerprint is shown. Device NVS namespace
`vynl_pair` stores at most 4 receiver records; Wi-Fi credentials are separate.
Pairing has been verified against the contract vectors on the host, **not yet on
the ESP32** (run Serial `t` first).
