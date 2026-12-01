# PCM1808 / ESP32-C6 receive layout

Inspected environment: pioarduino 55.3.312, Arduino 3.3.12, ESP-IDF 5.5.5,
IDF source revision b774170ff46. `platformio.ini` is unchanged.

## Root cause and exact representation

The old firmware requested 24-bit data but treated DMA as pairs of `uint32_t`.
On this C6 configuration the DMA packs each sample into **three bytes**. A stereo
frame is **six bytes**, not eight. Reading four-byte words crosses samples and
channels; shifting those words cannot undo that framing error.

With `big_endian=false`, `bit_order_lsb=false`, stereo BOTH, `ws_pol=false`:

```
DMA offset  0  1  2   3  4  5   6  7  8   9 10 11
            L0 LE24  R0 LE24    L1 LE24    R1 LE24
example     56 34 12 aa cb ed
signed      +1193046 -1193046
```

There are no 32-bit DMA containers and no padding byte in this configuration.
The wire transmits MSB first, but each memory sample is little endian. Decode
`b0 | b1<<8 | b2<<16`, then subtract 2^24 if bit 23 is set. No byte swap, `>>8`,
or extra software one-bit shift is needed. Philips hardware `bit_shift=true`
handles the one-clock delay after WS transitions. Slot 0 is WS-low/left;
slot 1 is WS-high/right. Physical channel identity still needs an isolated
left-only/right-only analog source test.

The helper sets `ws_width=24`. Merely overriding `slot_bit_width=32` does not
change that field. We explicitly set `ws_width=32` for a 50% LRCK duty cycle.
The valid ADC bits remain 24; the physical slots remain 32; MCLK remains 256fs.

The apparent documentation requirement for a multiple-of-three MCLK divider
applies to **24-bit physical slots**. In this driver, validation uses the larger
of data and slot width. With 32-bit slots, 256fs / (2*32) = 4 exactly.
DMA blocks and application reads use 240 frames / 1440 bytes (multiples of 3).
Partial reads are accumulated rather than truncating tails and losing alignment.

## Source evidence

- [Exact IDF DMA sizing source](https://github.com/espressif/esp-idf/blob/b774170ff46/components/esp_driver_i2s/i2s_common.c): `i2s_get_buf_size`, C6/non-ESP32 branch `(data_bit_width + 7) / 8`.
- [Exact IDF clock source](https://github.com/espressif/esp-idf/blob/b774170ff46/components/esp_driver_i2s/i2s_std.c): `i2s_std_set_clock` checks actual slot width; calculation uses slot bits.
- Installed `framework-arduinoespressif32-esp32c6-libs/include/esp_driver_i2s/include/driver/i2s_std.h`: Philips defaults and endian flags.
- Installed `.../include/hal/esp32c6/include/hal/i2s_ll.h`: separate RX data/slot widths, WS width, endian controls.
- [Espressif C6 I2S guide](https://docs.espressif.com/projects/esp-idf/en/stable/esp32c6/api-reference/peripherals/i2s.html): packed three-byte 24-bit buffers.

## Targeted hardware evidence

Phase 2, before network sender: 47,998–48,001 frames/sec after startup, read
errors zero. Initial queue drops were caused by the temporary UI-loop drain
while Wi-Fi connected. The final implementation drains in its network task
and initializes Wi-Fi before enabling capture.

A subsequent raw snapshot from the board:

```
4d b5 ff b6 b5 ff 57 b5 ff 01 b3 ff 7a b8 ff 3b b7 ff
bc b4 ff bd b4 ff 3e b3 ff e0 b6 ff 11 b4 ff 7a b4 ff
3b b5 ff ad b4 ff ad b5 ff 87 b5 ff
```

This decodes to successive stereo pairs (-19123, -19018), (-19113, -19711),
(-18310, -18629), (-19268, -19267), (-19650, -18720), (-19439, -19334),
(-19141, -19283), (-19027, -19065). This is consistent with smooth packed
bipolar data, rather than the old alternating large/tiny samples.

The current intended analog source is the turntable headphone output, with
red=ground, orange=right, and brown=left. On its PCB, left=right audio,
right=left audio, and top=ground. This wiring still requires a known left/right
listening test; the electrical maximum and ground arrangement have not been fully
characterized. Never use the YD3412 BTL speaker terminals.

`r` on Serial prints eight consecutive raw/decoded frames from a synchronized
snapshot, outside the capture task. Use this if a known input contradicts the
layout; do not try arbitrary shifts. Host tests exercise every signed 24-bit
value and int16 conversion boundaries.
