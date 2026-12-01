# VYNL validation record

## v0.14.0 (branch `v0.14.0-stabilization`, 2026-11-30)

**Bottom line: v0.14.0 has not run on the ESP32 hardware.** Everything below
"automated" was run on the Mac only. No 30-minute or 2-hour soak, no reboot,
Wi-Fi, DHCP or sleep recovery test on real devices was performed. Google Cast
never played to a real speaker, Spotify was never called live, the macOS app was
built ad-hoc signed but never installed on a clean machine, and the Windows build
was never run.

### Feature classification

| Feature | Classification | Evidence / gap |
|---|---|---|
| Firmware build (all v0.14 features) | Implemented and tested | PlatformIO build SUCCESS (sizes below) |
| Contract crypto (DH-14, HKDF, SAS, keys, HELLO/ACK/audio tags) | Implemented but not hardware-validated | Host C++ `vectors_test`/`pairing_test` and Python tests reproduce every §9 vector; on-device mbedTLS path (Serial `t`) never run |
| Pairing flow (OLED window, code, knob confirm, NVS records, Forget All, 5 s boot-hold reset) | Implemented but not hardware-validated | Host session state machine + Python client vs in-process fake device |
| HELLO/ACK v2, challenge/counter replay protection, BUSY/UNAUTHORIZED, rate limit, lease takeover | Implemented but not hardware-validated | `hello_v2_test` (host), Python protocol tests |
| Open-mode v1 compatibility / desktop v1 fallback | Implemented but not hardware-validated | Host + Python tests; no v0.13 device or v1 terminal tried live |
| HTTP bearer auth, CORS policy, body limit | Implemented but not hardware-validated | Route code reviewed; `DeviceApi` tested against fake device only |
| S24 stream (firmware encoder + receivers) | Implemented but not hardware-validated | `packet_test`, `audio_processing_test`, Python S24 tests |
| Per-packet audio tags | Partially implemented | Firmware + terminal `--audio-tag` done and host-tested; GUI has no "Authenticate audio packets" option |
| GUI 24-bit playback | Partially implemented | Contract §3.6 asks for an `int24` output stream; GUI deliberately converts to S16 (terminal does play `int24`) |
| Unified firmware state → OLED/LED/API | Implemented but not hardware-validated | `state_test` (host); LED colors never observed |
| OLED speaker menus / speaker sync | Implemented but not hardware-validated | `speakers_test` (host), registry + fake-device tests |
| Firmware diagnostics (dBFS, DC, balance, near-FS, clip, tag cost) | Implemented but not hardware-validated | `diagnostics_test` (host) |
| Wi-Fi retry, socket rebind on IP change, mDNS retry, task watchdog | Implemented but not hardware-validated | `state_test` covers the watchdog logic only |
| Firmware gain 0 dB default and cycle, `POST /api/gain` | Implemented but not hardware-validated | `audio_processing_test`; +6 dB clipping behavior not listened to |
| Click beeps muted while streaming | Implemented but not hardware-validated | Buzzer noise test not done |
| Desktop connection state machine, recovery (reboot, IP change, sleep/clock jump, bind retry, stream restore) | Implemented and tested | `test_core_state`, `test_core_fake_device`, `test_integration_app` (simulated); not exercised against a real sleeping Mac or router |
| Jitter buffer, latency profiles, drift frame correction | Implemented and tested | `test_core_jitter`, `test_receiver` (±100/±200 ppm simulated, 0 hard trims) |
| Desktop gain staging (−6..+6, bit-exact 0 dB, +9→+6 migration) | Implemented and tested | `test_audio_engine_gain` |
| Cast MP3 stream (frame alignment, bridge frames, bounded listeners) | Implemented and tested | `test_outputs_mp3_stream` frame-validity test |
| Cast controller / playback on a real speaker | Implemented but not hardware-validated | Only fakes; never played to a real Cast device or group |
| AirPlay route switch (PortAudio re-init) | Implemented but not hardware-validated | Not tried with a real AirPlay speaker |
| Recognition tracking (reposition/repeat/transition), lyrics parsing, censorship labels | Implemented and tested | `test_recognition_tracking`, `test_recognition_lyrics` (offline fixtures) |
| Spotify sync | Blocked by an external dependency | Mocked tests only (`test_spotify`); needs a Spotify app client ID, Premium account, live API |
| Live Shazam recognition with v0.14 workers | Blocked by an external dependency | Needs internet + real record audio; not run in this pass |
| Home Assistant package with bearer header | Implemented but not hardware-validated | YAML updated; not loaded into a Home Assistant instance |
| macOS app bundle | Implemented but not hardware-validated | Built with `build_macos.sh`, ad-hoc signed; no clean-machine install, no notarization |
| Windows app | Blocked by an external dependency | Needs a Windows machine; build never run |
| Keychain storage, notarization, NVS/flash encryption, HTTPS | Not implemented | Out of scope for v0.14 |
| Terminal `OutClip=`/`Limiter=` report fields (contract §7.2) | Not implemented | Terminal applies no gain, so they would always be 0 |
| (none) | Failed validation | No automated failures; no hardware run exists to fail |

