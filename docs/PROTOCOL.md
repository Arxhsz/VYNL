# VYNL UDP protocol (v1 and v2)

Single source of truth:

- **v1** wire bytes are specified here (unchanged since v0.10).
- **v2** wire bytes, pairing cryptography, state machines and test vectors are
  specified in [V014_CONTRACT.md](V014_CONTRACT.md) §1–§3 and §9; this page only
  summarizes them. If the two ever disagree, the contract wins for v2.
- HTTP control is in [API.md](API.md).

LAN only. No internet port forwarding. Audio is never encrypted in any version.

## Transport basics (both versions)

| Item | Value |
|---|---|
| Device UDP port | 5004 (`STREAM_PORT`), bound to `INADDR_ANY`; rebound when the device IP changes |
| Receiver UDP port | 1024..65535, default 5004; HELLO must be sent from the advertised port |
| HELLO rate | 2 Hz from the receiver; broadcast while discovering, unicast once acknowledged |
| Lease | One receiver at a time; expires 10 s after the last accepted HELLO |
| Audio | 48 kHz stereo, 240 frames (5 ms) per packet, 200 packets/s, DSCP EF (TOS 0xB8) |
| Start/stop | Local (OLED, Serial `s`/`x`) or HTTP. HELLO never starts a stream by itself |

## Version selection

| Device | Receiver | Result |
|---|---|---|
| v0.14, **open mode** (no pairing records) | v1 (12-byte HELLO) | Exact v1 behavior |
| v0.14, open mode | v0.14 unpaired | v2 open lease, untagged; S16 or S24 |
| v0.14, **paired** | v1 | v1 HELLO dropped silently — legacy receivers never get an ACK |
| v0.14, paired | v0.14 unpaired | ACK `UNAUTHORIZED` → "This VYNL is paired. Pair this Mac…" |
| v0.14, paired | v0.14 paired with it | Authenticated v2; optional S24 and audio tags |
| v0.13 | v0.14 unpaired | After 2 s without any ACK the desktop alternates v2/v1 HELLOs and locks to v1 |
| v0.13 | v0.14 paired | Never ACKed; after 10 s the UI shows "firmware too old for pairing" |

The device dispatches on length + version (12 B/v1, 56 B/v2; anything else is
counted in `hello_invalid`). Audio packet version always equals the lease's
HELLO version.

## v1 HELLO / ACK: 12 bytes

| Offset | Bytes | Meaning |
|---|---|---|
| 0 | 4 | ASCII `VYHL` HELLO / `VYOK` ACK |
| 4 | 1 | Version 1 |
| 5 | 1 | Reserved, zero |
| 6 | 2 | Receiver port, big endian |
| 8 | 4 | Receiver random instance token, big endian |

The ACK echoes all fields except magic. The device learns the sender IP; it does
not trust an embedded IP or allow port redirection. Same IP with a new token or
port replaces the lease; other IPs wait for expiry. An ACK is required before the
receiver accepts audio.

## v1 audio: 984 bytes (24-byte header + 960-byte payload)

| Offset | Bytes | Meaning |
|---|---|---|
| 0 | 4 | ASCII `VYNL` |
| 4 | 1 | Version 1 |
| 5 | 1 | Channels 2 |
| 6 | 1 | Format 1 = signed 16-bit little endian |
| 7 | 1 | Header length 24 |
| 8 | 4 | Random stream session, BE |
| 12 | 4 | Capture block sequence, BE, wraps modulo 2^32 |
| 16 | 4 | Rate 48000, BE |
| 20 | 2 | Frames 240, BE |
| 22 | 2 | Reserved, zero |
| 24 | 960 | L0 int16 LE, R0 int16 LE, L1, R1, ... |

## v2 summary (details: contract §3)

