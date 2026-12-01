"""MPEG-1/2 Layer III frame helpers for the live Cast stream.

LAME (via lameenc) returns encoded bytes in arbitrary chunk sizes, not on frame
boundaries, and frames use the bit reservoir: ``main_data_begin`` points back
into the payload of earlier frames. Two consequences for a live fan-out:

* Anything inserted into the stream (silence on a stall) or removed from it
  (drop-oldest for a lagging listener) must be whole frames.
* After such a discontinuity the next live frame would decode its reservoir
  bytes from the wrong frame (audible garbage). A *bridge frame* fixes this: a
  self-contained silent frame (main_data_begin = 0) whose unused ancillary tail
  is filled with the payload tail of the frame that originally preceded the
  next live frame. Decoders ignore ancillary bytes, so the bridge plays as
  silence and the following live frame finds exactly the reservoir bytes it
  expects (main_data_begin <= 511 is always within the copied tail).
"""

MPEG1_L3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
MPEG2_L3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


class FrameHeader(tuple):
    """(version_bits, bitrate_kbps, sample_rate, padding, channels, protected, length)."""

    __slots__ = ()
    version = property(lambda self: self[0])
    bitrate = property(lambda self: self[1])
    sample_rate = property(lambda self: self[2])
    padding = property(lambda self: self[3])
    channels = property(lambda self: self[4])
    protected = property(lambda self: self[5])
    length = property(lambda self: self[6])

    @property
    def side_info_offset(self):
        return 4 + (2 if self.protected else 0)

    @property
    def side_info_size(self):
        if self.version == 3:
            return 17 if self.channels == 1 else 32
        return 9 if self.channels == 1 else 17


def parse_header(data, offset=0):
    """Parse a Layer III frame header at ``offset``; None if it is not one."""
    if len(data) - offset < 4:
        return None
    b0, b1, b2, b3 = data[offset], data[offset + 1], data[offset + 2], data[offset + 3]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        return None
    version = (b1 >> 3) & 3
    layer = (b1 >> 1) & 3
    if version == 1 or layer != 1:  # reserved version / not Layer III
        return None
    bitrate_index = b2 >> 4
    rate_index = (b2 >> 2) & 3
    if bitrate_index in (0, 15) or rate_index == 3:
        return None
    table = MPEG1_L3_BITRATES if version == 3 else MPEG2_L3_BITRATES
    bitrate = table[bitrate_index]
    sample_rate = SAMPLE_RATES[version][rate_index]
    padding = (b2 >> 1) & 1
    channels = 1 if (b3 >> 6) == 3 else 2
    coefficient = 144 if version == 3 else 72
    length = coefficient * bitrate * 1000 // sample_rate + padding
    return FrameHeader((version, bitrate, sample_rate, padding, channels,
                        not (b1 & 1), length))


def main_data_begin(frame):
    header = parse_header(frame)
    offset = header.side_info_offset
    if header.version == 3:
        return (frame[offset] << 1) | (frame[offset + 1] >> 7)
    return frame[offset]


def main_data_bits(frame):
    """Total part2_3_length (bits of main data) declared by a frame's side info."""
    header = parse_header(frame)
    side = frame[header.side_info_offset:header.side_info_offset + header.side_info_size]
    bits = int.from_bytes(side, "big")
    total_bits = len(side) * 8
    position = 0

    def take(count):
        nonlocal position
        position += count
        return (bits >> (total_bits - position)) & ((1 << count) - 1)

    channels = header.channels
    if header.version == 3:
        take(9)
        take(5 if channels == 1 else 3)
        take(4 * channels)
        granules = 2
    else:
        take(8)
        take(1 if channels == 1 else 2)
        granules = 1
    used = 0
    for _granule in range(granules):
        for _channel in range(channels):
            used += take(12)
            take(47 if header.version == 3 else 51)
    return used


def is_info_frame(frame):
    """True for LAME's leading Xing/Info tag frame (metadata, not audio)."""
    header = parse_header(frame)
    start = header.side_info_offset + header.side_info_size
    return frame[start:start + 4] in (b"Xing", b"Info")


class FrameSplitter:
    """Accumulates encoder output and yields complete frames only."""

    def __init__(self):
        self.buffer = bytearray()
        self.skipped_bytes = 0

    def reset(self):
        self.buffer.clear()

    def feed(self, data):
        if data:
            self.buffer += data
        frames = []
        buffer = self.buffer
        position = 0
        while len(buffer) - position >= 4:
            header = parse_header(buffer, position)
            if header is None:
                # Not expected from LAME; resynchronise on the next sync word.
                next_sync = buffer.find(b"\xff", position + 1)
                skip_to = len(buffer) if next_sync < 0 else next_sync
                self.skipped_bytes += skip_to - position
                position = skip_to
                continue
            if len(buffer) - position < header.length:
                break
            frames.append(bytes(buffer[position:position + header.length]))
            position += header.length
        if position:
            del buffer[:position]
        return frames


class BridgeFrameFactory:
    """Builds silent frames that keep the following frame's bit reservoir valid."""

    def __init__(self, silent_frame):
        header = parse_header(silent_frame)
        if header is None or main_data_begin(silent_frame) != 0:
            raise ValueError("silent frame must be a self-contained Layer III frame")
        self.silent = silent_frame
        self.header = header
        data_start = header.side_info_offset + header.side_info_size
        used = (main_data_bits(silent_frame) + 7) // 8
        self.prefix_length = data_start + used
        self.tail_capacity = header.length - self.prefix_length

    def bridge(self, previous_frame=None):
        """Silent frame whose ancillary tail copies ``previous_frame``'s payload tail."""
        if previous_frame is None or len(previous_frame) != len(self.silent):
            return self.silent
        if self.tail_capacity <= 0:
            return self.silent
        return self.silent[:self.prefix_length] + previous_frame[-self.tail_capacity:]
