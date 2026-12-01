# VYNL Mac receiver

Python 3.10+; macOS default audio output, 48 kHz stereo signed 16-bit PCM.
No NumPy required. `sounddevice` pip wheels include PortAudio on macOS
([installation reference](https://python-sounddevice.readthedocs.io/en/latest/installation.html)).

## Setup and run

```sh
cd VYNL/python_receiver
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python vynl_receiver.py
```

Allow Python local-network access if macOS asks, and allow inbound UDP on the
chosen receiver port (default 5004). Both devices must be on the same LAN, without
client isolation. Start the receiver before selecting **Stream > Start Stream**
on the OLED. Press Back, then select **Stop Stream** to stop. Ctrl-C closes the
receiver; firmware capture continues. Restarting the receiver resumes a previously
requested stream after HELLO, without rebooting VYNL.

Expected terminal: `Device: <current device IP>`, increasing Packets (~200/sec),
`Audio=playing`, and a small jitter buffer. Lost, Underflow, Resync, Late,
CallbackMiss and OutputStatus should not continually increase on a clean LAN.
Firmware and receiver loss counters are not interchangeable; see the protocol.

If broadcast discovery is filtered, use the **current** OLED Settings > Network
address (never assume a previous DHCP address):

```sh
python vynl_receiver.py --device DEVICE_IP
```

Optional commands:

```sh
python vynl_receiver.py --list-devices
python vynl_receiver.py --output-device 'MacBook Air Speakers'
python vynl_receiver.py --latency-ms 120 --record test.wav
python vynl_receiver.py --no-playback --seconds 20
python -m unittest discover -s . -v
```

Default prebuffer target is 300 ms plus audio-device latency. This is intentional:
live testing at about -80 dBm showed delivery bursts long enough to exhaust the
earlier 220 ms target even though I2S capture remained perfect. `--latency-ms`
accepts 80..450 ms. Actual underflow raises the target in 20 ms steps, bounded
at 450 ms; a stable minute lowers it gradually toward the requested target. The
buffer capacity is fixed at 650 ms and stale audio is trimmed near that hard
limit. Use `--latency-ms 220` only on a strong, stable LAN when lower delay
matters more than dropout tolerance. A single missing 5 ms block fades the previous sample to zero and the next
valid block fades in; continued loss becomes digital silence. Late/duplicate
packets are discarded and major gaps restart prebuffering.

The status line separates loss, late/reordered/duplicate packets, underflow,
overrun, callback lock misses, output-device status, arrival jitter, estimated
source/Mac clock drift, and bounded drift corrections. WAV recording contains
the actual playout stream, including concealment. Its queue is bounded;
RecordDrops reports an overloaded disk path. `--no-playback` exercises the same
jitter logic against a monotonic clock.

The receiver does not normalize, amplify, denoise, or continuously resample.
Independent source and Mac clocks can drift; near the hard capacity it discards
one oldest 5 ms block rather than accumulating stale seconds of audio. Each such
bounded correction is reported.
Only one receiver should run per VYNL at a time. A session token distinguishes
restarts from packet-sequence wrap. This is an unauthenticated LAN development
protocol, not an internet service.

## Now Playing GUI

`vynl_now_playing.py` is an alternate receiver with playback, album artwork,
title/artist recognition, Start/Stop controls, and live buffer status. It uses
the open-source MIT-licensed ShazamIO client. Recognition sends a rolling
10-second excerpt to Shazam's online service; it is not an offline database and
requires internet access. Recognition and artwork downloads stay outside the
PortAudio callback.

ShazamIO's native fingerprint module is stable here under the already installed
Python 3.11; its Python 3.14 build crashed during validation. Use a separate
environment:

```sh
cd VYNL/python_receiver
python3.11 -m venv .venv-now-playing
source .venv-now-playing/bin/activate
python -m pip install -r requirements-now-playing.txt
python vynl_now_playing.py
```

Do not run `vynl_receiver.py` simultaneously because both applications own UDP
port 5004 and VYNL supports one receiver. **Auto Identify** is enabled by default.
After its first 10 seconds of audio, the GUI checks about every 15 seconds and
updates the title, artist, and artwork when the recognized track changes. The
button can pause automatic checks; **Identify Now** remains available for an
immediate manual check after enough audio has accumulated.

The progress clock uses Shazam's measured match offset inside the reference
recording, advances it through the captured ten-second window, and applies only
small bounded corrections from later recognitions. The displayed position is
monotonic, so a later recognition cannot move the clock or lyrics backward.
Duration is resolved and
locked from validated Apple/iTunes, Deezer, LRCLIB, or authenticated Spotify
catalog results. Click **LYRICS** for a separate page. When LRCLIB supplies
timestamped LRC lyrics, the current line follows that same reconciled clock;
plain lyrics are shown without pretending they are synchronized.

VYNL also detects sustained digital silence. Ten seconds below the conservative
input threshold pauses the playback clock and lyric cursor; audio returning
resumes the timeline and requests a fresh recognition. The delay prevents
ordinary musical rests from repeatedly stopping the display.

Mac playback now defaults to **+6 dB** and cycles through 0, +3, +6, and +9 dB.
The output limiter prevents numeric clipping, so already near-full-scale audio
cannot become much louder without compressing its dynamics. This control only
changes Mac playback and never modifies ESP32 capture or transmitted samples.

### Spotify Connect (optional)

The GUI can optionally play each confidently recognized record track through an
available Spotify Connect device. It uses Spotify's desktop-safe Authorization
Code with PKCE flow, stores revocable tokens with owner-only permissions under
`~/Library/Application Support/VYNL/spotify.json`, and never embeds a client
secret. Spotify Sync is off by default, so normal VYNL playback is unchanged.

Create a Spotify Web API application with the redirect URI
`http://127.0.0.1:8765/callback`, then place its client ID in that JSON file:

```json
{"client_id": "YOUR_SPOTIFY_CLIENT_ID"}
```

Click **SPOTIFY SYNC • OFF** in VYNL and authorize in the browser. Open Spotify
on this Mac first. Spotify currently requires Premium for playback control.
For each new confident match, VYNL selects the Mac Spotify client, mutes it,
plays the catalog track for about a third of a second at the measured record position, pauses,
and restores the previous volume. This updates Spotify activity without mixing
a second audible copy into VYNL.

### Speakers

Click **SPEAKERS** or press `S`. **Choose Output** opens the trusted macOS Sound
chooser. Select an AirPlay speaker, then click **Use Selected Output** so VYNL
reopens its audio stream on that route instead of continuing on the old Mac output.
The same window discovers Google Cast speakers on the LAN. Select one and click
**Connect** to send a bounded live 48 kHz stereo MP3 stream; **Stop** releases it.
While Cast is active, VYNL sends digital silence to the Mac output but continues
feeding the Cast stream. Stopping Cast restores Mac playback automatically.
Cast adds receiver-side network buffering, so it has more latency than the Mac
speakers. AirPlay credentials and pairing remain in macOS rather than VYNL.
Google Cast receives HTTP/MP3 because it cannot consume VYNL's private UDP
packets directly.

See [protocol](../docs/PROTOCOL.md), [PCM representation](../docs/PCM_LAYOUT.md),
and [project test instructions](../README.md).
