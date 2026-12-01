# VYNL v0.14.0 implementation contract

Status: **normative** for the v0.14.0 firmware (`src/`) and Python receivers
(`python_receiver/`). Where this file and `docs/PROTOCOL.md` disagree, this file
wins for v2 behavior; v1 behavior in `PROTOCOL.md` remains valid and unchanged.
The key words MUST / MUST NOT / SHOULD / MAY are used in their usual RFC 2119
sense. All multi-byte header integers are **big endian** unless stated otherwise;
PCM samples are **little endian**. Hex strings are lowercase on output and
case-insensitive on input. "ms" timers use `millis()` on the device and
`time.monotonic()` on the desktop.

Contents

1. Connection state machine (desktop and firmware)
2. Security: pairing, credentials, authenticated HELLO/ACK, HTTP auth
3. Wire formats: HELLO/ACK v2, audio v2, 24-bit format
4. Speaker management (OLED <-> desktop)
5. Now playing
6. Latency profiles and drift handling
7. Gain staging and audio diagnostics
8. HTTP API (all endpoints) and extended `GET /api/status`
9. Test vectors
10. Backward-compatibility matrix and out-of-scope list
Appendix A. Reference vector script (stdlib Python)
Appendix B. Work split / file ownership guidance

---

## 0. Global constants

| Name | Value | Used by |
|---|---|---|
| `STREAM_PORT` | 5004 (device UDP, unchanged) | both |
| Receiver UDP port | 1024..65535, default 5004 | desktop |
| `HELLO_INTERVAL_S` | 0.5 (2 Hz) | desktop |
| `ACK_TIMEOUT_S` | 3.5 | desktop |
| `PEER_LOST_S` | 10.0 | desktop |
| `AUDIO_RECENT_S` | 0.75 | desktop |
| `CLOCK_JUMP_S` | 2.0 | desktop |
| `V1_FALLBACK_AFTER_S` | 2.0 | desktop (unpaired only) |
| `RECEIVER_TIMEOUT_MS` (lease) | 10000 (unchanged) | firmware |
| `LEASE_TAKEOVER_MS` | 3000 | firmware |
| `CHALLENGE_ROTATE_MS` | 30000 | firmware |
| `PAIR_WINDOW_MS` | 120000 | firmware |
| `MAX_PAIRED_RECEIVERS` | 4 | firmware |
| `REJECT_REPLY_MIN_MS` | 1000 per source IP (max 8 tracked IPs) | firmware |
| `MAX_OUTPUTS` | 12 | both |
| `OUTPUT_ID_MAX` | 40 bytes, charset `[a-z0-9:_.-]` | both |
| `OUTPUT_NAME_MAX` | 24 bytes, printable ASCII 0x20..0x7E | both |
| `SELECTION_TIMEOUT_MS` | 20000 | firmware |
| `SPEAKER_LIST_TTL_MS` | 90000 | firmware |
| `NOW_PLAYING_TTL_MS` | 60000 (while `playing=1`) | firmware |

---

## 1. Connection state machine

### 1.1 Desktop states (shared by `vynl_now_playing.py` and `vynl_receiver.py`)

The desktop state is **derived every loop iteration** (loop period <= 50 ms) by a
pure function from *recent* facts only. Never use historical totals (packet
counts, ACK counts) to decide a state. Implement as
`derive_state(inputs) -> ConnectionState` so it is unit-testable.

Inputs (all maintained by the network loop):

| Input | Meaning |
|---|---|
| `socket_ok` | UDP socket bound and usable |
| `fatal` | error code string or `None` (see Error) |
| `peer` | `(ip, 5004)` of the acknowledged device, or `None` |
| `ack_age` | `now - last_valid_ack_time` (inf if never) — any ACK that passes validation (§3.3), any status |
| `lease_ok` | last valid ACK had status `OK` (v1 ACKs are always OK) |
| `dev_stream_requested` | ACK v2 flag `STREAM_REQUESTED` (v1: `None` = unknown) |
| `audio_age` | `now - last_accepted_audio_packet_time` (inf if none since peer set / last reset) |
| `jitter_playing` | jitter buffer is in playout (not prebuffering) |

`ConnectionState` string values (also exported in desktop diagnostics):
`disconnected, discovering, device_found, connected, waiting_for_stream,
buffering, streaming, reconnecting, error`.

Derivation, first matching row wins:

| # | Condition | State |
|---|---|---|
| 1 | `not socket_ok` and network loop not started / stopped | `disconnected` |
| 2 | `fatal is not None` | `error` |
| 3 | `peer is None` | `discovering` |
| 4 | `audio_age <= AUDIO_RECENT_S` and `jitter_playing` | `streaming` |
| 5 | `audio_age <= AUDIO_RECENT_S` | `buffering` |
| 6 | `ack_age > ACK_TIMEOUT_S` | `reconnecting` |
| 7 | `not lease_ok` (last ACK was CHALLENGE or BUSY) | `device_found` |
| 8 | `dev_stream_requested is True` | `waiting_for_stream` |
| 9 | otherwise | `connected` |

Notes:
- Audio recency dominates ACK recency (rows 4-5 before 6): audio still arriving
  proves the device still holds our lease (its HELLOs are arriving, ACKs are
  being lost). Surface `ack_stale = ack_age > ACK_TIMEOUT_S` as a warning only.
- For a v1 peer `dev_stream_requested` is unknown, so a v1 peer goes
  `connected` -> `buffering` on first audio.
- Emit a UI event only when the derived value changes.

### 1.2 Desktop events and side effects

These events mutate the inputs above; the state then follows from §1.1.

| Event | Detection | Action |
|---|---|---|
| Start | app start | bind socket (`SO_BROADCAST`, `SO_RCVBUF=1 MiB`, nonblocking); new random 32-bit `instance_token` (nonzero); `counter=0`; `challenge=00*8` |
| HELLO tick | every `HELLO_INTERVAL_S` | send HELLO (§3.2). Destination: `--device` if given; else `peer.ip` if peer set and `ack_age <= ACK_TIMEOUT_S`; else **alternate** `peer.ip` and broadcast (reconnecting); else broadcast (discovering) |
| Valid ACK | §3.3 | `last_valid_ack_time=now`; set `lease_ok`, flags, `challenge` from ACK; if `peer is None` set `peer=(src_ip,5004)` |
| Peer invalidation | `peer` set and `ack_age > PEER_LOST_S` and `audio_age > AUDIO_RECENT_S` | `peer=None`; jitter reset; `challenge=00*8`; go back to broadcast discovery |
| Device reboot | v2 ACK `boot_id` != stored `boot_id` (stored value nonzero) | jitter reset; `device_reboots += 1`; store new `boot_id`; `challenge` from this ACK; forget applied speaker request ids (§4) |
| Device IP change | valid **tagged** ACK from `ip != peer.ip` (paired) while `ack_age > ACK_TIMEOUT_S` or `boot_id` changed | `peer=(new_ip,5004)`; jitter reset; save `last_ip` in pairing.json. Unpaired/v1: only accepted while `peer is None` (i.e. after invalidation) |
| Sleep / wake or clock jump | between consecutive loop iterations: `mono_delta > CLOCK_JUMP_S` **or** `(wall_delta - mono_delta) > CLOCK_JUMP_S` (use `time.time()` for wall; macOS `time.monotonic()` may not advance across sleep) | jitter reset; `clock_jumps += 1`; set `last_valid_ack_time = -inf`-equivalent so state becomes `reconnecting`; send 3 HELLOs 100 ms apart immediately (alternating unicast/broadcast); keep `instance_token` and `counter` |
| Audio packet | §3.4 validation passes and `src == peer` | push to jitter buffer; `last_audio_time = now` |
| Format change | packet `format`/`flags` differ from current | allowed only on a session change; otherwise drop packet and count `invalid` |
| Fatal errors | see below | set `fatal`; leave via the listed exit |

`fatal` codes and exits:

| Code | Entry | Exit |
|---|---|---|
| `bind_failed` | `bind()` raises (e.g. port in use) | retry bind every 5 s; clear on success |
| `not_authorized` | paired desktop receives 3 consecutive ACKs with status `UNAUTHORIZED` from the same IP within 5 s | user re-pairs or forgets pairing; also cleared by any valid tagged ACK |
| `device_unpaired` | paired desktop receives only untagged open-mode ACKs (`DEV_PAIRED=0`) for 5 s | user re-pairs or chooses "Forget VYNL" (then open mode) |

Output-device (PortAudio) errors are **not** connection states; report them in a
separate `playback_error` field.

### 1.3 Firmware states (HTTP `state`, OLED, LED)

Derived once per UI loop from snapshots; first match wins:

| # | Condition | `state` | OLED `streamState()` text | `LedState` |
|---|---|---|---|---|
| 1 | I2S not running, or sender task failed | `error` | `ERROR` | `CriticalError` |
| 2 | WiFiManager portal active | `wifi_setup` | `AP: VYNL-Setup` | `SetupPortal` |
| 3 | Wi-Fi never connected since boot | `wifi_connecting` | `WIFI...` | `WifiConnecting` |
| 4 | Wi-Fi was connected, now not | `wifi_lost` | `WIFI LOST` | `WifiDisconnected` |
| 5 | `net.streaming` | `streaming` | `STREAMING` | `Streaming` |
| 6 | `net.requested && !net.receiver` | `stream_paused` | `PAUSED NO RX` | `ReceiverReady`* |
| 7 | `net.receiver` | `receiver_ready` | `RECEIVER FOUND` | `ReceiverReady` |
| 8 | otherwise | `idle` | `IDLE` | `WifiConnected` |

