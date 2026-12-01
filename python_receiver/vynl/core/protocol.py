"""VYNL wire protocol v1 + v2 (PROTOCOL.md, V014_CONTRACT.md §3).

Header fields are big endian; PCM is interleaved little endian (S16LE or
packed S24LE). Everything here is pure and allocation-light; no I/O.
"""
import struct
from collections import namedtuple

from .crypto import compare, hmac_sha256

# --- Audio constants (unchanged v1 names are re-exported by entry points) ---
HEADER = struct.Struct("!4sBBBBIIIHH")
HELLO = struct.Struct("!4sBBHI")          # v1 HELLO / ACK, 12 bytes
RATE, FRAMES, CHANNELS = 48000, 240, 2
BLOCK_MS = FRAMES * 1000 // RATE  # 5 ms
PAYLOAD_BYTES = FRAMES * CHANNELS * 2      # S16 payload (legacy name)
SILENCE = bytes(PAYLOAD_BYTES)
MASK = 0xFFFFFFFF

FORMAT_S16 = 1
FORMAT_S24 = 2
SAMPLE_WIDTH = {FORMAT_S16: 2, FORMAT_S24: 3}
PAYLOAD_SIZE = {FORMAT_S16: FRAMES * CHANNELS * 2, FORMAT_S24: FRAMES * CHANNELS * 3}
SILENCE_BY_FORMAT = {fmt: bytes(size) for fmt, size in PAYLOAD_SIZE.items()}
FORMAT_NAMES = {FORMAT_S16: "s16", FORMAT_S24: "s24"}
AUDIO_TAG_BYTES = 8
PKT_FLAG_TAG = 0x0001

# --- Global timing constants (contract §0) ---
STREAM_PORT = 5004
HELLO_INTERVAL_S = 0.5
ACK_TIMEOUT_S = 3.5
PEER_LOST_S = 10.0
AUDIO_RECENT_S = 0.75
CLOCK_JUMP_S = 2.0
V1_FALLBACK_AFTER_S = 2.0
BIND_RETRY_S = 5.0
NOT_AUTHORIZED_COUNT = 3
NOT_AUTHORIZED_WINDOW_S = 5.0
DEVICE_UNPAIRED_AFTER_S = 5.0

# Legacy alias kept for vynl_now_playing re-exports.
VYOK_TIMEOUT_S = ACK_TIMEOUT_S

# --- HELLO/ACK v2 (§3.2, §3.3) ---
HELLO_V2_BODY = struct.Struct("!4sBBHI16sI8s")            # 40 bytes
ACK_V2_BODY = struct.Struct("!4sBBHIBBHIII8s4s")           # 40 bytes
V2_TAG_BYTES = 16
V2_SIZE = 56
ZERO_ID = bytes(16)
ZERO_CHALLENGE = bytes(8)
ZERO_TAG = bytes(V2_TAG_BYTES)

CAP_S24 = 0x01
CAP_AUDIO_TAG = 0x02
CAP_CONTROL = 0x04
CAP_KNOWN = CAP_S24 | CAP_AUDIO_TAG | CAP_CONTROL

ACK_OK = 0
ACK_CHALLENGE = 1
ACK_BUSY = 2
ACK_UNAUTHORIZED = 3
ACK_STATUS_NAMES = {ACK_OK: "OK", ACK_CHALLENGE: "CHALLENGE", ACK_BUSY: "BUSY",
                    ACK_UNAUTHORIZED: "UNAUTHORIZED"}

DEV_PAIRED = 0x01
DEV_AUDIO_TAG = 0x02
DEV_STREAM_REQUESTED = 0x04
DEV_STREAMING = 0x08
DEV_PAIR_WINDOW_OPEN = 0x10

AckV2 = namedtuple("AckV2", "status port token format flags ctl_seq boot_id session "
                            "counter challenge tagged tag_valid")
AudioPacket = namedtuple("AudioPacket", "version format session seq payload tagged")


def distance(a, b):
    """Signed sequence distance, including uint32 wrap."""
    return ((a - b + 0x80000000) & MASK) - 0x80000000


# ---------------------------------------------------------------- HELLO / ACK
def encode_hello_v1(port, token):
    return HELLO.pack(b"VYHL", 1, 0, port, token)