| Message | Size | Key additions over v1 |
|---|---|---|
| HELLO v2 (`VYHL`, ver 2) | 56 B | `caps` (bit0 S24, bit1 audio tag, bit2 control), 16-byte `receiver_id` (zero = open), monotonically increasing `counter`, echoed 8-byte device `challenge`, 16-byte HMAC-SHA256 tag under `K_udp` |
| ACK v2 (`VYOK`, ver 2) | 56 B | `status` (0 OK, 1 CHALLENGE, 2 BUSY, 3 UNAUTHORIZED), granted format, `dev_flags` (paired, audio tag, stream requested, streaming, pair window open), `ctl_seq` (speaker-change hint), `boot_id`, current `session`, counter echo, current challenge, tag |
| Audio v2 (`VYNL`, ver 2) | 984 / 992 (S16), 1464 / 1472 (S24) | format 1 = S16LE (960 B payload) or 2 = packed S24LE (1440 B); `pkt_flags` bit0 = 8-byte audio tag trailer |

Rules that matter operationally:

- **Open mode** (device has zero pairing records): v1 and unauthenticated v2 both
  work; HTTP is unauthenticated.
- **Paired mode**: only HELLOs tagged by a known receiver, with a current (or
  previous, rotated every 30 s) challenge and a strictly increasing counter, get
  a lease. Replays are dropped silently. `UNAUTHORIZED` replies are rate-limited
  to one per source IP per second.
- A paired receiver whose IP changes may take over its own lease once its last
  HELLO is > 3 s old (DHCP change). Any other live lease answers `BUSY`.
- **S24** is granted iff the v2 HELLO sets `CAP_S24` (Mac: Settings > 24-BIT
  AUDIO; terminal: `--s24`). Default off. A caps change starts a new session.
- **Audio tags** (`HMAC-SHA256(K_audio, header‖payload‖token‖boot_id)[0:8]`) are
  granted only to authenticated leases that request them (terminal
  `--audio-tag`; the GUI does not request them). Default off.
- Desktop ACK timeout is **3.5 s** (`ACK_TIMEOUT_S`, also exported as
  `VYOK_TIMEOUT_S`); peer invalidated after 10 s without ACK or audio; a
  > 2 s monotonic/wall clock jump (sleep/wake) triggers a 3-HELLO burst and a
  jitter reset.

Pairing (DH group 14 + 6-digit numeric comparison + knob confirmation) runs over
HTTP; see [ARCHITECTURE.md](ARCHITECTURE.md#security-model) and contract §2.3.

## Sequencing, sessions and loss

The sequence advances for every captured block, including blocks dropped from
the device queue, so receiver loss counts include device-side drops. A new
random session starts on stream start, receiver lease change/return, or a caps
change; the receiver resets its jitter buffer on a new session. There is no
delivery ACK: firmware `drop` counts local send failures/stale blocks, the
receiver's `Lost` counts missing playout packets. They are different measurements.

## Device-side timing

Capture never blocks on the network. Capture queue: 12 blocks (60 ms); blocks
older than 60 ms are discarded as stale. A send may retry for up to 11 scheduler
ticks on `EAGAIN`/`ENOMEM` (Wi-Fi buffer pressure). The sender yields one tick
per packet so the Arduino loop (HTTP/OLED) is never starved.

## Receiver timing (latency profiles)

| Profile | Start target | Max adaptive target | Capacity |
|---|---|---|---|
| `low` | 150 ms | 250 ms | 400 ms |
| `balanced` (default) | 300 ms | 450 ms | 650 ms |
| `max` | 450 ms | 600 ms | 900 ms |

Underflow grows the target +20 ms (bounded); 60 s without underflow decays it
−5 ms toward the start target. One missing 5 ms packet is concealed with short
fades; continued loss is silence; large discontinuities restart prebuffering.
Clock drift is followed by dropping or inserting **one averaged frame per
100 ms** (≈208 ppm capacity) from an EMA-filtered buffer level with hysteresis
(start ±10 ms, stop ±2.5 ms, after 10 s of playout). The old multi-block trim
remains only as a counted safety net (`hard_trims`, expected 0). Terminal:
`--latency-profile`, `--latency-ms 80..600` overrides the start target.

## Audio modes

NORMAL (gain 0 dB default; −6/−3/0/+3/+6 dB, RAM only), RAW (exact unity) and
DIGITAL_ZERO (payload zeros; capture, sequencing and transport unchanged) all use
the same packet format and timing. Gain is applied in the 24-bit domain; S16 is
produced by round-to-nearest `>> 8` with saturation.
