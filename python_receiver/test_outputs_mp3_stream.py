"""LivePcmStream: MP3 bitstream validity, listener lifecycle and non-blocking publish."""
import http.client
import math
import socket
import struct
import threading
import time
import unittest
from unittest import mock

from vynl.outputs import chromecast
from vynl.outputs.chromecast import LivePcmStream

BLOCK = 240
BLOCK_S = BLOCK / 48000

# ---- independent tiny MPEG-1 Layer III parser (does not reuse vynl.outputs.mp3) ----
_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_RATES = (44100, 48000, 32000)


def parse_frames(data):
    """Return [(offset, length, bitrate, rate, channels, main_data_begin)]; raise on junk."""
    frames = []
    offset = 0
    while offset < len(data):
        if len(data) - offset < 4:
            raise AssertionError(f"{len(data) - offset} trailing bytes at {offset}")
        b0, b1, b2, b3 = data[offset:offset + 4]
        if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
            raise AssertionError(f"lost frame sync at byte {offset}: {data[offset:offset + 4].hex()}")
        if (b1 >> 3) & 3 != 3 or (b1 >> 1) & 3 != 1:
            raise AssertionError(f"not MPEG-1 Layer III at {offset}")
        bitrate = _BITRATES[b2 >> 4]
        rate = _RATES[(b2 >> 2) & 3]
        padding = (b2 >> 1) & 1
        channels = 1 if (b3 >> 6) == 3 else 2
        length = 144 * bitrate * 1000 // rate + padding
        side = 4 + (0 if b1 & 1 else 2)
        mdb = (data[offset + side] << 1) | (data[offset + side + 1] >> 7)
        frames.append((offset, length, bitrate, rate, channels, mdb))
        offset += length
    return frames


def payloads(data, frames):
    """Main-data stream: frame bodies after header + 32-byte stereo side info."""
    return [data[offset + 36:offset + length] for offset, length, *_ in frames]


