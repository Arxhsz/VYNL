#!/usr/bin/env python3
"""VYNL LAN receiver (protocol v1/v2). Header fields are big endian; PCM is interleaved S16LE or packed S24LE."""
import sys

# Backward-compatible re-exports. This entry point deliberately imports only
# vynl.core (and the stdlib-only device API) so it runs without GUI, Shazam, or Cast dependencies.
from vynl.core.connection_state import ConnectionState, StateInputs, derive_state
from vynl.core.jitter_buffer import LATENCY_PROFILES, JitterBuffer
from vynl.core.protocol import (BLOCK_MS, CHANNELS, FRAMES, HEADER, HELLO, MASK,
                                PAYLOAD_BYTES, RATE, SILENCE, distance, parse_audio, parse_packet)
from vynl.core.receiver import ReceiverEngine
from vynl.core.receiver import terminal_main as main

__all__ = ["BLOCK_MS", "CHANNELS", "ConnectionState", "FRAMES", "HEADER", "HELLO", "JitterBuffer",
           "LATENCY_PROFILES", "MASK", "PAYLOAD_BYTES", "RATE", "ReceiverEngine", "SILENCE",
           "StateInputs", "derive_state", "distance", "main", "parse_audio", "parse_packet"]


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nReceiver stopped.")
    except Exception as exc:
        print(f"Receiver error: {exc}", file=sys.stderr)
        raise SystemExit(1)