### Automated results (Mac, 2026-11-30)

| Suite | Command (from repo root) | Result |
|---|---|---|
| Python, full | `python_receiver/.venv-now-playing/bin/python -m unittest discover -s python_receiver` | 272 tests OK |
| Python, terminal receiver | `cd python_receiver && .venv/bin/python -m unittest test_receiver` | 17 tests OK |
| Host C++ (10 programs) | loop below | all pass: audio_processing, diagnostics, hello_v2, packet, pairing, pcm, speakers, state, text_sanitize, vectors |
| Firmware build | `~/.platformio/penv/bin/pio run -e seeed_xiao_esp32c6` | SUCCESS; RAM 29.1 % (95,488 B), Flash 41.3 % (1,300,396 B) vs v0.13 baseline RAM 24.1 % (79,032 B), Flash 39.7 % (1,249,284 B) |
| End-to-end | `test_integration_app` / `test_core_fake_device` (in-process fake VYNL: pairing, v2 HELLO/ACK, audio, speakers) | pass |

```sh
for t in test/host/*_test.cpp; do
  n=$(basename "$t" .cpp)
  c++ -std=c++17 -O2 -Wall -Wextra -Werror -Isrc "$t" -o "/tmp/vynl-$n" && "/tmp/vynl-$n" >/dev/null || echo "FAIL $n"
done
```

### Measurements (desktop, synthetic)

| Metric | v0.13 HEAD → v0.14 | Note |
|---|---|---|
| Audio callback p50/p99, 0 dB | 1.5 / 2.0 → 1.4 / 2.0 µs | bit-exact pass-through |
| Audio callback p50/p99, Cast active | 4.1 / 6.3 → 1.8 / 3.2 µs | lock-free publish, encoding moved off callback |
| Audio callback p50/p99, Mac muted + Cast | 4.3 / 8.0 → 1.9 / 4.5 µs | |
| Jitter-buffer pop, isolated p50/p99 | 0.54 / 0.79 → 1.17 / 3.7 µs | frame FIFO + drift controller cost |
| Jitter-buffer pop under loopback load p99 | ~115–161 → ~355–365 µs | GIL hand-off with the receiver thread; far below the 5 ms block |
| Drift | ±100 and ±200 ppm simulated | followed by frame corrections, 0 hard trims |
| MP3 stream | frame-validity test | every emitted chunk is whole MP3 frames; bridge frames after gaps |

### Hardware acceptance checklist (to run before calling v0.14.0 done)

Keep the turntable headphone volume at zero when starting each audio test.
Capture Serial (`pio device monitor`) and the desktop log for every step.

1. **Serial `t` first.** Expect `VECTORS OK (<n> ms)`. If it prints
   `VECTORS FAIL …`, stop: pairing will not interoperate.