\* `stream_paused` uses the existing ReceiverReady pattern; no new LED pattern is
required. `net.error` (recent send failure) is reported as `transport_error:true`
in status and `ERR` suffix on the OLED Status line; it does not override
`streaming` (existing behavior: one failed send is not a state change).

Pairing is an **overlay**, not a state: while the pairing window is open the OLED
shows the pairing screen (§2.3) and status reports `pairing.window_open=true`.
`receiver_rejected` events show `RX NOT PAIRED` on the OLED Status line for 2 s
(at most once per 10 s).

Firmware lease rules (v2 additions in bold, v1 unchanged):
- A lease is `(ip, port, instance_token, hello_version, caps, receiver_slot)`.
- Lease expires `RECEIVER_TIMEOUT_MS` after the last accepted HELLO.
- Same IP, different token or port: replaces the lease (existing rule).
- **Paired: same `receiver_id` from a different IP may take over the lease only
  if the last accepted HELLO for the current lease is older than
  `LEASE_TAKEOVER_MS`** (DHCP change on the Mac). Otherwise reply `BUSY`.
- Different receiver (different IP and different/absent `receiver_id`) while a
  lease is live: v1 = silently ignored (existing); v2 = ACK status `BUSY`.
- **A v2 HELLO from the current v1 lease holder (same ip/port/token) upgrades the
  lease to v2. A v1 HELLO from the current v2 lease holder (same ip/port/token)
  is ignored (no ACK).**
- **If the lease holder's `caps` (format/tag bits) change, the next block starts a
  new session** (new random `session`, `sessionStarts++`).
- Starting a new session on lease change, explicit start, or receiver return is
  unchanged.

---

## 2. Security

### 2.1 Threat model (honest)

Protected against, once paired:
- An unpaired LAN host taking the receiver lease, redirecting the stream to
  itself, or starting/stopping/changing the device via HTTP.
- A **passive** LAN eavesdropper during pairing learning the pairing key
  (ephemeral Diffie-Hellman, 2048-bit MODP).
- An **active** man-in-the-middle during pairing, except with probability
  10^-6 per attempt; every attempt consumes the pairing window and is visible
  to the user as a failed pairing.
- Replay of captured HELLOs (device challenge + strictly increasing counter).

**Not** protected against (documented, accepted for v0.14):
- **Audio confidentiality**: audio is never encrypted. Anyone who can sniff the
  LAN (or who knows the Wi-Fi PSK and captures the handshake) can listen.
- **HTTP bearer token sniffing**: HTTP is plaintext. A LAN sniffer who sees one
  authenticated request can replay mutating HTTP calls (start/stop, mode,
  speakers, now-playing, forget). The bearer token is a separate derived
  credential, so this does **not** reveal the pairing key or allow forging
  HELLOs. Mitigation: "Forget" + re-pair rotates it.
- Audio injection by source-IP spoofing unless per-packet audio tags (§3.5)
  are enabled (default off).
- Denial of service (flooding, spoofed `UNAUTHORIZED` ACKs, Wi-Fi jamming).
- Physical access: NVS is not encrypted (no flash encryption); anyone holding
  the device can read keys or reset pairing (by design).
- A user who presses the knob to confirm pairing even though the Mac reported a
  code mismatch (residual MITM risk; UI text must discourage this).
- Compromised Mac: `pairing.json` is readable by the user's processes.

Rejected alternative (for the record): deriving the key directly from a 6-digit
code plus public nonces (`K = HKDF(code, Nr||Nd)`) is broken by an offline
search of 10^6 candidates (well under one second) by anyone who recorded the
exchange, and an active attacker can learn the code from the first confirmation
MAC and complete both sides. A real PAKE (SPAKE2/J-PAKE) would avoid the
two-sided confirmation but has no stdlib Python implementation. The chosen
design (DH + committed numeric comparison, modelled on Bluetooth LE Secure
Connections "Numeric Comparison") uses only `pow()`, SHA-256 and HMAC.

### 2.2 Primitives

- Hash: SHA-256. MAC: HMAC-SHA256 (`hmac`/`hashlib`; device `mbedtls_md_hmac`
  with HW SHA). Tags are truncated **prefixes** of the HMAC output.
- KDF: HKDF-SHA256 (RFC 5869). Implement by hand with HMAC on the device (do not
  depend on `MBEDTLS_HKDF_C`, which may be disabled in the Arduino build):
  `PRK = HMAC(salt, IKM)`, `OKM = HMAC(PRK, info || 0x01)` (L = 32, one block).
- DH: RFC 3526 group 14 (2048-bit MODP, generator 2), prime in Appendix A.
  Private exponent = 32 random bytes interpreted big endian (256-bit short
  exponent, adequate for 112-bit group strength). Public values and shared
  secret are encoded as exactly 256 bytes big endian, left zero-padded. Each
  side MUST reject a peer public value `Y` unless `1 < Y < p-1`.
  Device: `mbedtls_mpi_exp_mod` (HW MPI on C6); compute `Y_d` when the window
  opens and `Z` in `/api/pair/begin`. Expected cost well under 1 s; it runs in
  the Arduino loop task (priority below sender and capture; audio unaffected).
- Randomness: device `esp_fill_random()` (true RNG while Wi-Fi is on, which is
  always the case for pairing); desktop `secrets.token_bytes()`.
- Constant-time compares: `hmac.compare_digest`; device a loop OR-accumulating
  XOR (`mbedtls_ct_memcmp` if available).
- All domain-separation labels are ASCII byte strings with no terminator.

### 2.3 Pairing flow

Identities:
- `device_id`: 16 random bytes created on first boot, NVS, never changes except
  by "Forget all + reset ID" (not exposed in v0.14; forget keeps the ID).
- `receiver_id`: 16 random bytes created by the desktop once per pairing.
- `pairing_id`: 8 random bytes (16 hex) per pairing session on the device.

Opening the window (device):
- OLED: **Settings > Pairing > Pair Receiver**. Opens a 120 s window. Only one
  pairing session at a time. OLED shows:
  `PAIRING  117s` / `Open VYNL on Mac` / `Settings > Pair`.
- Closing: on success, failure, cancel, timeout, or pressing **Back**.
- Refuse to open if `MAX_PAIRED_RECEIVERS` records exist: OLED
  `PAIRING FULL` / `Forget All first`.

Messages (HTTP, form-urlencoded requests, JSON responses; §8). Notation:
`Y_r = g^x_r mod p`, `Y_d = g^x_d mod p`, `Nr`, `Nd` 16 random bytes each.

```
Desktop                                         Device (window open)
 x_r, Y_r, receiver_id
 POST /api/pair/begin  receiver_id, receiver_name, pub=Y_r  ->
                                                 check window, Y_r range
                                                 Nd random, Z = Y_r^x_d
                                                 commit = HMAC(Nd, "VYNL-pair-commit-v1" || Y_d || Y_r)
                       <- 200 pairing_id, device_id, pub=Y_d, commit
 check Y_d range, Z = Y_d^x_r, Nr random
 POST /api/pair/nonce  pairing_id, nonce=Nr      ->
                                                 (Nd revealed only now, after Nr is fixed)
                       <- 200 nonce=Nd
 verify commit (else abort: "pairing_tampered")  compute TH, SAS, K
 compute TH, SAS, K                              OLED: "CODE 587 673" / "Type on Mac"
 user types 6-digit code shown on OLED
 compare with own SAS (constant time)
   mismatch -> POST /api/pair/cancel; UI: "Code does not match. Pairing
               cancelled. Do NOT press the VYNL knob." Stop.
   match    -> POST /api/pair/confirm pairing_id, mac=confirm_r ->
                                                 verify confirm_r; bad -> fail, close window
                       <- 202 state=awaiting_button
                                                 OLED: "CODE 587 673" / "Mac OK? Press knob"
 UI: "Code accepted. Press the VYNL knob."       knob press (only accepted after a
                                                 valid confirm_r) -> store record in NVS
 GET /api/pair/status?pairing_id=... (500 ms poll)
                       <- 200 state=paired, confirm=confirm_d
 verify confirm_d, write pairing.json            OLED: "PAIRED" 3 s, window closes
```

Computations (exact byte strings, `||` = concatenation):

```
Z         = (Y_peer ^ x_self mod p) as 256 bytes BE
commit    = HMAC-SHA256(key=Nd, "VYNL-pair-commit-v1" || Y_d || Y_r)
TH        = SHA-256("VYNL-pair-v1" || device_id || receiver_id || Y_r || Y_d || Nr || Nd)
SAS       = uint32_be(SHA-256("VYNL-pair-sas-v1" || TH)[0:4]) mod 1000000, shown as 6 digits
            (OLED groups as "ddd ddd"; desktop accepts with or without the space)
K         = HKDF-SHA256(IKM=Z, salt=Nr || Nd, info="VYNL-pair-key-v1" || TH, L=32)
confirm_r = HMAC-SHA256(K, "VYNL-pair-confirm-receiver-v1" || TH)
confirm_d = HMAC-SHA256(K, "VYNL-pair-confirm-device-v1" || TH)
```

