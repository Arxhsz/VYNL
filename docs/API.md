# VYNL HTTP API (firmware 0.14.0, `api: 2`)

Source of truth: `src/integration_api.cpp` (route table `ROUTES`). Design rationale
and the pairing cryptography are in [V014_CONTRACT.md](V014_CONTRACT.md) §2, §4, §5, §8.

## Conventions

| Item | Behavior |
|---|---|
| Address | `http://vynl.local/` (mDNS, re-registered on DHCP change, retried every 30 s) or the IP shown in **Settings > Network**. Port 80, plain HTTP. |
| Server | Started once Wi-Fi is connected and the setup portal is closed; served from the Arduino loop task. A slow client can hold the loop for up to the WebServer 5 s parse timeout (audio is unaffected; OLED/LED updates pause). |
| Request bodies | `application/x-www-form-urlencoded` (or query string). No JSON parser on the device. Bodies over 4096 bytes → `413 too_large`. |
| Responses | `application/json`. Errors are `{"ok":false,"error":"<code>"}`. |
| Auth — open mode (no pairing records) | Every route works without a header; any `Authorization` header is ignored. |
| Auth — paired mode (>= 1 record) | Routes marked **bearer** require `Authorization: Bearer <64 lowercase hex>` matching any stored record. Failure → `401 unauthorized` plus `WWW-Authenticate: Bearer realm="VYNL"`. |
| Window-gated routes | `/api/pair/*` except `forget` need no bearer; they only work while the OLED pairing window is open (else `409 pairing_window_closed`). |
| CORS | `Access-Control-Allow-Origin: *` on GET responses only. `OPTIONS` preflights are not answered, so a browser page on another origin cannot send a bearer. |
| Wrong method / unknown path | `404 not_found` (routes are registered per method). |

The bearer is derived from the pairing key (`HMAC-SHA256(K, "VYNL-http-bearer-v1")`).
Get it from the Mac app: **Settings > HOME ASSISTANT TOKEN > COPY** (copies
`Bearer <hex>`). HTTP is plaintext, so a LAN sniffer can replay it; re-pairing rotates it.

## Endpoints