def sine_block(index, amplitude=9000):
    values = []
    for n in range(BLOCK):
        t = (index * BLOCK + n) / 48000
        sample = int(amplitude * math.sin(2 * math.pi * 330 * t) +
                     2500 * math.sin(2 * math.pi * 4100 * t) +
                     ((index * 7919 + n * 104729) % 4001 - 2000))
        values += (sample, -sample // 2)
    return struct.pack(f"<{len(values)}h", *values)


class _Reader(threading.Thread):
    """Reads a raw HTTP stream into memory until the server closes it."""

    def __init__(self, port, path="/vynl.mp3"):
        super().__init__(daemon=True)
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                break
            head += chunk
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {}
        for line in lines[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                self.headers[key.strip().lower()] = value.strip()
        self.data = bytearray()
        self.done = threading.Event()

    def run(self):
        try:
            while True:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                self.data += chunk
        except OSError:
            pass
        finally:
            self.done.set()

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return predicate()


class LivePcmStreamTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.stream = LivePcmStream(self.stop, port=0)
        self.stream.start()
        self.addCleanup(self.stream.close)

    def publish_for(self, seconds, start_index=0, silent=False):
        blocks = int(seconds / BLOCK_S)
        started = time.monotonic()
        for index in range(blocks):
            self.stream.publish(bytes(960) if silent else sine_block(start_index + index))
            delay = started + (index + 1) * BLOCK_S - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        return start_index + blocks

    def test_headers_and_routes(self):
        reader = _Reader(self.stream.port)
        headers = reader.headers
        reader.close()
        self.assertEqual(reader.status, 200)
        self.assertEqual(headers["content-type"], "audio/mpeg")
        self.assertNotIn("content-length", headers)
        self.assertIn("no-cache", headers["cache-control"])
        connection = http.client.HTTPConnection("127.0.0.1", self.stream.port, timeout=5)
        connection.request("HEAD", "/vynl.mp3")
        head = connection.getresponse()
        self.assertEqual(head.status, 200)
        self.assertEqual(head.getheader("Content-Type"), "audio/mpeg")
        connection.close()
        connection = http.client.HTTPConnection("127.0.0.1", self.stream.port, timeout=5)
        connection.request("GET", "/other")
        self.assertEqual(connection.getresponse().status, 404)
        connection.close()

    def test_stream_is_valid_mp3_across_input_gap_and_forced_encoder_stall(self):
        produced = []
        real_push = chromecast._Listener.push

        def spy_push(listener, items):
            if listener is spy:
                produced.extend(items)
                return
            real_push(listener, items)

        spy = chromecast._Listener("spy")
        reader = _Reader(self.stream.port)
        self.assertTrue(wait_until(lambda: self.stream.listener_count() == 1))
        self.stream._add_listener(spy)
        reader.start()
        with mock.patch.object(chromecast._Listener, "push", spy_push):
            index = self.publish_for(.6)
            time.sleep(.4)                     # audio callback stops: encoder makes silence
            index = self.publish_for(.4, index)
            stall = threading.Event()
            real_drain = self.stream._drain_pcm

            def stalled_drain():
                if not stall.is_set():
                    stall.set()
                    time.sleep(.8)             # encoder thread wedged -> listener timeout path
                return real_drain()

            with mock.patch.object(self.stream, "_drain_pcm", stalled_drain):
                index = self.publish_for(1.2, index)
            self.publish_for(.5, index)
            time.sleep(.3)
        reader.close()
        reader.done.wait(5)
        data = bytes(reader.data)
        self.assertGreater(len(data), 50 * 576)
        frames = parse_frames(data)            # raises on any sync/trailing-byte problem
        self.assertEqual({(f[2], f[3], f[4]) for f in frames}, {(192, 48000, 2)})
        self.assertEqual({f[1] for f in frames}, {576})
        self.assertGreater(self.stream.stats["synthetic_silence_blocks"], 0)
        self.assertGreater(self.stream.stats["silence_frames_inserted"], 0)

        # Bit-reservoir integrity: every live frame must see exactly the same
        # reservoir bytes it saw in the encoder's original continuous stream.
        original = b"".join(frame for _seq, frame, _prev in produced)
        original_frames = parse_frames(original)
        original_md = payloads(original, original_frames)
        received_md = payloads(data, frames)
        index_of = {original[o:o + n]: i for i, (o, n, *_rest) in enumerate(original_frames)}

        def reservoir(md, position, mdb):
            stream = b"".join(md[max(0, position - 2):position])
            return stream[len(stream) - mdb:] if mdb <= len(stream) else None

        checked = 0
        for position, (offset, length, *_rest, mdb) in enumerate(frames):
            frame = data[offset:offset + length]
            source = index_of.get(frame)
            if source is None or mdb == 0 or source < 2:
                continue
            self.assertEqual(reservoir(received_md, position, mdb),
                             reservoir(original_md, source, mdb),
                             f"broken bit reservoir at received frame {position}")
            checked += 1
        self.assertGreater(checked, 40)

    def test_listener_disconnect_is_cleaned_up(self):
        reader = _Reader(self.stream.port)
        reader.start()
        self.assertTrue(wait_until(lambda: self.stream.listener_count() == 1))
        reader.close()
        self.publish_for(.3)
        self.assertTrue(wait_until(lambda: self.stream.listener_count() == 0, 3.0))
        self.assertFalse(self.stream._has_listeners)
        self.stream.publish(bytes(960))
        self.assertTrue(self.stream.pcm_queue.empty())

    def test_publish_never_blocks_with_stalled_listener(self):
        # macOS loopback ignores small SO_RCVBUF (~330 KB is buffered), so a
        # real non-reading socket takes ~14 s to stall. Simulate the stalled
        # speaker at the socket-write level instead: write() blocks, then the
        # send timeout fires, exactly as sendall() would.
        class StalledWriter:
            def __init__(self):
                self.entered = threading.Event()

            def write(self, _data):
                self.entered.set()
                time.sleep(1.5)
                raise socket.timeout("timed out")

            def flush(self):
                pass

        stalled = chromecast._Listener("stalled")
        writer = StalledWriter()
        self.assertTrue(self.stream._add_listener(stalled))

        def serve():
            try:
                self.stream._serve_listener(stalled, writer)
            except OSError:
                pass
            finally:
                self.stream._remove_listener(stalled)

        threading.Thread(target=serve, daemon=True).start()
        healthy = _Reader(self.stream.port)
        healthy.start()
        self.assertTrue(wait_until(lambda: self.stream.listener_count() == 2))
        durations = []
        started = time.monotonic()
        for index in range(int(2.5 / BLOCK_S)):
            before = time.perf_counter()
            self.stream.publish(sine_block(index % 50))
            durations.append(time.perf_counter() - before)
            self.assertLessEqual(len(self.stream.pcm_queue), chromecast.PCM_QUEUE_BLOCKS)
            self.assertLessEqual(len(stalled.frames), chromecast.LISTENER_QUEUE_FRAMES)
            delay = started + (index + 1) * BLOCK_S - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        durations.sort()
        p99 = durations[int(len(durations) * .99)]
        # A deque append costs < 1 us; what remains is GIL hand-over latency
        # (sys.getswitchinterval() = 5 ms) shared by any Python code on the
        # callback thread. A blocking publish would show the writer's 1.5 s.
        self.assertLess(durations[len(durations) // 2], .0005)
        self.assertLess(p99, .010, f"publish p99 {p99 * 1e3:.3f} ms")
        self.assertLess(durations[-1], .5)  # OS scheduling noise only; never the 1.5 s write
        self.assertTrue(writer.entered.is_set())
        self.assertTrue(wait_until(lambda: self.stream.listener_count() == 1, 3.0))
        self.assertGreater(self.stream.stats["listener_frames_dropped"], 0)  # drop-oldest
        self.assertGreater(len(healthy.data), 80 * 576)
        parse_frames(bytes(healthy.data)[:len(healthy.data) // 576 * 576])
        healthy.close()

    def test_close_ends_listeners_and_frees_port(self):
        reader = _Reader(self.stream.port)
        reader.start()
        self.assertTrue(wait_until(lambda: self.stream.listener_count() == 1))
        port = self.stream.port
        self.stream.close()
        self.assertTrue(reader.done.wait(3.0))
        self.assertFalse(self.stream.running)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=.5).close()
        reader.close()

    def test_port_in_use_falls_back_to_another_port(self):
        blocker = socket.socket()
        blocker.bind(("0.0.0.0", 0))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        busy = blocker.getsockname()[1]
        other = LivePcmStream(threading.Event(), port=busy)
        try:
            port = other.start()
            self.assertNotEqual(port, busy)
            self.assertEqual(other.stream_url("10.0.0.2"), f"http://10.0.0.2:{port}/vynl.mp3")
        finally:
            other.close()

    def test_silence_frame_is_self_contained_and_bridge_keeps_tail(self):
        silent = LivePcmStream._make_silence_mp3()
        (offset, length, bitrate, rate, channels, mdb), = parse_frames(silent)
        self.assertEqual((length, bitrate, rate, channels, mdb), (576, 192, 48000, 2, 0))
        previous = bytes(range(256)) * 3
        previous = silent[:4] + previous[:572]
        bridge = LivePcmStream._bridge(previous)
        self.assertEqual(len(bridge), 576)
        self.assertEqual(bridge[:36], silent[:36])
        self.assertGreaterEqual(chromecast.LivePcmStream._bridge_factory.tail_capacity, 511)
        self.assertEqual(bridge[-511:], previous[-511:])


if __name__ == "__main__":
    unittest.main()