Derived per-receiver keys (computed at load; only `K` is stored):

```
K_udp    = HMAC-SHA256(K, "VYNL-udp-v1")        HELLO/ACK v2 tags
K_audio  = HMAC-SHA256(K, "VYNL-audio-v1")      optional audio tags
bearer   = hex(HMAC-SHA256(K, "VYNL-http-bearer-v1"))   64 lowercase hex chars
fingerprint = hex(SHA-256(K))[0:16]             the ONLY key-derived value that may be logged/displayed
```

Why this resists offline brute force: `K` depends on the DH secret `Z`, which
a passive observer cannot compute; the SAS is a function of public values
only and is never secret, so there is nothing to brute-force offline. An active
MITM must commit (as "device") to `Nd` before it learns the Mac's `Nr`, and the
real device commits before learning the MITM's `Nr'`, so the MITM cannot steer
the two SAS values to collide; success probability is 10^-6 per attempt.

Device pairing session state machine:

| State | Event | Next |
|---|---|---|
| `closed` | OLED Pair Receiver | `open` (precompute `x_d`, `Y_d`) |
| `open` | valid `/begin` | `committed` |
| `committed` | valid `/nonce` (same pairing_id) | `sas_shown` |
| `sas_shown` | valid `/confirm` | `awaiting_button` |
| `sas_shown` | bad `/confirm` | `failed` (window closes) |
| `awaiting_button` | knob press | `paired` (write NVS record, then report) |
| any non-terminal | `/cancel`, OLED Back, or window timeout | `cancelled` / `expired` |
| `paired`/`failed`/`cancelled`/`expired` | — | `closed` after 5 s (status remains queryable by `pairing_id` until next window) |

In `sas_shown` the knob press is ignored (OLED keeps "Type code on Mac").
`/begin` while not `open` -> 409 `pairing_busy` (or `pairing_window_closed`).
Re-pairing an already-known `receiver_id` replaces that record.

### 2.4 Credential storage

Device NVS (`Preferences`, namespace `vynl_pair`):

| Key | Type | Content |
|---|---|---|
| `dev_id` | blob 16 | `device_id` |
| `count` | u8 | number of valid records (0..4) |
| `r0`..`r3` | blob 81 | `receiver_id[16] || K[32] || name[32] (ASCII, NUL padded) || flags[1]` (flags bit0 = valid) |

- Write only on pair / forget (never per HELLO); RAM caches derived keys and
  per-record replay state (`last_instance`, `last_counter`, never persisted).
- Never print keys, `Z`, `x_d`, tokens or the SAS to Serial. Serial may print
  `PAIR window open`, `PAIR ok slot=N fp=<fingerprint>`, `PAIR fail reason=...`.
- **Pairing reset**:
  - OLED **Settings > Pairing > Forget All**: confirm screen "Press again to
    forget N receivers" (second press within 3 s). Clears `r0..r3`, `count=0`.
    Device returns to open mode immediately (current lease is dropped).
  - **Boot recovery**: hold the encoder button through boot for 5 s ->
    OLED `PAIRING RESET` -> same as Forget All. Wi-Fi credentials untouched.
  - HTTP `POST /api/pair/forget` (authenticated, §8).

Desktop `~/Library/Application Support/VYNL/pairing.json`:

```json
{
  "version": 1,
  "device_id": "101112131415161718191a1b1c1d1e1f",
  "receiver_id": "a0a1a2a3a4a5a6a7a8a9aaabacadaeaf",
  "receiver_name": "Studio's MacBook Pro",
  "key": "<64 hex>",
  "paired_at": "2026-11-30T12:00:00Z",
  "last_ip": "192.168.1.50"
}
```

- Directory mode 0700, file mode 0600. Write atomically:
  `os.open(tmp, O_WRONLY|O_CREAT|O_TRUNC, 0o600)`, write, `fsync`,
  `os.replace(tmp, final)`. On load, if mode is wider than 0600, `chmod` it and
  log a warning (no secrets in the log).
- One device pairing per desktop in v0.14. The terminal receiver reads the same
  file (read-only) when present; `--pairing PATH` overrides; `--open` forces
  open mode (v2 unauthenticated / v1 fallback) regardless.
- Never log `key` or `bearer`; diagnostics show `fingerprint` only.
- macOS Keychain storage is out of scope for v0.14.

### 2.5 Authorization rules (device)

`paired_mode := count >= 1`. Open mode := `count == 0`.

| Input | Open mode | Paired mode |
|---|---|---|
| HELLO v1 (12 bytes) | accepted (exact v1 behavior, 12-byte ACK) | **dropped silently**, `hello_rejected_v1++` |
| HELLO v2, `receiver_id` all zero | accepted, untagged ACK, no challenge | ACK `UNAUTHORIZED` (untagged, rate-limited), `hello_rejected++` |
| HELLO v2, nonzero unknown `receiver_id` | accepted as open (tag ignored) | ACK `UNAUTHORIZED` |
| HELLO v2, known id, bad tag | n/a | ACK `UNAUTHORIZED` |
| HELLO v2, known id, good tag, challenge not current/previous | n/a | ACK `CHALLENGE` (tagged), no lease change |
| HELLO v2, known id, good tag, good challenge, replayed counter | n/a | dropped silently, `hello_replays++` |
| HELLO v2, all checks pass | n/a | lease logic -> `OK` or `BUSY` (tagged) |
| Mutating HTTP | no auth | `Authorization: Bearer <bearer>` of any valid record, else 401 |
| `GET /api/status`, `GET /` | open | open (read-only, contains no secrets or receiver names) |
| Pairing endpoints | window-gated only | window-gated only |

Replay check (per record, RAM): accept iff `instance_token != last_instance` or
`counter > last_counter`; then store both. Challenge: 8 random bytes, rotated
every `CHALLENGE_ROTATE_MS` and at boot; the device accepts the current and the
immediately previous challenge. New instance tokens are thus still bound to a
challenge from the last <= 60 s, and lease takeover from a different IP is
limited by `LEASE_TAKEOVER_MS`.

`UNAUTHORIZED` replies: at most one per source IP per `REJECT_REPLY_MIN_MS`
(table of 8 IPs, LRU); ACK size equals HELLO size, so there is no amplification.

### 2.6 Home Assistant

- `GET /api/status` stays open, so the REST sensors need no secret.
- `rest_command` entries add a header from `secrets.yaml`. The desktop UI offers
  **"Copy Home Assistant token"** which copies `Bearer <bearer>` (the token of
  the desktop's own pairing; forgetting the Mac's pairing also revokes HA).
- `home_assistant/vynl.yaml` MUST be updated as follows (state sensor uses the
  new `state` field with fallback for old firmware):

```yaml
# secrets.yaml:   vynl_authorization: "Bearer <64-hex token from the VYNL Mac app>"
rest:
  - resource: http://vynl.local/api/status
    scan_interval: 5
    timeout: 2
    sensor:
      - name: VYNL State
        unique_id: vynl_state
        value_template: >-
          {{ value_json.state if value_json.state is defined else
             ('streaming' if value_json.streaming else
              'receiver_ready' if value_json.receiver else
              'idle' if value_json.wifi else 'offline') }}
        json_attributes: [version, ip, mode, gain_q15, gain_db, fps, left_peak, right_peak,
                          capture_drops, network_drops, i2s_errors, uptime_s, format, paired]
      # (existing WiFi signal sensor and binary sensors unchanged)
rest_command:
  vynl_start_stream:
    url: http://vynl.local/api/stream/start
    method: post
    timeout: 3
    headers:
      Authorization: !secret vynl_authorization
  # identical `headers:` block on vynl_stop_stream, vynl_normal_mode, vynl_raw_mode