def encode_ack_v1(port, token):
    return HELLO.pack(b"VYOK", 1, 0, port, token)


def is_ack_v1(data, port, token):
    """v1 ACK validation is unchanged: 12 bytes and every field echoes."""
    return (len(data) == HELLO.size and
            HELLO.unpack(data) == (b"VYOK", 1, 0, port, token))


def encode_hello_v2(caps, port, token, counter, receiver_id=ZERO_ID,
                    challenge=ZERO_CHALLENGE, k_udp=None):
    """Build a 56-byte HELLO v2. Untagged (open) when ``receiver_id`` is zero."""
    if not 1024 <= port <= 65535:
        raise ValueError("port")
    body = HELLO_V2_BODY.pack(b"VYHL", 2, caps & CAP_KNOWN, port, token & MASK,
                              bytes(receiver_id), counter & MASK, bytes(challenge))
    if receiver_id == ZERO_ID or k_udp is None:
        if receiver_id != ZERO_ID:
            raise ValueError("authenticated HELLO requires k_udp")
        return body + ZERO_TAG
    return body + hmac_sha256(k_udp, body)[:V2_TAG_BYTES]


def parse_hello_v2(data, k_udp=None):
    """Device-side helper (tests/fake device): returns dict or raises ValueError."""
    if len(data) != V2_SIZE:
        raise ValueError("hello length")
    magic, version, caps, port, token, rid, counter, chal = HELLO_V2_BODY.unpack_from(data)
    if magic != b"VYHL" or version != 2:
        raise ValueError("hello header")
    tag = bytes(data[40:])
    tag_valid = None
    if k_udp is not None:
        tag_valid = compare(tag, hmac_sha256(k_udp, bytes(data[:40]))[:V2_TAG_BYTES])
    return {"caps": caps, "port": port, "token": token, "receiver_id": rid,
            "counter": counter, "challenge": chal, "tag": tag, "tag_valid": tag_valid}


def encode_ack_v2(status, port, token, fmt=0, flags=0, ctl_seq=0, boot_id=0, session=0,
                  counter=0, challenge=ZERO_CHALLENGE, k_udp=None):
    """Device-side ACK builder (used by the fake device and vector tests)."""
    body = ACK_V2_BODY.pack(b"VYOK", 2, status, port, token, fmt, flags, ctl_seq,
                            boot_id, session, counter, bytes(challenge), bytes(4))
    if k_udp is None:
        return body + ZERO_TAG
    return body + hmac_sha256(k_udp, body)[:V2_TAG_BYTES]


def parse_ack_v2(data, k_udp=None):
    """Parse a 56-byte ACK v2. Raises ValueError on structural problems.

    ``tagged`` is True when the tag field is non-zero. ``tag_valid`` is None
    without a key, otherwise the constant-time verification result.
    """
    if len(data) != V2_SIZE:
        raise ValueError("ack length")
    (magic, version, status, port, token, fmt, flags, ctl_seq, boot_id, session,
     counter, challenge, reserved) = ACK_V2_BODY.unpack_from(data)
    if magic != b"VYOK" or version != 2:
        raise ValueError("ack header")
    if status > ACK_UNAUTHORIZED:
        raise ValueError("ack status")
    if fmt not in (0, FORMAT_S16, FORMAT_S24):
        raise ValueError("ack format")
    tag = bytes(data[40:])
    tagged = tag != ZERO_TAG
    tag_valid = None
    if k_udp is not None:
        tag_valid = tagged and compare(tag, hmac_sha256(k_udp, bytes(data[:40]))[:V2_TAG_BYTES])
    return AckV2(status, port, token, fmt, flags, ctl_seq, boot_id, session, counter,
                 challenge, tagged, tag_valid)


# ---------------------------------------------------------------- audio
def parse_packet(data):
    """Legacy strict v1 parser: returns (session, seq, payload) or raises ValueError."""
    if len(data) != HEADER.size + PAYLOAD_BYTES:
        raise ValueError("packet length")
    magic, version, channels, fmt, size, session, seq, rate, frames, flags = HEADER.unpack_from(data)
    if (magic, version, channels, fmt, size, rate, frames, flags) != (
        b"VYNL", 1, CHANNELS, 1, HEADER.size, RATE, FRAMES, 0
    ):
        raise ValueError("unsupported header")
    return session, seq, data[HEADER.size:]