| Method & path | Auth | Request fields | Success | Errors |
|---|---|---|---|---|
| `GET /` | open | — | HTML dashboard (token field kept in `sessionStorage`; Start/Stop/Normal buttons; status refresh 1 s) | — |
| `GET /api/status` | open | — | [status object](#get-apistatus) | `500 response_overflow` (should never happen) |
| `POST /api/stream/start` | bearer | — | `{"ok":true,"stream_requested":true}` | `409 receiver_not_found` (no receiver lease or socket not ready) |
| `POST /api/stream/stop` | bearer | — | `{"ok":true,"stream_requested":false}` | — |
| `POST /api/mode/normal` | bearer | — | `{"ok":true,"mode":"NORMAL"}` | — |
| `POST /api/mode/raw` | bearer | — | `{"ok":true,"mode":"RAW"}` | — |
| `POST /api/mode/zero` | bearer | — | `{"ok":true,"mode":"DIGITAL ZERO"}` (note the space) | — |
| `POST /api/gain` | bearer | `db` ∈ `-6`,`-3`,`0`,`3`/`+3`,`6`/`+6` | `{"ok":true,"gain_db":3,"gain_q15":46341}` | `400 bad_request` |
| `POST /api/now-playing` | bearer | `title` (required unless `clear=1`), `artist`, `duration` (s, 0..65535), `position_ms` (u32) or legacy `elapsed` (s), `playing` (`0` freezes the clock; default playing), `clear=1` | `{"ok":true}` | `400 title_required` |
| `POST /api/led/purple` | bearer | — | `{"ok":true,"color":"purple","duration_ms":5000,"note":"static GPIO drive; PWM is disabled"}` | — |
| `POST /api/speakers` | bearer | `rev` (u32), `n` (0..12), `active` (id or empty), `id<i>`, `name<i>`, `kind<i>`, `state<i>` for i < n | `{"ok":true,"rev":N,"count":n}` | `400 bad_request` (bad id/kind/state, n > 12) |
| `GET /api/speakers` | bearer | — | [speaker object](#get-apispeakers) | — |
| `POST /api/speakers/result` | bearer | `request_id` (u32), `status` (`connected`/`failed`), `message` (<= 32 ASCII) | `{"ok":true}` | `409 stale_request`, `400 bad_request` |
| `POST /api/pair/begin` | window | `receiver_id` (32 hex), `receiver_name` (<= 32 bytes), `pub` (512 hex) | `{"ok":true,"pairing_id":"<16 hex>","device_id":"<32 hex>","pub":"<512 hex>","commit":"<64 hex>","dh_group":14}` | `409 pairing_window_closed` / `pairing_busy` / `pairing_full` / `bad_state`, `400 bad_request`, `500 internal` |
| `POST /api/pair/nonce` | window | `pairing_id`, `nonce` (32 hex) | `{"ok":true,"nonce":"<32 hex>"}` | `404 unknown_pairing`, `409 bad_state`, `400` |
| `POST /api/pair/confirm` | window | `pairing_id`, `mac` (64 hex = confirm_r) | `202 {"ok":true,"state":"awaiting_button"}` | `403 confirm_failed` (window closes), `404`, `409`, `400` |
| `GET /api/pair/status?pairing_id=` | window | — | `{"ok":true,"state":"awaiting_button"}` … or `{"ok":true,"state":"paired","confirm":"<64 hex>","slot":0}`; other states `failed`/`cancelled`/`expired` | `404 unknown_pairing`, `400` |
| `POST /api/pair/cancel` | window | `pairing_id` | `{"ok":true}` | `404`, `409` |
| `POST /api/pair/forget` | bearer | `scope` = `self` (default) or `all` | `{"ok":true,"remaining":n}`; `self` removes the record whose bearer authenticated the call. Open mode: `remaining:0` | `400 bad_request` |

Speaker field rules (enforced by firmware): `id` <= 40 bytes of `[a-z0-9:_.-]`
(reserved `local`, `system`; Cast `cast:<uuid>`, groups `group:<uuid>`); `name`
re-sanitized to printable ASCII, <= 24 bytes; `kind` ∈ `local, system, cast,
cast_group`; `state` ∈ `idle, connecting, connected, failed, disconnected`.
The list expires on the device 90 s after the last publish (OLED shows
`MAC NOT CONNECTED`).

### `GET /api/speakers`

```json
{"ok":true,"boot_id":"cafebabe","ctl_seq":7,"rev":12,"age_ms":4200,"active_id":"local",
 "outputs":[{"id":"local","name":"This Mac","kind":"local","state":"connected"}],
 "selection":{"request_id":5,"output_id":"cast:3f2a...","status":"pending","age_ms":300}}
```

`age_ms` is `null` before the first publish. `selection` is `null` when none is
visible; `status` ∈ `pending, connected, failed, timeout` (terminal states stay
visible 10 s; no result within 20 s → `timeout`).

## `GET /api/status`

All v0.13 top-level fields are kept with the same names and meanings (Home
Assistant compatibility). Body is built into a static 3 KB buffer; typical size
~1.8 KB.

| Field | Type | Meaning |
|---|---|---|
| `name`, `version`, `api` | str, str, int | `"VYNL"`, `"0.14.0"`, `2` (absent on v0.13) |
| `state` | str | `error, wifi_setup, wifi_connecting, wifi_lost, streaming, stream_paused, receiver_ready, idle` — the same value drives the OLED and LED ([ARCHITECTURE.md](ARCHITECTURE.md#firmware-state)) |
| `wifi`, `rssi`, `ip`, `uptime_s` | bool, int dBm (0 if offline), str, int | |
| `i2s`, `fps` | bool, float | capture running; measured frames/s (~48000) |
| `streaming`, `stream_requested`, `receiver` | bool | sending now; Start requested; receiver lease held |
| `mode`, `gain_q15`, `gain_db` | str, int, int | `NORMAL`/`RAW`/`DIGITAL ZERO`; stored NORMAL gain (applies only in NORMAL) |
| `left_peak`, `right_peak` | int | 1 s 24-bit peak counts (full scale 8388608) |
| `capture_drops`, `network_drops`, `i2s_errors` | int | queue drops + DMA overflows; sender drops; I2S read errors |
| `led_red`, `led_blue`, `led_red_pin`, `led_blue_pin` | bool | commanded LED levels and electrical GPIO readback |
| `format`, `paired` | str, bool | `"s16"`/`"s24"` of current/last lease; alias of `pairing.paired` |
| `device_id`, `boot_id` | hex str | 16-byte device id; random per-boot id |
| `transport_error` | bool | a send failed in the last 2 s, or socket create/bind keeps failing |
| `pairing` | obj | `paired`, `receivers` (0..4), `max_receivers` (4), `window_open`, `window_remaining_s` |
| `lease` | obj | `active`, `ip`, `port`, `hello_version` (1/2), `authenticated`, `slot`, `caps`, `audio_tag`, `hello_age_ms`, `max_hello_gap_ms`; all `null` except `active`/`max_hello_gap_ms` when inactive |
| `stream` | obj | `format`, `session` (`"00000000"` if not streaming), `packets`, `pps`, `drops`, `send_failures`, `stale_drops`, `retries`, `recovered`, `queue_high_water`, `max_process_us`, `max_send_us`, `tag_us`, `tag_max_us`, `output_peak` (wire-format units), `session_starts` |
| `audio` | obj | `peak_dbfs[2]`, `rms_dbfs[2]` (-120 = silence), `headroom_db`, `dc_offset[2]` (counts), `balance_db` (null if either RMS < 100 counts), `adc_near_fs_1s`, `adc_near_fs_total`, `digital_clip_total`, `overflows`, `queue_drops`, `timeouts` |
| `security` | obj | `hello_rejected`, `hello_rejected_v1`, `hello_replays`, `challenges_sent`, `hello_invalid` |
| `speakers` | obj | `count` (0 if list stale), `active_id`, `ctl_seq`, `pending`, `list_age_ms` (null before first publish) |
| `now_playing` | obj | `{"valid":false}` or `valid`, `title`, `artist` (ASCII-sanitized), `position_ms` (extrapolated locally), `duration_s`, `playing` |

Never included: pairing keys, bearer tokens, fingerprints, SAS codes,
`pairing_id`, receiver names. Stack/heap health is on the Serial `NET` line only.

## Examples

```sh
curl -s http://vynl.local/api/status | python3 -m json.tool
TOKEN='Bearer 0123…'           # from the Mac app (paired mode only)
curl -s -X POST -H "Authorization: $TOKEN" http://vynl.local/api/stream/start
curl -s -X POST -H "Authorization: $TOKEN" -d db=3 http://vynl.local/api/gain
```