```

In open mode the header is ignored by the device, so the same package works in
both modes. `format` and `paired` are top-level aliases added for HA (§8.3).

---

## 3. Wire formats

### 3.1 Version selection

- Device implements v1 and v2 simultaneously on UDP 5004. Dispatch on length and
  version: 12 bytes + `VYHL` + version 1 -> v1; 56 bytes + `VYHL` + version 2 ->
  v2; anything else dropped (`hello_invalid++`).
- **Paired desktop**: sends v2 only.
- **Unpaired desktop**: sends v2 (all-zero `receiver_id`, zero tag). If no valid
  ACK of any kind arrives within `V1_FALLBACK_AFTER_S` while discovering, it
  alternates v2 and v1 HELLOs (same port and `instance_token`) until the first
  valid ACK; it then locks to that ACK's version for this peer (a v2 ACK always
  wins; once a v2 ACK is seen, stop sending v1). This finds v0.13 devices, which
  ignore 56-byte HELLOs.
- Audio packet version equals the lease's HELLO version.

### 3.2 HELLO v2 (desktop -> device), 56 bytes

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | ASCII `VYHL` |
| 4 | 1 | version = 2 |
| 5 | 1 | `caps` receiver capability bits (below) |
| 6 | 2 | receiver UDP port, BE (must equal UDP source port; 1024..65535) |
| 8 | 4 | `instance_token`, BE, random nonzero per receiver process start |
| 12 | 16 | `receiver_id` (all zero = unauthenticated/open) |
| 28 | 4 | `counter`, BE, starts at 1 per `instance_token`, +1 per HELLO sent, never reused |
| 32 | 8 | `challenge` echo: last challenge received in a valid ACK from this device; all zero if none |
| 40 | 16 | `tag` = HMAC-SHA256(K_udp, bytes[0:40])[0:16]; all zero when `receiver_id` is zero |

`caps` bits (device MUST ignore unknown bits; receiver MUST send unknown as 0):

| Bit | Name | Meaning |
|---|---|---|
| 0 | `CAP_S24` | receiver wants format 2 (S24LE). Set only if the user enabled 24-bit (default off) |
| 1 | `CAP_AUDIO_TAG` | receiver wants per-packet audio tags (default off; honored only for authenticated leases) |
| 2 | `CAP_CONTROL` | receiver implements speaker/now-playing control (§4); informational |
| 3-7 | reserved | 0 |

### 3.3 ACK v2 (device -> desktop), 56 bytes

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | ASCII `VYOK` |
| 4 | 1 | version = 2 |
| 5 | 1 | `status`: 0 `OK`, 1 `CHALLENGE`, 2 `BUSY`, 3 `UNAUTHORIZED` |
| 6 | 2 | port echo, BE |
| 8 | 4 | `instance_token` echo, BE |
| 12 | 1 | granted format: 1 = S16LE, 2 = S24LE; 0 when status != OK |
| 13 | 1 | `dev_flags` (below) |
| 14 | 2 | `ctl_seq`, BE: increments on every speaker selection / control change (§4); 0 when untagged |
| 16 | 4 | `boot_id`, BE: random nonzero per device boot |
| 20 | 4 | current stream `session` for this lease, BE; 0 if not streaming |
| 24 | 4 | `counter` echo of the HELLO being answered, BE |
| 28 | 8 | current device `challenge` (zero in open mode and in `UNAUTHORIZED`) |
| 36 | 4 | reserved, zero (covered by tag) |
| 40 | 16 | `tag` = HMAC-SHA256(K_udp, bytes[0:40])[0:16]; all zero if untagged |

`dev_flags`: bit0 `DEV_PAIRED` (device has >= 1 record), bit1 `AUDIO_TAG`
(granted for this lease), bit2 `STREAM_REQUESTED`, bit3 `STREAMING` (sending to
this lease), bit4 `PAIR_WINDOW_OPEN`, bits 5-7 zero.

Tagged ACKs: `OK`, `CHALLENGE`, `BUSY` for an authenticated receiver.
Untagged ACKs: all open-mode ACKs and every `UNAUTHORIZED`. In `UNAUTHORIZED`,
`boot_id`, `session`, `ctl_seq` and `challenge` are zero (no information leak).

Desktop ACK validation (all must hold, else count `invalid` and ignore):
1. Length 56, magic `VYOK`, version 2, source port 5004, port and token echo
   match ours, `--device` IP match if given.
2. If paired: status != `UNAUTHORIZED` requires a valid tag under our `K_udp`.
   Untagged `UNAUTHORIZED` is accepted only as a diagnostic (feeds
   `not_authorized` counter; never updates peer/lease). Untagged non-UNAUTHORIZED
   ACKs feed `device_unpaired` detection only.
3. `counter` echo must be <= our current counter and > the highest echo already
   accepted (drops reordered/replayed ACKs).
4. If unpaired: untagged ACK accepted; `DEV_PAIRED=1` with `UNAUTHORIZED`
   means "this VYNL is paired with other receivers" -> UI hint "Pair this Mac".

v1 ACK validation is unchanged (12 bytes, all fields echo).

### 3.4 Audio packets

v1 (lease version 1): exactly as `PROTOCOL.md`, 984 bytes, format 1. Unchanged.

v2 (lease version 2): same 24-byte header layout, with:

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | ASCII `VYNL` |
| 4 | 1 | version = 2 |
| 5 | 1 | channels = 2 |
| 6 | 1 | format: 1 = S16LE, 2 = S24LE packed |
| 7 | 1 | header length = 24 |
| 8 | 4 | session, BE |
| 12 | 4 | capture block sequence, BE (unchanged semantics) |
| 16 | 4 | rate 48000, BE |
| 20 | 2 | frames 240, BE |
| 22 | 2 | `pkt_flags`, BE: bit0 `TAG` = 8-byte audio tag trailer present; others 0 |
| 24 | N | payload: format 1 N = 960; format 2 N = 1440 |
| 24+N | 8 | optional tag (only if `TAG`) |

Sizes: S16 984 / 992 tagged; S24 1464 / 1472 tagged. UDP+IPv4 overhead 28 bytes
gives 1012 / 1020 / 1492 / 1500, all within a 1500-byte MTU (1472 is the
largest unfragmented UDP payload). Receivers MUST `recvfrom(2048)`.

Receiver validation: exact expected length for (format, flags); header fields as
above; `format` and `TAG` must equal what the current lease granted (ACK byte 12
and `AUDIO_TAG` flag); source must equal `peer`; if tagged, verify the tag
before touching the jitter buffer. A new `session` is accepted only from a
packet that passes all checks (and, if tagged, a valid tag).

### 3.5 Per-packet audio authentication (negotiated, default OFF)

```
audio_tag = HMAC-SHA256(K_audio, header[0:24] || payload || instance_token(4, BE) || boot_id(4, BE))[0:8]
```

Granted only if: lease is authenticated (paired) **and** `CAP_AUDIO_TAG` is set.
Cost estimate on the C6: HMAC-SHA256 over ~1.5 KB is ~26 compression blocks;
with HW SHA and mbedTLS call overhead, expected 50-150 us per packet, i.e.
1-3 % of one core at 200 pps (software SHA would be ~2-4x). Python verification
at 200 pps is negligible. Default OFF because (a) audio is not confidential
anyway, (b) the only attack it stops is UDP source-spoofed audio injection on
the LAN, and (c) the sender path is timing-sensitive under Wi-Fi stalls. The
firmware MUST measure it: include the tag time in `maxProcessUs`. Desktop
setting: "Authenticate audio packets" (default off), only shown when paired.
The 64-bit tag gives 2^-64 forgery probability per packet; the inclusion of
`instance_token` and `boot_id` prevents replay across receiver restarts and
device reboots; within one lease, replayed packets are rejected as
late/duplicate by sequence, and an old-session replay is rejected by the
existing `old_sessions` list.

### 3.6 24-bit format (format 2)

- Payload: 240 frames x 2 channels x 3 bytes = 1440 bytes, interleaved
  `L0 R0 L1 R1 ...`, each sample signed 24-bit two's complement **little endian**
  (`b0 | b1<<8 | b2<<16`, sign bit 23) — identical byte order to the C6 DMA layout.
- Sample values per mode: NORMAL = `applyGainQ15(sample, gainQ15)` (already
  clamps to the 24-bit range and counts `digitalClip`); RAW = the captured
  24-bit sample unchanged; DIGITAL_ZERO = zero bytes.
- Capture, queueing (12 blocks), staleness (60 ms), sequence numbering, send
  retry, DSCP, and the 1-tick yield are identical for both formats. Only the
  packet build step differs. The packet buffer becomes
  `uint8_t packet[24 + 1440 + 8]`.
- Negotiation: format 2 is granted iff `CAP_S24` is set in a v2 HELLO. Default
  stays S16 because the receiver does not set `CAP_S24` unless the user enables it.
- Airtime: 2.34 Mbit/s payload vs 1.57 Mbit/s; same 200 pps. The UI should
  recommend S16 when RSSI < -75 dBm (status field `rssi`).
- Receiver playback: keep payload in wire format; open the output stream with
  `dtype="int24"` (PortAudio packed 24-bit) for format 2, `"int16"` for format 1;
  `SILENCE`, concealment fade, fade-in, output gain and WAV recording must use
  the sample width (2 or 3). The output stream is reopened only on a session
  change that changes format. Cast/now-playing paths that need S16 convert
  with round-to-nearest `>> 8` and saturation, mirroring `pcm16Unity`.

---

## 4. Speaker management

### 4.1 Mechanism decision: authenticated HTTP, with a UDP change hint

Chosen: the device holds the output list and a pending selection in RAM; the
desktop **publishes** the list with `POST /api/speakers`, **fetches** pending
selections with `GET /api/speakers`, and **reports** the result with
`POST /api/speakers/result`. To avoid polling latency, every tagged ACK carries
`ctl_seq` (2 Hz); the desktop fetches immediately when `ctl_seq` changes, plus a
backstop poll every 10 s (and every 2 s for v1 / untagged leases).

Why not a UDP control message: HTTP gives reliable request/response, an
existing auth scheme (bearer), easy evolution, and keeps control work out of
the priority-3 audio sender task. The ACK hint costs 2 bytes in a packet that
already exists. Median selection latency ~0.25 s + one HTTP round trip.

### 4.2 Data model

Output entry:

| Field | Type | Rules |
|---|---|---|
| `id` | string | <= 40 bytes, `[a-z0-9:_.-]`. Reserved: `local` (this Mac's default output through PortAudio), `system` (current macOS output route, e.g. an AirPlay device chosen in Sound settings). Cast: `cast:<uuid without dashes, lowercase>`; Cast group: `group:<uuid>` |
| `name` | string | sanitized: NFKD-normalize, drop combining marks, map remaining non-ASCII to `?`, collapse whitespace, strip, truncate to 24 bytes. Device re-validates (bytes outside 0x20..0x7E -> `?`, truncate) |
| `kind` | enum | `local`, `system`, `cast`, `cast_group` |
| `state` | enum | `idle`, `connecting`, `connected`, `failed`, `disconnected` |

- `cast_group` only if pychromecast reports `cast_info.cast_type == "group"`.
- At most `MAX_OUTPUTS` = 12 entries; the desktop orders: `local`, `system`,
  Cast devices by casefolded name, Cast groups by name; truncate beyond 12.
- Exactly one `active_id` (or empty if nothing plays).

### 4.3 Flow

1. Desktop publishes the list on any change and at least every 30 s. Device
   drops the list (OLED: `MAC NOT CONNECTED`) if not refreshed within
   `SPEAKER_LIST_TTL_MS`.
2. OLED **Speakers > Select Speaker** lists `local`/`system`/`cast` entries;
   **Speakers > Groups** lists `cast_group` entries. Row format:
   `>` cursor, `*` active, suffix `..` connecting / `!` failed. Encoder scrolls,
   press selects, `Back` row last.
3. On press the device creates `selection = {request_id, output_id, status:
   "pending", created_ms}`; `request_id` = previous + 1 (start at 1 each boot;
   uniqueness scope is `(boot_id, request_id)`); `ctl_seq++`. A newer selection
   replaces an unfinished older one (the older result is then rejected as stale).
   OLED: `SWITCHING...` / name.
4. Desktop sees `ctl_seq` change, `GET /api/speakers`, and if
   `(boot_id, request_id)` is not in its applied set, applies it **once**, adds
   it to the set (bounded to last 32), and `POST /api/speakers/result`.
   Selecting the already-active output reports `connected` immediately.
   Unknown `output_id` -> `failed`, message `unknown output`.
5. Device: matching `request_id` -> status = result, OLED shows `CONNECTED` /
   `FAILED: <message>` for 3 s, `ctl_seq++`. No result within
   `SELECTION_TIMEOUT_MS` -> status `timeout`, OLED `NO RESPONSE FROM MAC`.
6. Desktop then republishes the list with updated `active_id` / states.
   Selections made in the desktop UI simply republish the list.

---

## 5. Now playing

`POST /api/now-playing` (authenticated in paired mode), form fields:

| Field | Type | Notes |
|---|---|---|
| `title` | string <= 95 bytes | required unless `clear=1`; sanitized like names (ASCII, `?`) |
| `artist` | string <= 63 bytes | optional |
| `duration` | int seconds 0..65535 | 0 = unknown |
| `elapsed` | int seconds 0..65535 | legacy; used only if `position_ms` absent |
| `position_ms` | int 0..4294967295 | playback position of the audio **currently audible** at send time |
| `playing` | `0`/`1`, default `1` | `0` freezes the OLED clock |
| `clear` | `1` | clears now playing (`valid=false`) |

Device semantics: on receipt store `position_ms` (or `elapsed*1000`) and
`anchor_ms = millis()`. The OLED shows
`shown_ms = position_ms + (playing ? millis() - anchor_ms : 0)`, clamped to
`duration*1000` when duration > 0. HTTP latency (<50 ms on LAN) is ignored. If
`playing=1` and no update for `NOW_PLAYING_TTL_MS`, the device marks it invalid.
`NowPlayingInfo` gains `uint32_t positionMs, anchorMs; bool playing`.

Desktop sends: on track change, on play/pause change, when its own position
differs from the device extrapolation by > 1500 ms (seek/correction), and as a
keep-alive every 15 s (replacing the current 2 s spam). Response
`{"ok":true}`; errors 400 `title_required`, 401.

---

## 6. Latency profiles and drift

### 6.1 Profiles (desktop `settings.json` key `latency_profile`)

| Profile id | Label | Start target | Max adaptive target | Capacity | Silence reset |
|---|---|---|---|---|---|
| `low` | Low latency | 150 ms (30 blocks) | 250 ms | 400 ms | 0.75 s |
| `balanced` (default) | Balanced | 300 ms (60 blocks) | 450 ms | 650 ms | 0.75 s |
| `max` | Max stability | 450 ms (90 blocks) | 600 ms | 900 ms | 0.75 s |

- Underflow growth: +20 ms (4 blocks) per real underflow, up to max adaptive.
- Decay: -5 ms after 60 s without underflow and 60 s since last change, down to
  start target (existing behavior).
- Changing the profile resets the jitter buffer (brief silence).
- Terminal receiver: `--latency-profile {low,balanced,max}`; `--latency-ms`
  remains and overrides the start target (80..600).

### 6.2 Drift handling (replaces multi-block trimming as the normal path)

Restructure playout as a **frame FIFO**: the callback must deliver exactly 240
frames; it pulls frames from a small FIFO, refilled one packet (or one
concealment block) at a time from the jitter buffer.

1. Level: `level_frames = span_blocks * 240 + fifo_frames`, sampled every
   callback. Filter: EMA with `alpha = 1/2000` (tau ~ 10 s at 200 Hz). Before
   10 s of continuous playout, do not correct.
2. Error: `e_ms = level_ms_filtered - target_ms`.
3. Hysteresis controller:
   - Start dropping when `e_ms > +10`; stop when `e_ms < +2.5`.
   - Start inserting when `e_ms < -10`; stop when `e_ms > -2.5`.
   - While active, apply **one frame correction per 100 ms** (10 frames/s =
     ~208 ppm capacity; crystals are typically within +-100 ppm combined).
4. Drop one frame: replace frames `i-1, i` with their average (one frame
   shorter). Insert one frame: insert the average of frames `i, i+1` between
   them. Use `i = 120` of the block being emitted (mid-block, away from
   concealment fades). Never correct during a concealed or fade-in block.
5. Safety net only: if `span > capacity - 4` blocks, perform the old trim to
   `target + 4` and count `hard_trims` (should stay 0 in normal operation).
6. Diagnostics: `drift_drops`, `drift_inserts`, `drift_ppm_est` (= corrections
   per second / 48000 x 1e6, signed, EMA), `hard_trims`, plus existing
   `clock_ppm` from arrival timing.

---

## 7. Gain staging and diagnostics

### 7.1 Policy

- Firmware NORMAL default **0 dB** (Q15 32768); cycle 0 -> +3 -> +6 -> -3 -> -6
  -> 0 (already in `config.h`). RAW = exact unity. DIGITAL_ZERO = zeros.
  Firmware gain is applied in the 24-bit domain for both S16 and S24 output.
  NORMAL gain is RAM-only (resets to 0 dB on boot) in v0.14.
- New authenticated endpoint `POST /api/gain` form `db` in {`-6`,`-3`,`0`,`3`,`6`}.
- Desktop output gain default **0 dB**; steps {-6, -3, 0, +3, +6}; **+9 dB is
  removed** (stored +9 migrates to +6). At 0 dB and below the desktop applies
  no limiter; above 0 dB the existing peak-safe gain reduction may engage and
  is counted.
- No new DSP on the ESP32 (no limiter/compressor/gate/AGC/resampler).

### 7.2 Where each metric is computed

| Metric | Computed in | Window | Exposed as |
|---|---|---|---|
| ADC peak per channel (24-bit counts and dBFS) | capture task (`audio.cpp`) | 1 s | status `audio.peak_dbfs`, `left_peak`/`right_peak` (legacy counts), Serial AUDIO `peak=` |
| ADC RMS per channel (dBFS) | capture task | 1 s | `audio.rms_dbfs`, Serial `rms=` |
| DC offset per channel (mean, counts) | capture task: add `int64` per-channel sum | 1 s | `audio.dc_offset`, Serial `dc=L/R` |
| Balance `20*log10(rmsL/rmsR)` | capture task snapshot (computed at snapshot, not per sample) | 1 s | `audio.balance_db` (null if either rms < 100 counts) |
| Headroom `-max(peak_dbfs)` | snapshot | 1 s | `audio.headroom_db` |
| ADC near-full-scale samples (`|s| >= 8346664`, ~-0.04 dBFS) | **capture task, all blocks** (moved from sender so it counts while idle too) | cumulative + last 1 s | `audio.adc_near_fs_total`, `audio.adc_near_fs_1s`, Serial `adcNearFS=` |
| Digital clip (post-gain clamp) | sender (only blocks actually sent) | cumulative | `audio.digital_clip_total`, Serial `digitalClip=` |
| Output peak after conversion | sender | per block | `stream.output_peak` (counts in the stream format) |
| Desktop input peak dBFS, output clip count (post-gain samples at full scale), limiter engagements | desktop audio callback (counters only) | cumulative + 1 s | desktop diagnostics panel; terminal report `OutClip=`, `Limiter=` |

dBFS reference: 8388608 counts (24-bit) = 0 dBFS. Silence (peak 0) -> `-120.0`.
Serial AUDIO line gains `dc=%ld/%ld bal=%.1f peakdB=%.1f/%.1f`; NET line gains
`ver=%u auth=%u fmt=%s tag=%u rej=%lu chal=%lu replay=%lu`.

Desktop diagnostics panel shows: connection state, ACK age, device IP, auth
(`Paired fp=xxxxxxxx` or `Open`), format, packets/s (last 1 s), loss (last
10 s), buffer/target, profile, drift ppm and corrections, output clips, plus
device `audio.*` fields polled from `GET /api/status` every 2 s while open.

---

## 8. HTTP API

### 8.1 Conventions

- Port 80, `vynl.local` via mDNS (unchanged). Requests with bodies use
  `application/x-www-form-urlencoded` (ESP `WebServer` parses these; no JSON
  parser on the device). Responses are `application/json`.
- Auth (paired mode only): `Authorization: Bearer <64 hex>`. Failure:
  401 `{"ok":false,"error":"unauthorized"}` + `WWW-Authenticate: Bearer realm="VYNL"`.
- Errors: `{"ok":false,"error":"<code>"}`. Codes: `bad_request` (400),
  `title_required` (400), `unauthorized` (401), `not_found` (404),
  `receiver_not_found` (409), `pairing_window_closed` (409), `pairing_busy` (409),
  `pairing_full` (409), `bad_state` (409), `stale_request` (409),
  `confirm_failed` (403), `unknown_pairing` (404), `too_large` (413, body > 4 KB).
- CORS: keep `Access-Control-Allow-Origin: *` on GET only. Do **not** answer
  `OPTIONS` preflights, so browsers cannot send `Authorization` cross-origin;
  remove the header from mutating responses.
- The `/` dashboard gets a token field (kept in `sessionStorage`) whose value is
  sent as the bearer header when present.

### 8.2 Endpoint table

| Method & path | Auth (paired) | Request fields | Success response |
|---|---|---|---|
| `GET /` | open | — | HTML dashboard |
| `GET /api/status` | open | — | §8.3 |
| `POST /api/stream/start` | bearer | — | `{"ok":true,"stream_requested":true}`; 409 `receiver_not_found` |
| `POST /api/stream/stop` | bearer | — | `{"ok":true,"stream_requested":false}` |
| `POST /api/mode/normal` `raw` `zero` | bearer | — | `{"ok":true,"mode":"NORMAL"}` |
| `POST /api/gain` | bearer | `db` | `{"ok":true,"gain_db":3,"gain_q15":46341}` |
| `POST /api/now-playing` | bearer | §5 | `{"ok":true}` |
| `POST /api/led/purple` | bearer | — | unchanged |
| `POST /api/speakers` | bearer | `rev` (u32), `active` (id or empty), `n` (0..12), `id0..id11`, `name0..`, `kind0..`, `state0..` | `{"ok":true,"rev":N,"count":n}` |
| `GET /api/speakers` | bearer | — | below |
| `POST /api/speakers/result` | bearer | `request_id`, `status` (`connected`/`failed`), `message` (<= 32 ASCII) | `{"ok":true}`; 409 `stale_request` |
| `POST /api/pair/begin` | window | `receiver_id` (32 hex), `receiver_name` (<= 32 bytes), `pub` (512 hex) | `{"ok":true,"pairing_id":"..16hex..","device_id":"..32hex..","pub":"..512hex..","commit":"..64hex..","dh_group":14}` |
| `POST /api/pair/nonce` | window | `pairing_id`, `nonce` (32 hex) | `{"ok":true,"nonce":"..32hex.."}` |
| `POST /api/pair/confirm` | window | `pairing_id`, `mac` (64 hex = confirm_r) | 202 `{"ok":true,"state":"awaiting_button"}`; 403 `confirm_failed` |
| `GET /api/pair/status?pairing_id=` | window | — | `{"ok":true,"state":"awaiting_button"}` or `{"ok":true,"state":"paired","confirm":"..64hex..","slot":0}` or `state` in `failed`/`cancelled`/`expired` |
| `POST /api/pair/cancel` | window | `pairing_id` | `{"ok":true}` |
| `POST /api/pair/forget` | bearer | `scope` = `self` (default) or `all` | `{"ok":true,"remaining":n}`; `self` removes the record whose bearer authenticated |

In open mode every bearer-protected endpoint works without a header (and
ignores one if present). `POST /api/pair/forget` in open mode returns
`{"ok":true,"remaining":0}`.

`GET /api/speakers` response:

```json
{"ok":true,"boot_id":"cafebabe","ctl_seq":7,"rev":12,"age_ms":4200,"active_id":"local",
 "outputs":[{"id":"local","name":"MacBook Pro Speakers","kind":"local","state":"connected"},
            {"id":"cast:3f2a...","name":"Kitchen speaker","kind":"cast","state":"idle"}],
 "selection":{"request_id":5,"output_id":"cast:3f2a...","status":"pending","age_ms":300}}