2. Boot: red, then blue blink while connecting, solid blue when idle. Setup
   portal (erase Wi-Fi or move out of range): **blue pulse**, AP `VYNL-Setup`.
3. Open mode: unpaired Mac GUI and `vynl_receiver.py` both stream (v2), and a
   v1 terminal from `v0.13.0-baseline` still streams.
4. Pairing: OLED Settings > Pairing > Pair Receiver → Mac Settings > PAIR WITH
   VYNL → code matches → knob press → `PAIRED`; `/api/status` `paired:true`;
   unpaired Mac now sees "This VYNL is paired"; v1 terminal gets no ACK.
   Wrong code: Mac cancels, OLED shows cancelled. Window timeout after 120 s.
5. HTTP: unauthenticated `POST /api/stream/start` → 401; with the copied token →
   200. Home Assistant package with `secrets.yaml` works.
6. Forget All (second press within 3 s) and 5 s boot-hold reset both return to
   open mode; Wi-Fi credentials survive.
7. LED colors for every state in [ARCHITECTURE.md](ARCHITECTURE.md#firmware-state);
   streaming = steady purple with no flicker.
8. OLED Speakers > Select Speaker / Groups: list matches the Mac; select This
   Mac, System output, a Cast speaker and a Cast group; `CONNECTED` / `FAILED` /
   `NO RESPONSE FROM MAC` (quit the Mac app) behave as documented.
9. Now Playing screensaver and Speakers > Now Playing show title/artist and a
   ticking clock.
10. **30-minute soak** then **2-hour soak** (balanced profile, S16, then S24):
    device `drop=0 sendFail=0 ovf=0 err=0`, no watchdog reset, receiver
    `HardTrim=0`, Lost/Underflow not steadily rising, drift ppm stable.
11. Recovery: reboot VYNL mid-stream; power-cycle the router; force a DHCP
    address change; sleep and wake the Mac; quit/reopen the app. Each must
    resume without user action (stream auto-restore).
12. Cast: stream to one speaker and one group for 10 minutes; stop; unplug the
    speaker during playback (Mac audio must return).
13. AirPlay: choose an AirPlay speaker in macOS Sound, click Use Selected
    Output, confirm audio moves; switch back.
14. Clipping: NORMAL +6 dB (`g` ×2) with loud material; watch `digitalClip` and
    `adcNearFS`; listen. Desktop gain +6: watch CLIPS/GAIN REDUCTION.
15. DIGITAL_ZERO (`z`) while streaming: output must be silent with packets
    still flowing; any noise is downstream of the ADC.
16. Buzzer: turn the knob while streaming; there must be no click in the audio
    (beeps are suppressed); confirm beeps return when stopped.
17. S24 toggle mid-stream starts a new session without a crash; RSSI < −75 dBm
    test with S24 for dropouts.

### Rollback

The project is a Git repository.

| Ref | Commit | Content |
|---|---|---|
| `v0.13.0-baseline` | `b577095` | v0.13.0 checkpoint before stabilization (last firmware known to run on hardware) |
| `pre-v0.14-subagents` | `fec4dca` | in-progress v0.14 WIP before the stabilization pass |

Firmware rollback (reflash the previous build):

```sh
cd VYNL
git stash -u            # only if you have local changes
git checkout v0.13.0-baseline
~/.platformio/penv/bin/pio run -e seeed_xiao_esp32c6 -t upload --upload-port /dev/cu.usbmodem1101
git checkout v0.14.0-stabilization
```

v0.13 firmware ignores the `vynl_pair` NVS namespace (left in place) and is
always open mode. With it, a v0.14 Mac that is **unpaired** falls back to v1
automatically; a **paired** Mac shows "firmware too old" — use FORGET PAIRING.

Desktop rollback: `git checkout v0.13.0-baseline -- python_receiver` (or check
out the tag) and run from source. v0.13 reads `settings.json` but ignores
`latency_profile`/`s24_enabled` and drops them when it saves; a −3/−6 dB gain
falls back to v0.13's +6 dB default. `pairing.json` is unused by v0.13.

The older tarball snapshots in `docs/backups/` remain valid for pre-Git history
(see below).

---

## Historical record (v0.10–v0.12)

The sections below describe earlier releases and are kept unchanged for
reference; gain values, LED and screensaver counts in them are superseded.

### Confirmed defects and corrections

- The prior `sample * 96 / 256` conversion was 96 times unity S24-to-S16 gain,
  not a coefficient of 0.375. It drove normal headphone-level samples into the
  following soft limiter and hard cap, causing the crunchy, compressed sound.
  Conversion is now round-to-nearest unity (`S24 / 256`) with numeric saturation.
- The old soft limiter changed musical dynamics and could not distinguish
  digital overload from upstream analog clipping. It was removed. After the
  two clean but quiet headphone-source listening checks, +6 dB was tested and
  clipped 2,400 samples when one channel reached about 4.93M counts. NORMAL
  therefore defaults to +4.5 dB and offers +6, +3, 0, -3, and -6 dB bench
  steps; RAW is exact unity.
- Receiver loss used abrupt all-zero blocks and a fixed small buffer, making a
  short Wi-Fi gap sound like a click/dropout. One missing 5 ms packet now fades
  the last sample to zero, a returning block fades in, and actual underflows
  raise a bounded adaptive target. The audio callback performs no socket I/O and
  never waits for its lock.
- A real CoreAudio soak saw one buffer exhaustion at 180 ms while all firmware
  counters remained clean. The default is therefore 200 ms; this measured 20 ms
  increase is smaller than the latency that a blind large-buffer change would add.
- Capture statistics previously combined timeout and driver error causes.
  Capture, sender, and receiver now expose separate counters and bounded-buffer,
  timing, stack, clipping, loss, reordering, underrun, overrun, and drift data.
- A +6 dB hardware run confirmed continuous 48 kHz capture but exposed 2,400
  clipped samples and recurring ESP Wi-Fi transmit-buffer stalls. Bounded
  three-tick UDP retries reduced one measured loss burst from 153 packets to 36,
  but could not conceal a later radio stall longer than one second. The final
  build tags audio with DSCP Expedited Forwarding, requests maximum radio power,
  and reports attempted/recovered retries separately.

The earlier six-byte packed DMA correction remains unchanged. See
[PCM_LAYOUT.md](PCM_LAYOUT.md).

### Deliberate audio policy (v0.12)

No noise gate, expander, low-pass filter, automatic gain, compressor, block
limiter, adaptive resampler, or added denoiser runs on the ESP32. Version 0.10.2's
block limiter was removed after listening exposed crunchy block-boundary gain
changes. NORMAL uses the earlier clean fixed +4.5 dB path and RAW remains exact
unity. The PCM1808 already includes
its specified DC-blocking high-pass behavior. DIGITAL_ZERO separates downstream
transport/playback faults from ADC and analog-source noise. Any broadband noise
remaining only in NORMAL/RAW must be investigated at the headphone output,
grounding, module power/reference, and ADC input before adding DSP.

### Automated verification and live runs (v0.10–v0.12)

Run from the project root:

```sh
~/.platformio/penv/bin/pio run -e seeed_xiao_esp32c6
c++ -std=c++17 -Wall -Wextra -Werror -Isrc test/host/pcm_test.cpp -o /tmp/vynl-pcm-test
/tmp/vynl-pcm-test
c++ -std=c++17 -Wall -Wextra -Werror -Isrc test/host/audio_processing_test.cpp -o /tmp/vynl-audio-processing-test
/tmp/vynl-audio-processing-test
python_receiver/.venv/bin/python -m unittest discover -s python_receiver -v
python_receiver/.venv/bin/python -m py_compile python_receiver/vynl_receiver.py
```

The final +4.5 dB build/upload and a three-minute CoreAudio run were completed on
2026-10-18. Firmware held approximately 48,000 frames/s and 200 packets/s with
zero capture drops, DMA errors, queue drops, send failures, or digital clipping;
the final receiver log recorded 35,465 packets, one concealed/underflow event,
four nonblocking callback lock misses, and no output-device status errors. The
user had already confirmed the preceding gain build sounded clean with no hiss,
but the +4.5 dB loudness and a continuous 30-minute run still require listening
validation. See `optimization-final-gain45-coreaudio.log` and the matching
`logs/device-monitor-261018-140422.log`.

Version 0.10.2 was built and uploaded on 2026-10-18. A scripted live
start/stop/start test created two distinct firmware sessions; the receiver
reported `SessionRestart=1`, resumed playout after its bounded prebuffer, and
received about 200 packets/s with no local send, capture-queue, or DMA errors.
Peak limiting took at most 908 microseconds in the observed 5 ms sender window.
This test did not include human listening. During the same run the capture
reached literal 24-bit full scale repeatedly (`adcNearFS` increased rapidly),
which proves that any harshness in that interval existed before S16 network
conversion. The new limiter held `digitalClip=0`, but analog/ADC clipping still
requires lowering the turntable headphone level.

Version 0.10.3 restores the clean fixed-gain path. A physical module power-cycle
was observed to recover the separate full-scale crunchy state. TI documents
halting SCKI as the PCM1808's supported power-down/reset mechanism, so each
explicit stream start now halts all I2S clocks for 2 ms, resumes them together,
discards 190 ms of ADC reset/fade output, clears the bounded queue, and starts a
new UDP session. A live start/stop/start test completed two resets (`resync=2/0`)
and two sessions with capture and send drops at zero, about 200 packets/s after
settling, and `adcNearFS=0`. Audible validation with music remains required.

Version 0.11.0 raises the same fixed-gain path by only 0.5 dB, from +4.5 to
+5.0 dB. A live run reproduced the reported dropout while capture stayed at
48 kHz with zero DMA, queue, and I2S errors. At roughly -79 dBm RSSI, the Wi-Fi
socket encountered a short buffer-pressure burst and four sends failed after
the old three-tick retry limit. The sender retry window is now 11 ticks, still
within the independent 60 ms capture queue. The receiver's default jitter target
is 300 ms with bounded growth to 450 ms because the same weak-signal run showed
delivery bursts that exhausted the earlier 220 ms target. The audio callback
may wait at most 1 ms for its short bookkeeping lock instead of immediately
injecting a 5 ms concealment block.

Version 0.12.0 leaves PCM conversion, gain, packet framing, and receiver jitter
behavior unchanged. It adds recent-block peaks used only by the OLED/LED UI,
simultaneous red+blue purple states, three nonblocking screensavers, and a local
HTTP status/control endpoint. The optional Now Playing app was isolated from the
firmware and its recognition/network work runs outside PortAudio's callback.
Host PCM/DSP tests, 19 Python tests, Python compilation, recognition of a
synthetic silence fixture, and the PlatformIO firmware build passed. Physical
LED color, music animation, Home Assistant polling, and live recognition remain
hardware/LAN validation items.

### Pre-Git snapshots

Before the project became a Git repository (2026-10), snapshots were kept as
tarballs in `docs/backups/`. For v0.14 rollback use the Git tags above. The
pre-optimization source snapshot is
`docs/backups/vynl-pre-optimization-2026-10-18.tar.gz` with SHA-256:

```
6a3b4f1d279cf3493dc6f9c03f901eeb0264240fe0ec41b40d1c7a8d170263b2
```

To restore it, stop PlatformIO and the receiver, verify the checksum, then run:

```sh
tar -xzf docs/backups/vynl-pre-optimization-2026-10-18.tar.gz \
  -C /path/to/VYNL
```
