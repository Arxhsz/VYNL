# VYNL troubleshooting (v0.14.0)

## Where to look

| Source | Location |
|---|---|
| Firmware Serial (1 line `AUDIO` + 1 line `NET` per second) | `~/.platformio/penv/bin/pio device monitor --port /dev/cu.usbmodem1101 --baud 115200` |
| Device status JSON | `http://vynl.local/api/status` (or the IP in OLED Settings > Network) |
| macOS app log (bundled `VYNL.app`) | `~/Library/Logs/VYNL/vynl.log` (rotated to `.1` at 5 MB; `VYNL_LOG_TO_CONSOLE=1` keeps stdout) |
| Windows app log (built `VYNL.exe`) | `%LOCALAPPDATA%\VYNL\logs\vynl.log` |
| GUI from source / terminal receiver | stdout/stderr of the terminal (terminal prints one status line per second) |
| Settings, pairing, Spotify tokens | macOS `~/Library/Application Support/VYNL/` · Windows `%APPDATA%\VYNL\` (`settings.json`, `pairing.json`, `spotify.json`) |
| Mac diagnostics panel | App Settings (bottom): input/output dBFS, clips, gain reduction, drift, buffer/target, loss, format, auth |

The desktop code logs through Python `logging`, but no handler is configured, so
only WARNING and above reach stderr/the log file; INFO messages are not recorded.

## Serial line reference

```
AUDIO fps=48000.0 frames=… peak=L/R rms=L/R q=0/12 drop=0 ovf=0 timeout=0 err=0 blockMax=…us stack=…
      raw=…/… pcm=…/… dc=L/R bal=0.4 peakdB=-18.1/-18.2 nearFS1s=0 headroom=18.1dB
NET streaming mode=NORMAL gainQ15=32768 fmt=s16 pps=200.0 sent=… drop=0 sendFail=0 stale=0
    backpressure=0 retry=0 recovered=0 ackFail=0 hello=… helloAge=…ms ver=2 auth=1 tag=0 rej=0
    chal=… replay=0 tagMax=0us helloGapMax=…ms qHi=1 processMax=…us sendMax=…us stack=…
    outPeak=… outPeak1s=… digitalClip=0 clip1s=0 adcNearFS=0 sessions=… receiver=a.b.c.d
    WiFi=OK IP=… errno=0 RSSI=-61 reset=… loopStack=… heap=… heapMin=… heapMaxBlk=…
    wifiRetry=0 wifiDisc=0 discReason=0 ipChange=0
```

(Each is a single line on the wire.) The first `NET` token is the firmware state
(`error, wifi_setup, wifi_connecting, wifi_lost, streaming, stream_paused,
receiver_ready, idle`). `AUDIO drop` = capture-queue drops, `ovf` = DMA overflow
events; `NET drop` = sender drops (stale + send failures). Receiver `Lost` is a
separate, receiver-side measurement.

Serial commands: `s` start · `x` stop · `i` Input screen · `n` NORMAL · `w` RAW ·
`z` DIGITAL_ZERO · `g` cycle NORMAL gain 0→+3→+6→−3→−6 dB · `r` raw DMA dump ·
`l` LED self-test (red, then blue twice; purple is not part of the test) ·
`t` run crypto test vectors (`VECTORS OK` / `VECTORS FAIL <name>`).

## Symptoms

| Symptom | Likely cause | Action |
|---|---|---|
| OLED Start shows `NO RECEIVER`; API 409 `receiver_not_found` | No receiver lease | Start the Mac app/terminal first; check UDP 5004 not blocked, same subnet, no client isolation |
| Desktop stuck `discovering` | Broadcast filtered, or device paired and this Mac isn't, or v0.13 firmware + paired Mac | Use `--device IP`; check status text ("This VYNL is paired…", "firmware too old…") |
| Desktop `device_found` | ACK status CHALLENGE/BUSY/UNAUTHORIZED | Another receiver holds the lease (BUSY) — stop it or wait 10 s; UNAUTHORIZED — pair this Mac |
| Desktop `error` `bind_failed` | UDP port in use (another VYNL receiver running) | Quit the other receiver; retried every 5 s automatically |
| Desktop `error` `device_unpaired` ("VYNL is no longer paired with this Mac") | Device was reset (Forget All / boot hold) but `pairing.json` remains | Mac Settings > FORGET PAIRING (click twice), then pair again. Pairing cannot start while this error is shown because the Mac has no device address |
| Desktop `error` `not_authorized` | Device no longer knows this Mac's key | Same as above |
| Pairing: "VYNL not found yet" | Mac has not received any ACK | Make sure the app shows the device first (or terminal `--pair --device IP`) |
| Pairing: `pairing_window_closed` | Window not open or expired (120 s) | OLED Settings > Pairing > Pair Receiver, then start on the Mac within 2 minutes |
| Pairing: code mismatch | Possible interference/MITM or a typo | Mac cancels; do **not** press the knob; retry |
| `PAIRING FULL` on OLED | 4 receivers stored | Forget All (press twice within 3 s) or boot-hold reset |
| Locked out / unknown pairings | — | Hold the knob through boot for 5 s (`PAIRING RESET`); Wi-Fi is kept |
| HA commands return 401 | Device paired, no/old token | Copy token from Mac Settings > HOME ASSISTANT TOKEN into `secrets.yaml` |
| Clicks/dropouts on Wi-Fi | Weak RSSI, airtime | Check RSSI (< −75 dBm: use S16 and/or `max` latency profile); watch `retry`/`sendFail`; receiver `Underflow` |
| Audio slowly drifting late/early | Clock drift | `Drift` ppm should be within ±200 and `HardTrim` stay 0; if not, report logs |
| Distorted/crunchy audio | ADC or analog clipping | `adcNearFS` / `nearFS1s` rising → lower the turntable headphone level; `digitalClip` rising → lower NORMAL gain (`g`) |
| Noise/hiss | Analog vs digital | Switch to DIGITAL_ZERO (`z`): silence → noise is analog/ADC-side; still noisy → downstream (network/Mac) |
| Clicks when turning the knob | Buzzer | Beeps are muted while streaming in v0.14; if clicks persist, report it |
| AirPlay choice ignored | PortAudio still on the old device | Speakers > Choose Output → pick the speaker in macOS Sound → **Use Selected Output** |
| OLED `MAC NOT CONNECTED` in Speakers | Mac list not published in 90 s | Open the Mac app; check it shows the device as connected |
| OLED `NO RESPONSE FROM MAC` | Selection not applied within 20 s | Mac app closed, asleep, or HTTP blocked |
| Cast speaker never starts | Discovery or firewall | Mac must accept inbound TCP on 8766 (if busy 8767–8775, then an OS-chosen port); allow Local Network access; Cast speaker on the same subnet |
| Cast audio stops; Mac audio returns | Speaker dropped/stopped | Expected; reconnect from Speakers |
| LED shows blue pulse | Setup portal `VYNL-Setup` is open | Join the AP and configure Wi-Fi |
| Watchdog reset (`reset=` reason changes, `resetReason` at boot) | Capture/sender task wedged > 5 s | Collect Serial log and report |

## What to send when reporting audio problems

10–20 s of Serial `AUDIO`/`NET` lines, one `r` snapshot, the receiver status line
or app log, `/api/status` JSON, the source/level used, and a short
`vynl_receiver.py --record test.wav` capture.
