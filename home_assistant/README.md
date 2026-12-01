# VYNL Home Assistant package

`vynl.yaml` adds REST sensors (state, Wi-Fi signal, streaming, receiver, audio
capture) polled from `GET /api/status` every 5 s, `rest_command`s for start,
stop, NORMAL and RAW, and two scripts (start/stop). Full endpoint reference:
[docs/API.md](../docs/API.md). Requires VYNL firmware 0.14 for the `state`
field and auth; the state sensor falls back to the legacy fields on older
firmware.

## Install

1. Copy `vynl.yaml` to Home Assistant's `config/packages/vynl.yaml`. If
   packages are not enabled, add to `configuration.yaml`:

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

2. Add the token to `config/secrets.yaml` — **this entry is required even in
   open mode**, because every `rest_command` references it:

   ```yaml
   # Paired VYNL: paste the value copied from the VYNL Mac app
   vynl_authorization: "Bearer 0123abcd…(64 hex)"
   # Unpaired (open mode): any placeholder works; the device ignores the header
   # vynl_authorization: "Bearer open"
   ```

   Get the token in the Mac app: **Settings > HOME ASSISTANT TOKEN > COPY**
   (only shown once the Mac is paired). It is the Mac's own pairing bearer, so
   forgetting or re-pairing the Mac revokes it — copy the new one afterwards.

3. Check configuration and restart Home Assistant.

If `vynl.local` does not resolve from the Home Assistant host, replace it in
`vynl.yaml` with the address shown in OLED **Settings > Network** (a DHCP
reservation is recommended).

## Behavior

| Call | Result |
|---|---|
| Sensors (`GET /api/status`) | Always open; no secrets or receiver names in the response |
| `vynl_start_stream` | 200, or 409 `receiver_not_found` if no receiver app is running — start the Mac app first |
| Any command while paired with a missing/old token | 401 `unauthorized` |
| `vynl_normal_mode` / `vynl_raw_mode` | Switch audio mode (DIGITAL ZERO and gain are available via `/api/mode/zero` and `/api/gain` if you add commands) |

## Security

HTTP is plaintext on the LAN: anyone who can sniff traffic between Home
Assistant and VYNL can capture and replay the bearer for control commands (it
does not reveal the pairing key or allow taking the audio lease). Do not forward
port 80 from the internet. Re-pairing the Mac rotates the token.

Not yet validated in a live Home Assistant instance for v0.14.
