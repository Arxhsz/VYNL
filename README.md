<p align="center">
  <img src="python_receiver/assets/vynl-app-icon.png" width="128" alt="VYNL app icon">
</p>

<h1 align="center">VYNL</h1>

<p align="center">
  <b>Wireless vinyl.</b> A small ESP32 box that turns any turntable into a network audio source —<br>
  stream your records to your Mac, AirPlay or Google Cast speakers, and see what's playing with live lyrics.
</p>

<p align="center">
  <img alt="version" src="https://img.shields.io/badge/version-0.14.0-8f4bd8">
  <img alt="firmware" src="https://img.shields.io/badge/firmware-ESP32--C6-555">
  <img alt="desktop" src="https://img.shields.io/badge/desktop-macOS%20%7C%20Windows-555">
  <img alt="audio" src="https://img.shields.io/badge/audio-48%20kHz%20%2F%2024--bit%20capture-555">
</p>

<p align="center">
  <img src="docs/images/app-playing.png" width="860" alt="VYNL desktop app playing a record">
</p>

---

## Contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [The desktop app](#the-desktop-app)
- [The device](#the-device)
- [Getting started](#getting-started)
- [Pairing and security](#pairing-and-security)
- [Home Assistant](#home-assistant)
- [Building the apps](#building-the-apps)
- [Tests](#tests)
- [Project status](#project-status)
- [Repository layout](#repository-layout)
- [Documentation](#documentation)

## What it does

| | |
|---|---|
| 🎙️ **Lossless capture** | A PCM1808 ADC samples the turntable at 48 kHz / 24-bit. No compressor, limiter, gate or resampler on the device — what's on the record is what's sent. |
| 📡 **Wi-Fi streaming** | Audio travels over a small custom UDP protocol in 5 ms packets with an adaptive jitter buffer, packet-loss concealment and clock-drift correction on the receiver. Optional native 24-bit transport. |
| 🔊 **Play it anywhere** | The desktop app plays on the Mac's speakers, any AirPlay output chosen in macOS, or a Google Cast speaker on your network. |
| 🎵 **Knows what's playing** | Automatic song recognition (Shazam), album artwork, track duration and a progress clock that follows the needle — including when you move it. |
| 📝 **Live lyrics** | Time-synced lyrics that scroll with the record, with optional explicit-word censoring (word-timed when the lyrics allow it, clearly labelled as estimated when they don't). |
| 🎛️ **Hardware controls** | OLED display and rotary knob on the box: start/stop, input meters, audio modes, speaker selection, screensavers, network and pairing. |
| 🔐 **Pairing** | Optional secure pairing between box and Mac (code shown on the OLED, confirmed with the knob) with authenticated control and HTTP API. |
| 🏠 **Home Assistant** | Ready-made package for status sensors and stream controls. |
| 🎧 **Spotify Sync (optional)** | Nudges your Spotify activity to the recognised track — VYNL never replaces the vinyl audio with Spotify audio. |

## How it works

```mermaid
flowchart LR
    TT[Turntable<br/>headphone out] --> ADC[PCM1808 ADC<br/>48 kHz / 24-bit]
    ADC -- I²S --> ESP[XIAO ESP32-C6<br/>capture task → UDP sender]
    ESP -- "Wi-Fi · UDP 5004<br/>200 packets/s" --> APP[VYNL desktop app<br/>jitter buffer · audio engine]
    APP --> MAC[Mac speakers]
    APP --> AIR[AirPlay output]
    APP --> CAST[Google Cast<br/>MP3 stream]
    APP --> REC[Recognition · lyrics<br/>artwork]
    APP -. "HTTP · now playing,<br/>speaker list" .-> ESP
    ESP --> OLED[OLED + knob]
```

1. The ESP32 runs the PCM1808 as an I²S master and captures continuously in a high-priority task, independent of Wi-Fi.
2. A separate sender task packs 240-frame blocks into UDP packets for the one receiver that currently holds a lease (found through a `VYHL`/`VYOK` handshake).
3. The desktop app reorders and buffers packets, conceals short losses, smoothly corrects drift between the two clocks, and plays the audio.
4. A copy of the audio feeds recognition; the app sends the track title and speaker list back to the box over HTTP so the OLED can show them.

Deep dive: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · wire format: [docs/PROTOCOL.md](docs/PROTOCOL.md).

## The desktop app

The VYNL app (macOS and Windows) is the receiver: it plays the stream, shows what's on the platter and routes audio to your speakers. Hover or click the record in the top-right corner to open the menu.

<p align="center">
  <img src="docs/images/app-menu.png" width="860" alt="VYNL menu">
</p>

| Now Playing | Menu |
|---|---|
| Artwork, title and artist from recognition, a needle-following progress clock and one Play/Pause control that confirms the device's stream state. The status line shows the live connection state (discovering, connected, buffering, streaming, reconnecting…). | <img src="docs/images/app-menu-closeup.png" width="260" alt="Menu close-up"> |

### Lyrics

Time-synced lyrics scroll with the record: the current line is large and bright, nearby lines fade out, and the background takes its colours from the album art. Scroll freely and press **F** to jump back to the live line. With **Censor Explicit Words** on, flagged words are masked on screen and muted in the audio, and the header says whether the timing is word-exact or estimated.

<p align="center">
  <img src="docs/images/app-lyrics.png" width="860" alt="Synced lyrics view">
</p>

<sub>Screenshots use the app's built-in demo track (`--demo`): an original song, lyrics and cover made for VYNL.</sub>

When nothing is playing yet, the app waits for the stream:

<p align="center">
  <img src="docs/images/app-now-playing.png" width="640" alt="Waiting for music">
</p>

### Speakers

Choose where your record plays: apply any macOS output (including AirPlay) or cast to a Google speaker on the same Wi-Fi. If a Cast speaker drops, VYNL falls back to the Mac automatically. The same list is shown on the device's OLED, so you can switch speakers with the knob.

<p align="center">
  <img src="docs/images/app-speakers.png" width="860" alt="Speakers page">
</p>

### Settings

Output gain (−6 to +6 dB, 0 dB is bit-exact), latency profile (Low / Balanced / Max stability), 24-bit audio, authenticated audio, Auto Identify and its cadence, Spotify Sync, explicit-word censoring, pairing and the Home Assistant token — plus a live readout of levels, clipping, drift, buffer and packet loss.

<p align="center">
  <img src="docs/images/app-settings.png" width="860" alt="Settings page">
</p>

### Pairing

Type the 6-digit code shown on the box, then confirm with the knob.

<p align="center">
  <img src="docs/images/app-pairing.png" width="860" alt="Pairing panel">
</p>

### Icons

VYNL uses its own icon family, drawn in code so it stays sharp at any size, and one app icon shared by macOS and Windows.

<p align="center">
  <img src="docs/images/icon-set.png" width="860" alt="VYNL icon set and app icon sizes">
</p>

## The device

**Hardware**

| Part | Notes |
|---|---|
| Seeed Studio XIAO ESP32-C6 | Firmware target (PlatformIO, Arduino 3.3.12 / ESP-IDF 5.5.5 via pioarduino) |
| PCM1808 ADC module | I²S master RX, 256 fs MCLK, 24-bit data in 32-bit slots |
| SSD1306 128×64 OLED (I²C) | Menus, meters, now playing, pairing code |
| Rotary encoder with push button | Navigation |
| Passive buzzer | Boot cue and menu clicks (muted while streaming) |
| Red/blue common-cathode LED | Status (static GPIO levels only — never PWM) |

**Wiring**

| Signal | XIAO pin |
|---|---|
| PCM1808 BCK / LRCK / DOUT / SCKI | GPIO18 (D10) / GPIO17 (D7) / GPIO19 (D8) / GPIO20 (D9) |
| PCM1808 FMT, MD0, MD1 | GND |
| Encoder A / B / button | D0 / D1 / D2 |
| Buzzer | D3 |
| OLED SDA / SCL | D4 / D5 |
| LED red / blue anodes | GPIO6 (MTCK pad) / GPIO7 (MTDO pad), each via its own resistor; cathode to GND |

Audio source: the turntable's headphone output (ground → PCM1808 analog GND, left → LIN, right → RIN). Start with the volume at zero and raise it while watching the input meter — clipping in the ADC can't be fixed in software.

**Status LED**

| LED | Meaning |
|---|---|
| Solid red | Powering on |
| Blue 1 Hz blink | Connecting to Wi-Fi |
| Blue pulse | Setup portal `VYNL-Setup` open |
| Blue double flash | Wi-Fi lost |
| Solid blue | Connected / receiver ready |
| Solid purple | Streaming |
| Red double blink | Error |

**OLED menus**

| Menu | Items |
|---|---|
| Home | Stream · Speakers · Settings |
| Stream | Start/Stop Stream · Input meters · Status · Mode (NORMAL / RAW / DIGITAL ZERO) · Back |
| Speakers | Select Speaker · Groups · Now Playing · Back |
| Settings | Network · System · About · Screensaver · Pairing · Back |

`NORMAL` applies the selected gain (default 0 dB), `RAW` is exact unity, and `DIGITAL ZERO` sends silence while keeping the stream running — useful for telling network noise from analog noise. Screensavers: Visualizer, Vinyl, Bounce and Now Playing.

**Serial commands** (115200 baud): `s` start · `x` stop · `n`/`w`/`z` modes · `g` cycle gain · `i` input screen · `r` raw frame dump · `l` LED test · `t` crypto self-test. Field reference: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

## Getting started

### 1. Flash the firmware

Requires [PlatformIO](https://platformio.org/). Close any open serial monitor first.

```sh
pio run -e seeed_xiao_esp32c6
pio device list                       # find the board's port
pio run -e seeed_xiao_esp32c6 -t upload --upload-port <port>
pio device monitor --port <port> --baud 115200
```

After flashing, send `t` in the serial monitor — it must print `VECTORS OK`.

### 2. Connect it to Wi-Fi

On first boot VYNL opens the **VYNL-Setup** access point. Join it from your phone or computer and pick your network. The OLED's **Settings › Network** shows the address it gets.

### 3. Run the desktop app

macOS (Python 3.11 recommended):

```sh
cd python_receiver
python3.11 -m venv .venv-now-playing
source .venv-now-playing/bin/activate
python -m pip install -r requirements-now-playing.txt
python vynl_now_playing.py
```

Allow local-network access when macOS asks. The app finds VYNL automatically; press Play (or **Stream › Start Stream** on the box). A lightweight terminal receiver is also available: `python vynl_receiver.py` (`--help` for options such as `--record`, `--latency-profile`, `--s24`).

Packaged apps: see [Building the apps](#building-the-apps).

## Pairing and security

Out of the box VYNL runs in **open mode** (compatible with older receivers): any computer on your network can receive the stream and use the HTTP API. Pairing locks the box to your computers.

1. On the box: **Settings › Pairing › Pair Receiver** (the window stays open for 120 s).
2. In the app: **Settings › Pair with VYNL** (terminal: `vynl_receiver.py --pair`).
3. Type the 6-digit code shown on the OLED. The OLED also shows which computer is asking.
4. When the OLED says `Mac OK? Press knob`, press the knob.

Pairing uses a Diffie-Hellman exchange with a code check, so the code never has to stay secret and nothing secret is sent in the clear. Up to 4 computers can be paired. Reset with **Forget All** on the box, by holding the knob for 5 s while powering on, or with **Forget pairing** in the app.

Limits, stated honestly: audio is authenticated only if you enable it and is never encrypted, and the HTTP API uses plain HTTP on your LAN. Details: [security model](docs/ARCHITECTURE.md#security-model).

## Home Assistant

[`home_assistant/vynl.yaml`](home_assistant/vynl.yaml) adds status sensors and stream/mode controls. Copy the token from the app (**Settings › Home Assistant Token**) into `secrets.yaml` as `vynl_authorization`. Setup: [home_assistant/README.md](home_assistant/README.md).

## Building the apps

| Platform | Command | Output |
|---|---|---|
| macOS | `macos_app/build_macos.sh` | `macos_app/dist/VYNL.app` (ad-hoc signed, not notarized) |
| Windows | `windows_app\build_windows.ps1` | `windows_app\dist\VYNL\VYNL.exe` |

Both scripts create a fresh virtual environment and run PyInstaller. Logs go to `~/Library/Logs/VYNL/` (macOS) or `%LOCALAPPDATA%\VYNL\logs\` (Windows); settings live in `~/Library/Application Support/VYNL/` or `%APPDATA%\VYNL\`.

## Tests

```sh
# Firmware logic on the host (10 programs)
for t in test/host/*_test.cpp; do n=$(basename "$t" .cpp)
  c++ -std=c++17 -O2 -Wall -Wextra -Werror -Isrc -Itest/host "$t" -o "/tmp/$n" && "/tmp/$n" >/dev/null || echo "FAIL $n"; done

# Desktop app (≈290 tests, including an end-to-end run against a simulated device)
python_receiver/.venv-now-playing/bin/python -m unittest discover -s python_receiver
```

## Project status

**v0.14.0 — release candidate.** All automated tests pass and the firmware builds (RAM 29 %, flash 41 %). The v0.14.0 firmware **has not yet been validated on the hardware**: run the [hardware acceptance checklist](docs/VALIDATION.md) (starting with serial `t`) before relying on it. Google Cast playback, live Spotify calls and the Windows build are also still untested on real devices. What changed: [CHANGELOG.md](CHANGELOG.md).

## Repository layout

| Path | What's there |
|---|---|
| `src/` | ESP32 firmware: capture, UDP sender, pairing and crypto, HTTP API, OLED UI, LED |
| `test/host/` | Host-side C++ tests for the firmware logic |
| `python_receiver/vynl/` | Desktop app package — `core/` (protocol, receiver engine, jitter buffer, pairing), `outputs/` (Mac, AirPlay, Cast), `recognition/` (Shazam, metadata, lyrics), `integrations/` (device API, Spotify), `ui/` |
| `python_receiver/` | App entry points (`vynl_now_playing.py`, `vynl_receiver.py`), assets and tests |
| `macos_app/`, `windows_app/` | Packaging scripts, specs and icons |
| `home_assistant/` | Home Assistant package |
| `docs/` | Architecture, protocol, API, validation, troubleshooting |

## Documentation

| Document | Contents |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | What changed in each release |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Audio pipeline, tasks and threads, modules, state machines, security model |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | UDP protocol v1/v2 and latency |
| [docs/V014_CONTRACT.md](docs/V014_CONTRACT.md) | Byte-level v2 and pairing specification with test vectors |
| [docs/API.md](docs/API.md) | HTTP endpoints and `/api/status` |
| [docs/VALIDATION.md](docs/VALIDATION.md) | What's tested, measurements, hardware checklist, rollback |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Logs, serial fields, common problems |
| [docs/PCM_LAYOUT.md](docs/PCM_LAYOUT.md) | How the 24-bit DMA framing was worked out |
| [python_receiver/README.md](python_receiver/README.md) | Desktop app details |