```

`selection` is `null` when none exists; terminal statuses (`connected`, `failed`,
`timeout`) remain visible for 10 s after completion.

### 8.3 `GET /api/status` (extended, `api: 2`)

All legacy top-level fields are retained with identical names, types, and
meaning (HA compatibility). Firmware builds this with `snprintf` into a static
2048-byte buffer (not on the loop stack); keep the body under 2 KB.

```json
{
  "name": "VYNL", "version": "0.14.0", "api": 2,
  "state": "streaming",
  "wifi": true, "rssi": -61, "ip": "192.168.1.40", "uptime_s": 3600,
  "i2s": true, "fps": 48000.0,
  "streaming": true, "stream_requested": true, "receiver": true,
  "mode": "NORMAL", "gain_q15": 32768, "gain_db": 0,
  "left_peak": 1048576, "right_peak": 1032192,
  "capture_drops": 0, "network_drops": 0, "i2s_errors": 0,
  "led_red": true, "led_blue": true, "led_red_pin": true, "led_blue_pin": true,
  "format": "s16", "paired": true,
  "device_id": "101112131415161718191a1b1c1d1e1f", "boot_id": "cafebabe",
  "transport_error": false,
  "pairing": {"paired": true, "receivers": 1, "max_receivers": 4,
              "window_open": false, "window_remaining_s": 0},
  "lease": {"active": true, "ip": "192.168.1.50", "port": 5004, "hello_version": 2,
            "authenticated": true, "slot": 0, "caps": 4, "audio_tag": false,
            "hello_age_ms": 180, "max_hello_gap_ms": 1020},
  "stream": {"format": "s16", "session": "0badf00d", "packets": 720000, "pps": 200.0,
             "drops": 0, "send_failures": 0, "stale_drops": 0, "retries": 0,
             "recovered": 0, "queue_high_water": 1, "max_process_us": 310,
             "max_send_us": 900, "output_peak": 4096, "session_starts": 1},
  "audio": {"peak_dbfs": [-18.1, -18.2], "rms_dbfs": [-31.0, -31.4],
            "headroom_db": 18.1, "dc_offset": [-212, 140], "balance_db": 0.4,
            "adc_near_fs_1s": 0, "adc_near_fs_total": 0, "digital_clip_total": 0,
            "overflows": 0, "queue_drops": 0, "timeouts": 0},
  "security": {"hello_rejected": 0, "hello_rejected_v1": 0, "hello_replays": 0,
               "challenges_sent": 3, "hello_invalid": 0},
  "speakers": {"count": 3, "active_id": "local", "ctl_seq": 7, "pending": false,
               "list_age_ms": 4200},
  "now_playing": {"valid": true, "title": "Song", "artist": "Artist",
                  "position_ms": 61200, "duration_s": 215, "playing": true}
}
```

Field rules:

| Field | Type / values |
|---|---|
| `api` | int, 2 for v0.14 (absent = v0.13 or older) |
| `state` | one of `error, wifi_setup, wifi_connecting, wifi_lost, streaming, stream_paused, receiver_ready, idle` (§1.3) |
| `gain_db` | int, the stored NORMAL gain in dB (-6, -3, 0, 3, 6); reported in every mode — `mode` says whether it applies |
| `format`, `stream.format` | `"s16"` or `"s24"` for the current/last lease; `"s16"` if none |
| `paired` | bool, alias of `pairing.paired` |
| `lease.*` | present always; when `active=false`, other fields are `null` except `max_hello_gap_ms` |
| `lease.ip` | lease IP only (never a receiver name) |
| `audio.balance_db` | number or `null` |
| `now_playing.position_ms` | extrapolated as in §5; `title`/`artist` already sanitized; may be omitted (`"valid":false`) |
| hex ids | lowercase hex strings; `session` "00000000" when not streaming |

Never included: keys, bearer tokens, fingerprints, receiver names, SAS,
`pairing_id`.

---

## 9. Test vectors

Generated by Appendix A with Python 3 stdlib. Implementations MUST reproduce
these bytes exactly. The HKDF implementation was self-checked against RFC 5869
test case 1.

### 9.1 Pairing (group 14, g = 2)

```
device_id   = 101112131415161718191a1b1c1d1e1f
receiver_id = a0a1a2a3a4a5a6a7a8a9aaabacadaeaf
x_r (32 B)  = 9ce4ebc92396fd087da304cdaa8505fe4d31356bcaf2e42131a56b4cca482074   (= SHA-256("vynl test receiver private"))
x_d (32 B)  = a55fb6a8cfd1e78d10fc26cbbfb83e4319363aa2b6f3d71833cbef485f049a09   (= SHA-256("vynl test device private"))
Nr          = 202122232425262728292a2b2c2d2e2f
Nd          = 303132333435363738393a3b3c3d3e3f
Y_r (256 B) =
18cab659e7f922986ad2b52b001199dea6fcca3d70426be93a03c8185a88078c
defac2c54eec76176a879fdff83600718cb719d885d494dae461dad0610fac1a
22fb45d8ad6973837fb68b51e5c8ff6449ca4d3448f10a42776bf5fa9760c5ee
38d836687490279bf213b7913ecdc4bdfd768b6252469d0cba041975b054d124
03f2ac6caf4023b5d421ef53001c922b8a222bf71793a5893d9c38e5e7d6e86d
496e0d76a3b738690384d485702b3918cc2e183414e07cdb476453b2c978ac4e
3dec5739c2cb985aafcf43be91d1ec8148a76ab08995d8162515701683028ed9
cf7f5a4dcb5a5c8bd0f1cfac023eecc55a96d2750fb8f4e227b4dda0f7a0bfdc
Y_d (256 B) =
1088000e051d1b4a167983fe2530cbe479dd8c6e8be9ba61eac48088a5131cbe
daf679fd62dab52b5f3fb597b142f45e8815d7bb6746f2c8be2f97aea52614e3
29e3ac3ed927b3289fcb71c0fddf486fac7348d4a3b2e984734d4aa311e9c03a
dcd8b3c9368dce8ffeb12f34b5669d60678a51639e296035f726e4d8aef194d9
2ef0f8bcab967ab0e1f3325313b3b9539977b59881c8297fde04abbc7016670b
e25719cab5f943b91c616fb93cd229224da63855f052b45d39c48752416d701a
473b5dc0e32db0be992c6914dfb2d9501bb30e2369b38c7d9fb59917fa054ada
a5b9085b1c440994ab77221e91393a222ae543d8f0c994d1e4a8bb800d3d64ca
SHA-256(Z)  = ebdeb30eb73e6dd40aff11b969c8a82c307db2a90017c18a5084857408071b07
commit      = 0802c295f7c6abe6e1e9f8954786a04de31bb2fdc13752a035d001facea785b9
TH          = b96995e8afb7a65c9e056f55a726171a3f2ddd8927e96968c6d35777310dc163
SAS         = 587673            (OLED "587 673")
K           = 9d981a2ea6d23bfa7e4da2292d2560cd0d71068b34f5c6c22eea858dca38bde5
confirm_r   = 6947c9780d7f214efb6d75a59ad9d4cc05a4595812d9bccc7aee05a5c0b04300
confirm_d   = c8e745cfc912d9ab9718949dd9ad2e97050fe99c733b7e0effaf1c4d4f1d9210
K_udp       = f7187c68bdf0707b387f4109ce01216956ccc1b04b96494dad94dc9ebc58b740
K_audio     = fc56c3ba729b3a4ed7bea2cd6d96f979695729b94896918c1608ad1cfa1e4395
bearer      = 6a8628f06ed40524e66bf1d6f01752de84f802d69f429851d76a4f8343520776
fingerprint = 68e701848646ecb4
```

### 9.2 Fixed key K = 000102...1f (for packet tests)

```
K_udp       = 3138ab5651975bc427a5a3b43f942e09fc05be08ce4401dcf68fe05709d8ba00
K_audio     = 473dadc888958645715a89fefea9d111d4a17c18f445cd11a1d39be74c10cb3d
bearer      = a028461cb030266e037f517db6cd458ebbce6db109bc855212a879f3b10e111f
fingerprint = 630dcd2966c43366
```

### 9.3 HELLO v2 (caps = 0x03 S24+tag, port 5004, token 0x12345678, receiver_id a0..af)

First HELLO (counter 6, no challenge yet):
```
5659484c0203138c12345678a0a1a2a3a4a5a6a7a8a9aaabacadaeaf000000060000000000000000a03f151c97cad8c2ea01248032e84b12
```
Device answer: ACK `CHALLENGE` (format 0, flags 0x01 paired, ctl_seq 0, boot_id cafebabe,
session 0, counter echo 6, challenge 0102030405060708):
```
56594f4b0201138c1234567800010000cafebabe0000000000000006010203040506070800000000b346030ea42f6113d7b7e4720f026763
```
Next HELLO (counter 7, challenge 0102030405060708):
```
body (40) = 5659484c0203138c12345678a0a1a2a3a4a5a6a7a8a9aaabacadaeaf000000070102030405060708
tag  (16) = b291377375795d9dd51e10343c3ce56c
```
ACK `OK` (format 2, flags 0x0d = paired|stream_requested|streaming, ctl_seq 3, boot_id
cafebabe, session 0badf00d, counter echo 7, challenge 0102030405060708, reserved 0):
```
body (40) = 56594f4b0200138c12345678020d0003cafebabe0badf00d00000007010203040506070800000000
tag  (16) = 9fbe175d62ed8a0775446e7d482a0f1e
full      = 56594f4b0200138c12345678020d0003cafebabe0badf00d000000070102030405060708000000009fbe175d62ed8a0775446e7d482a0f1e
```
(Note `AUDIO_TAG` is not granted in this ACK although requested — a device MAY
decline; the receiver must follow the ACK.)

Open-mode HELLO v2 (caps 0x01, counter 1, zero id/challenge/tag):
```
5659484c0201138c123456780000000000000000000000000000000000000001000000000000000000000000000000000000000000000000
```

### 9.4 Audio v2

S24 untagged header (session 0badf00d, seq 42):
```
56594e4c020202180badf00d0000002a0000bb8000f00000
```
Payload frames 0..2 = (L +1193046, R -1193046), (L +8388607, R -8388608), (L -1, R +1), rest zero:
```
payload[0:18] = 563412 aacbed ffff7f 000080 ffffff 010000
SHA-256(full 1464-byte packet) = 3882b7bc8a47b2f5c206e8f0792602380c41668c3920bd04e537ae2cefb3cf3f
```
Same packet tagged (`pkt_flags` = 0x0001, K_audio from 9.2, instance 12345678, boot_id cafebabe):
```
header      = 56594e4c020202180badf00d0000002a0000bb8000f00001
audio tag   = 1f2d0bfadd91a174   (appended after payload; total 1472 bytes)
```
S16 v2 header for comparison: `56594e4c020201180badf00d0000002a0000bb8000f00000`.

---

## 10. Compatibility and scope

### 10.1 Backward-compatibility matrix

| Device | Desktop | Result |
|---|---|---|
| v0.13 | v0.13 / v1 terminal | unchanged v1 |
| v0.13 | v0.14 unpaired | v2 HELLOs ignored; after 2 s desktop alternates v1 and locks to v1; S16, no auth, no speaker/ctl hint (now-playing still works via legacy `elapsed`; extra form fields are ignored by old firmware) |
| v0.13 | v0.14 paired | no v2 ACK ever; desktop stays `discovering`; UI hint "VYNL firmware too old for pairing — update or Forget pairing" after 10 s |
| v0.14 open mode | v0.13 / v1 terminal | unchanged v1 (12-byte ACK, 984-byte audio); HTTP open |
| v0.14 open mode | v0.14 unpaired | v2 open lease; S16 or S24 by `CAP_S24`; no tags; ctl_seq hint is 0 (untagged) so speaker polling uses 2 s backstop |
| v0.14 open mode | v0.14 with stale pairing.json | untagged ACKs -> `error/device_unpaired` after 5 s; user re-pairs or forgets |
| v0.14 paired | v0.13 / v1 terminal | **rejected**: v1 HELLO dropped silently; legacy receiver never gets an ACK. Fallback: Forget All on device |
| v0.14 paired | v0.14 unpaired desktop | ACK `UNAUTHORIZED` -> UI "This VYNL is paired. Pair this Mac from VYNL Settings > Pairing" |
| v0.14 paired | v0.14 paired with this device | authenticated v2; optional S24 and audio tags |
| v0.14 paired | Home Assistant old package | status sensors work; `rest_command` calls get 401 until the `Authorization` header is added |

v1 is accepted **iff** the device has zero pairing records. The audio-packet
version always matches the lease HELLO version, so a v1 receiver can never be
sent a v2 packet.

### 10.2 Out of scope for v0.14

- Audio encryption / confidentiality; HTTPS/TLS on the device; encrypted NVS /
  flash encryption; macOS Keychain storage.
- More than one paired device per desktop; multi-receiver fan-out from the
  device; more than 4 paired receivers.
- Firmware-side Cast/AirPlay routing (the device only selects; the desktop routes).
- Enumerating individual AirPlay devices (only the current macOS route `system`).
- Persisting NORMAL gain, latency profile, or format choice on the device.
- Sample-rate conversion / continuous resampling (only single-frame drop/insert).
- Rotating `device_id`; per-HA tokens separate from the desktop pairing.
- IPv6, mDNS service advertisement for UDP discovery (broadcast HELLO remains).
- OTA firmware update.

---

## Appendix A. Reference vector script (stdlib Python 3)

Save anywhere and run with `python3 -I vectors.py`. A Python implementation
can import the helpers into tests; the firmware's host test can compare against
the printed values.

```python
"""VYNL v0.14 contract reference vectors (stdlib only)."""
import hashlib, hmac, struct, textwrap