def audio_tag(k_audio, header, payload, instance_token, boot_id):
    return hmac_sha256(k_audio, bytes(header), bytes(payload),
                       struct.pack("!II", instance_token & MASK, boot_id & MASK))[:AUDIO_TAG_BYTES]


def encode_audio(version, session, seq, payload, fmt=FORMAT_S16, k_audio=None,
                 instance_token=0, boot_id=0):
    """Device-side packet builder (fake device / tests)."""
    if len(payload) != PAYLOAD_SIZE[fmt] or (version == 1 and fmt != FORMAT_S16):
        raise ValueError("payload")
    flags = PKT_FLAG_TAG if (version == 2 and k_audio is not None) else 0
    header = HEADER.pack(b"VYNL", version, CHANNELS, fmt, HEADER.size, session & MASK,
                         seq & MASK, RATE, FRAMES, flags)
    if flags:
        return header + payload + audio_tag(k_audio, header, payload, instance_token, boot_id)
    return header + payload


def parse_audio(data, version, fmt=FORMAT_S16, tagged=False, k_audio=None,
                instance_token=0, boot_id=0):
    """Validate an audio packet against what the current lease granted (§3.4).

    ``version``/``fmt``/``tagged`` are the lease's HELLO version, granted
    format and AUDIO_TAG grant. The tag is verified before returning, so a
    caller never touches the jitter buffer with unauthenticated audio.
    Raises ValueError on any mismatch.
    """
    if version == 1:
        session, seq, payload = parse_packet(data)
        return AudioPacket(1, FORMAT_S16, session, seq, payload, False)
    if version != 2 or fmt not in PAYLOAD_SIZE:
        raise ValueError("lease")
    payload_size = PAYLOAD_SIZE[fmt]
    expected = HEADER.size + payload_size + (AUDIO_TAG_BYTES if tagged else 0)
    if len(data) != expected:
        raise ValueError("packet length")
    magic, ver, channels, pfmt, size, session, seq, rate, frames, flags = HEADER.unpack_from(data)
    if (magic, ver, channels, pfmt, size, rate, frames, flags) != (
        b"VYNL", 2, CHANNELS, fmt, HEADER.size, RATE, FRAMES, PKT_FLAG_TAG if tagged else 0
    ):
        raise ValueError("unsupported header")
    end = HEADER.size + payload_size
    payload = data[HEADER.size:end]
    if tagged:
        if k_audio is None:
            raise ValueError("no audio key")
        if not compare(bytes(data[end:]), audio_tag(k_audio, data[:HEADER.size], payload,
                                                    instance_token, boot_id)):
            raise ValueError("audio tag")
    return AudioPacket(2, fmt, session, seq, bytes(payload), tagged)


# ---------------------------------------------------------------- PCM helpers
def s24_to_s16(payload):
    """Packed S24LE -> S16LE, round half away from zero, with saturation.

    Mirrors the firmware's ``pcm16Unity`` exactly:
    ``s >= 0 ? (s + 128) / 256 : -((-s + 128) / 256)``, clamped to S16.
    ~480 samples per block; used only by paths that need S16 (Cast,
    recognition, an int16 output stream).
    """
    count = len(payload) // 3
    out = bytearray(count * 2)
    hi = memoryview(payload)
    # floor(s24 / 256) is simply the top two bytes. Round up when the dropped
    # byte is > 0x80, or == 0x80 for non-negative samples (half away from
    # zero), saturating at +32767.
    out[0::2] = hi[1::3]
    out[1::2] = hi[2::3]
    low = payload[0::3]
    if max(low, default=0) >= 0x80:
        samples = memoryview(out).cast("h")
        for index, byte in enumerate(low):
            if byte >= 0x80:
                value = samples[index]
                if value != 32767 and (byte > 0x80 or value >= 0):
                    samples[index] = value + 1
        samples.release()
    return bytes(out)


def s16_to_s24(payload):
    """S16LE -> packed S24LE (exact, value << 8)."""
    count = len(payload) // 2
    out = bytearray(count * 3)
    out[1::3] = payload[0::2]
    out[2::3] = payload[1::2]
    return bytes(out)