P_HEX = (
 "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DD"
 "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
 "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
 "83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
 "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
 "15728E5A8AACAA68FFFFFFFFFFFFFFFF")
P = int(P_HEX, 16); G = 2

def H(*parts): return hashlib.sha256(b"".join(parts)).digest()
def mac(key, *parts): return hmac.new(key, b"".join(parts), hashlib.sha256).digest()
def hkdf(ikm, salt, info, length=32):
    prk = mac(salt, ikm); out = b""; t = b""; i = 1
    while len(out) < length:
        t = mac(prk, t, info, bytes([i])); out += t; i += 1
    return out[:length]
def i2b(x): return x.to_bytes(256, "big")
def hx(b): return b.hex()
def wrap(b): return "\n".join(textwrap.wrap(b.hex(), 64))

# RFC 5869 test case 1 self-check
assert hkdf(bytes.fromhex("0b"*22), bytes.fromhex("000102030405060708090a0b0c"),
            bytes.fromhex("f0f1f2f3f4f5f6f7f8f9"), 42).hex() == (
 "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865")

print("== Pairing ==")
device_id = bytes(range(0x10, 0x20)); receiver_id = bytes(range(0xA0, 0xB0))
x_r = int.from_bytes(H(b"vynl test receiver private"), "big")
x_d = int.from_bytes(H(b"vynl test device private"), "big")
Nr = bytes(range(0x20, 0x30)); Nd = bytes(range(0x30, 0x40))
Yr = pow(G, x_r, P); Yd = pow(G, x_d, P)
assert 1 < Yr < P - 1 and 1 < Yd < P - 1
Zr = pow(Yd, x_r, P); Zd = pow(Yr, x_d, P); assert Zr == Zd
Z = i2b(Zr)
commit = mac(Nd, b"VYNL-pair-commit-v1", i2b(Yd), i2b(Yr))
TH = H(b"VYNL-pair-v1", device_id, receiver_id, i2b(Yr), i2b(Yd), Nr, Nd)
sas = int.from_bytes(H(b"VYNL-pair-sas-v1", TH)[:4], "big") % 1000000
K = hkdf(Z, Nr + Nd, b"VYNL-pair-key-v1" + TH)
conf_r = mac(K, b"VYNL-pair-confirm-receiver-v1", TH)
conf_d = mac(K, b"VYNL-pair-confirm-device-v1", TH)
print("x_r =", hx(H(b"vynl test receiver private")))
print("x_d =", hx(H(b"vynl test device private")))
print("Y_r =\n" + wrap(i2b(Yr))); print("Y_d =\n" + wrap(i2b(Yd)))
print("SHA256(Z) =", hx(H(Z)))
print("commit =", hx(commit)); print("TH =", hx(TH)); print("SAS = %06d" % sas)
print("K =", hx(K)); print("confirm_r =", hx(conf_r)); print("confirm_d =", hx(conf_d))
for name, k in (("pairing K", K), ("fixed K", bytes(range(32)))):
    print(f"-- subkeys from {name}")
    print("K_udp =", hx(mac(k, b"VYNL-udp-v1")))
    print("K_audio =", hx(mac(k, b"VYNL-audio-v1")))
    print("bearer =", hx(mac(k, b"VYNL-http-bearer-v1")))
    print("fingerprint =", hx(H(k))[:16])

print("== HELLO v2 / ACK v2 with fixed K = 00..1f ==")
K0 = bytes(range(32)); K_udp = mac(K0, b"VYNL-udp-v1"); K_audio = mac(K0, b"VYNL-audio-v1")
hello_body = struct.pack("!4sBBHI16sI8s", b"VYHL", 2, 0x03, 5004, 0x12345678,
                         receiver_id, 7, bytes.fromhex("0102030405060708"))
assert len(hello_body) == 40
hello = hello_body + mac(K_udp, hello_body)[:16]
print("HELLO body =", hx(hello_body)); print("HELLO tag  =", hx(hello[40:])); print("HELLO (56) =", hx(hello))
hello0 = struct.pack("!4sBBHI16sI8s", b"VYHL", 2, 0x03, 5004, 0x12345678, receiver_id, 6, bytes(8))
print("HELLO first (counter 6, challenge 0) =", hx(hello0 + mac(K_udp, hello0)[:16]))
open_hello = struct.pack("!4sBBHI16sI8s", b"VYHL", 2, 0x01, 5004, 0x12345678, bytes(16), 1, bytes(8)) + bytes(16)
print("open-mode HELLO (56) =", hx(open_hello))
ack_body = (b"VYOK" + bytes([2, 0]) + struct.pack("!HI", 5004, 0x12345678) + bytes([2, 0x0D]) +
            struct.pack("!HIII", 3, 0xCAFEBABE, 0x0BADF00D, 7) + bytes.fromhex("0102030405060708") + bytes(4))
assert len(ack_body) == 40
ack = ack_body + mac(K_udp, ack_body)[:16]
print("ACK body =", hx(ack_body)); print("ACK tag  =", hx(ack[40:])); print("ACK (56) =", hx(ack))
chal_body = (b"VYOK" + bytes([2, 1]) + struct.pack("!HI", 5004, 0x12345678) + bytes([0, 0x01]) +
             struct.pack("!HIII", 0, 0xCAFEBABE, 0, 6) + bytes.fromhex("0102030405060708") + bytes(4))
print("ACK CHALLENGE (56) =", hx(chal_body + mac(K_udp, chal_body)[:16]))

print("== Audio v2 S24 ==")
def s24(v): return (v & 0xFFFFFF).to_bytes(3, "little")
frames = [(0x123456, -0x123456), (8388607, -8388608), (-1, 1)] + [(0, 0)] * 237
payload = b"".join(s24(l) + s24(r) for l, r in frames); assert len(payload) == 1440
hdr = b"VYNL" + bytes([2, 2, 2, 24]) + struct.pack("!IIIHH", 0x0BADF00D, 42, 48000, 240, 0)
pkt = hdr + payload; assert len(pkt) == 1464
print("header (untagged) =", hx(hdr)); print("payload[0:18] =", hx(payload[:18]))
print("SHA256(1464-byte packet) =", hx(H(pkt)))
hdr_t = hdr[:22] + struct.pack("!H", 1)
tag = mac(K_audio, hdr_t, payload, struct.pack("!II", 0x12345678, 0xCAFEBABE))[:8]
print("header (tagged) =", hx(hdr_t)); print("audio tag (8) =", hx(tag)); print("tagged length =", len(hdr_t + payload + tag))
hdr16 = b"VYNL" + bytes([2, 2, 1, 24]) + struct.pack("!IIIHH", 0x0BADF00D, 42, 48000, 240, 0)
print("S16 v2 header =", hx(hdr16))
```

## Appendix B. Work split guidance

- **Shared Python module** (recommended): `python_receiver/vynl_protocol.py`,
  stdlib only — constants, HELLO/ACK v1+v2 encode/decode/validate, audio
  v1/v2 parse (S16/S24, tag verify), HKDF, DH group 14, pairing client
  (`urllib`), `pairing.json` load/save (0600, atomic), `derive_state()`.
  Unit tests MUST assert every vector in §9. Both `vynl_receiver.py` and
  `vynl_now_playing.py` import it.
- **Firmware**: new `src/pairing.{h,cpp}` (NVS records, window, DH, HMAC,
  bearer check), `network_audio.cpp` (v2 HELLO/ACK, challenge, replay, caps,
  S24/tag packet build, `ctl_seq`), `integration_api.cpp` (auth gate, new
  endpoints, status schema), `now_playing.*` (position/anchor/playing), new
  `speakers.{h,cpp}` (list, selection, ctl_seq) with a portMUX like
  `now_playing.cpp`, `main.cpp` (Pairing menu, Speakers lists, boot reset,
  state mapping), `audio.cpp` (DC sums, near-FS moved to capture). Host test:
  compute HMAC/HKDF vectors via mbedTLS-equivalent code or compare in the
  PlatformIO native build if available; at minimum verify §9.2/9.3 on device
  via a Serial self-test command `t` that prints `VECTORS OK`/`FAIL`.
- **Desktop GUI**: pairing dialog (code entry, status, "Press the VYNL knob"),
  "Forget VYNL", "Copy Home Assistant token", 24-bit toggle, audio-tag toggle,
  latency profile selector, gain steps, diagnostics panel, speaker publish /
  selection handling, now-playing cadence.
- **Home Assistant**: update `home_assistant/vynl.yaml` per §2.6.
- Docs: update `docs/PROTOCOL.md` to reference this contract after implementation.
