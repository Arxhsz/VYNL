"""derive_state table and ReceiverEngine event handling (contract §1, §3.1, §3.3)."""
import math
import socket
import threading
import time
import unittest
from unittest import mock

from test_core_fake_device import FakeDevice
from vynl.core import receiver as receiver_module
from vynl.core.connection_state import ConnectionState as CS
from vynl.core.connection_state import StateInputs, derive_state
from vynl.core.jitter_buffer import JitterBuffer
from vynl.core.pairing import PairingRecord
from vynl.core.protocol import (ACK_CHALLENGE, ACK_OK, ACK_UNAUTHORIZED, DEV_AUDIO_TAG,
                                DEV_PAIRED, DEV_STREAM_REQUESTED, DEV_STREAMING, FORMAT_S16,
                                FORMAT_S24, encode_ack_v1, encode_ack_v2, encode_audio)
from vynl.core.receiver import NetworkLoopMixin, ReceiverEngine
from vynl.integrations.device_api import DeviceApi

DEV = ("192.168.1.40", 5004)
DEV2 = ("192.168.1.77", 5004)
KEY = bytes(range(32))
RID = bytes(range(0xA0, 0xB0))


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


class DeriveStateTests(unittest.TestCase):
    def test_transition_table(self):
        peer = DEV
        cases = [
            (StateInputs(running=False, socket_ok=False), CS.DISCONNECTED),
            (StateInputs(socket_ok=False, fatal="bind_failed"), CS.ERROR),
            (StateInputs(fatal="not_authorized", peer=peer, audio_age=0.1), CS.ERROR),
            (StateInputs(), CS.DISCOVERING),
            (StateInputs(peer=peer, audio_age=0.2, jitter_playing=True, ack_age=9), CS.STREAMING),
            (StateInputs(peer=peer, audio_age=0.75, jitter_playing=False), CS.BUFFERING),
            (StateInputs(peer=peer, audio_age=0.76, ack_age=3.6, lease_ok=True), CS.RECONNECTING),
            (StateInputs(peer=peer, ack_age=0.4, lease_ok=False), CS.DEVICE_FOUND),
            (StateInputs(peer=peer, ack_age=0.4, lease_ok=True, dev_stream_requested=True),
             CS.WAITING_FOR_STREAM),
            (StateInputs(peer=peer, ack_age=0.4, lease_ok=True, dev_stream_requested=False), CS.CONNECTED),
            (StateInputs(peer=peer, ack_age=0.4, lease_ok=True, dev_stream_requested=None), CS.CONNECTED),
            (StateInputs(peer=peer, ack_age=3.5, lease_ok=True), CS.CONNECTED),
        ]
        for inputs, expected in cases:
            self.assertEqual(derive_state(inputs), expected, inputs)

    def test_derive_ignores_totals(self):
        # Pure function of recent facts: stale audio and stale ACK -> reconnecting.
        self.assertEqual(derive_state(StateInputs(peer=DEV, audio_age=math.inf, ack_age=math.inf)),
                         CS.RECONNECTING)


class FakeSock:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((bytes(data), addr))

    def close(self):
        pass


class EngineHarness:
    def __init__(self, **kwargs):
        self.t = 1000.0
        self.wall_offset = 5e8
        self.events = []
        self.jitter = JitterBuffer()
        self.engine = ReceiverEngine(self.jitter, port=5004, clock=lambda: self.t,
                                     wall_clock=lambda: self.t + self.wall_offset,
                                     on_event=lambda k, v: self.events.append((k, v)), **kwargs)
        e = self.engine
        e.sock = FakeSock()
        e.running = True
        e.last_mono = self.t
        e.last_wall = self.t + self.wall_offset
        e.discover_since = self.t
        e.next_hello = self.t

    def step(self, dt=0.05):
        self.t += dt
        self.engine._tick(self.t, self.t + self.wall_offset)
        self.engine._update_state()
        return self.engine.state

    def run(self, seconds, dt=0.05):
        for _ in range(int(round(seconds / dt))):
            self.step(dt)
        return self.engine.state

    def sent(self):
        out, self.engine.sock.sent = self.engine.sock.sent, []
        return out

    def ack(self, status=ACK_OK, flags=DEV_STREAM_REQUESTED, fmt=FORMAT_S16, boot_id=0x1111,
            session=5, counter=None, src=DEV, key=None, challenge=b"\x01" * 8, token=None, ctl_seq=0):
        e = self.engine
        if key == b"":
            k_udp = None                      # explicit untagged ACK
        else:
            k_udp = key if key is not None else (e.pairing.k_udp if e.pairing else None)
        if counter is None and e.counter <= e.highest_echo:
            e._send_hello(self.t)             # a fresh HELLO to answer
        data = encode_ack_v2(status, 5004, e.token if token is None else token, fmt, flags, ctl_seq,
                             boot_id, session, e.counter if counter is None else counter,
                             challenge if k_udp else bytes(8), k_udp)
        e.handle_datagram(data, src, self.t)
        e._update_state()
        return e.state

    def audio(self, seq, session=5, fmt=FORMAT_S16, src=DEV, version=2):
        payload = bytes(960 if fmt == FORMAT_S16 else 1440)
        self.engine.handle_datagram(encode_audio(version, session, seq, payload, fmt), src, self.t)


def paired_record():
    return PairingRecord(bytes(16), RID, KEY)


class DiscoveryTests(unittest.TestCase):
    def test_broadcast_v2_then_v1_fallback_then_lock(self):
        h = EngineHarness()
        h.step()
        sent = h.sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual((len(sent[0][0]), sent[0][1]), (56, ("255.255.255.255", 5004)))
        h.run(1.9)
        self.assertTrue(all(len(d) == 56 for d, _ in h.sent()))
        h.run(2.0)
        sizes = [len(d) for d, _ in h.sent()]
        self.assertIn(12, sizes)
        self.assertIn(56, sizes)
        self.assertEqual(h.engine.state, CS.DISCOVERING)
        # A v1 ACK locks to v1 (v0.13 device).
        h.engine.handle_datagram(encode_ack_v1(5004, h.engine.token), DEV, h.t)
        h.step()
        self.assertEqual((h.engine.locked_version, h.engine.peer_ip), (1, DEV[0]))
        self.assertEqual(h.engine.state, CS.CONNECTED)  # v1: stream intent unknown
        h.run(2)
        self.assertTrue(all(len(d) == 12 and a == DEV for d, a in h.sent()))
        h.audio(1, version=1)
        self.assertEqual(h.step(), CS.BUFFERING)

    def test_v2_ack_wins_and_unicast(self):
        h = EngineHarness()
        h.run(3)          # alternating v1/v2 now
        h.sent()
        self.assertEqual(h.ack(), CS.WAITING_FOR_STREAM)
        self.assertEqual(h.engine.locked_version, 2)
        h.engine.handle_datagram(encode_ack_v1(5004, h.engine.token), DEV, h.t)  # stray v1 ignored
        self.assertEqual(h.engine.locked_version, 2)
        h.run(2)
        self.assertTrue(all(len(d) == 56 and a == DEV for d, a in h.sent()))
        self.assertIn(("peer_found", DEV[0]), h.events)

    def test_ack_validation(self):
        h = EngineHarness()
        h.run(1)
        bad_cases = [dict(token=h.engine.token ^ 1), dict(src=(DEV[0], 6000)),
                     dict(counter=h.engine.counter + 1), dict(key=KEY)]  # tagged while unpaired
        for kwargs in bad_cases:
            h.ack(**kwargs)
            self.assertIsNone(h.engine.peer, kwargs)
        h.ack(counter=h.engine.counter)
        self.assertIsNotNone(h.engine.peer)
        before = h.engine.stats["stale_acks"]
        h.ack(counter=h.engine.counter)       # replayed / reordered echo
        self.assertEqual(h.engine.stats["stale_acks"], before + 1)

    def test_device_filter(self):
        h = EngineHarness(device="192.168.1.77")
        h.step()
        self.assertEqual(h.sent()[0][1], DEV2)
        h.ack(src=DEV)
        self.assertIsNone(h.engine.peer)
        h.ack(src=DEV2)
        self.assertEqual(h.engine.peer_ip, DEV2[0])

    def test_ack_timeout_then_rediscovery(self):
        h = EngineHarness()
        h.step()
        h.ack()
        for seq in range(70):
            h.audio(seq)
        self.assertEqual(h.step(), CS.BUFFERING)
        # Audio keeps state alive although ACKs are lost (rows 4/5 before 6).
        for seq in range(70, 150):
            h.audio(seq)
            self.assertEqual(h.step(), CS.BUFFERING)
        self.assertTrue(h.engine.snapshot()["ack_stale"])
        h.run(1.0)
        self.assertEqual(h.engine.state, CS.RECONNECTING)
        dests = {a for _, a in h.sent()}
        self.assertEqual(dests, {DEV, ("255.255.255.255", 5004)})   # alternates unicast/broadcast
        h.run(5.5)
        self.assertEqual(h.engine.state, CS.DISCOVERING)
        self.assertIsNone(h.engine.peer)
        self.assertEqual(h.engine.stats["peer_losses"], 1)
        self.assertEqual(len(h.jitter.pending), 0)
        self.assertEqual(h.engine.challenge, bytes(8))
        h.sent()
        h.run(1)
        self.assertEqual({a for _, a in h.sent()}, {("255.255.255.255", 5004)})
        h.ack(src=DEV2)                       # device came back elsewhere: accepted after invalidation
        self.assertEqual(h.engine.peer_ip, DEV2[0])

    def test_audio_validation(self):
        h = EngineHarness()
        h.step()
        h.audio(1)                            # no peer yet
        self.assertEqual(h.engine.stats["foreign_audio"], 1)
        h.ack(fmt=FORMAT_S16)
        h.audio(1, src=DEV2)                  # not from peer
        h.audio(2, fmt=FORMAT_S24)            # format not granted
        h.audio(3, version=1)                 # version mismatch
        self.assertEqual(h.engine.stats["audio_packets"], 0)
        self.assertEqual(h.engine.stats["audio_invalid"], 2)
        h.audio(4)
        self.assertEqual(h.engine.stats["audio_packets"], 1)
        h.ack(fmt=FORMAT_S24, session=6)
        h.audio(5, session=6, fmt=FORMAT_S24)
        self.assertEqual(h.jitter.fmt, FORMAT_S24)
        self.assertEqual(h.engine.snapshot()["format"], "s24")

    def test_unpaired_device_paired_hint(self):
        h = EngineHarness()
        h.step()
        self.assertEqual(h.ack(status=ACK_UNAUTHORIZED, flags=DEV_PAIRED, boot_id=0, session=0),
                         CS.DEVICE_FOUND)
        self.assertEqual(h.engine.hint, "pair_required")


class EventTests(unittest.TestCase):
    def test_device_reboot_flushes_session(self):
        h = EngineHarness()
        h.step()
        h.ack(boot_id=0xAAAA, session=5)
        for seq in range(10):
            h.audio(seq, session=5)
        h.step()
        h.ack(boot_id=0xBBBB, session=9)
        self.assertEqual(h.engine.stats["device_reboots"], 1)
        self.assertEqual(h.engine.snapshot()["boot_id"], "0000bbbb")
        self.assertEqual(len(h.jitter.pending), 0)
        before = h.jitter.late
        h.audio(10, session=5)                # stale pre-reboot packet in flight
        self.assertEqual(h.jitter.late, before + 1)
        h.audio(0, session=9)
        self.assertEqual(h.jitter.session, 9)
        self.assertIn(("device_reboot", "0000bbbb"), h.events)

    def _sleep_wake(self, mono_dt, wall_dt):
        h = EngineHarness()
        h.step()
        h.ack()
        for seq in range(70):
            h.audio(seq)
        h.step()
        h.sent()
        h.t += mono_dt
        h.wall_offset += wall_dt - mono_dt
        self.assertEqual(h.step(0), CS.RECONNECTING)
        self.assertEqual(h.engine.stats["clock_jumps"], 1)
        self.assertEqual(len(h.jitter.pending), 0)
        self.assertIsNotNone(h.engine.peer)   # peer kept until PEER_LOST_S
        h.run(0.3, dt=0.05)
        burst = h.sent()
        self.assertEqual(len(burst), 3)       # 3 HELLOs 100 ms apart, then 0.5 s cadence
        self.assertEqual({a for _, a in burst}, {DEV, ("255.255.255.255", 5004)})
        token, counter = h.engine.token, h.engine.counter
        self.assertEqual(h.ack(), CS.WAITING_FOR_STREAM)
        self.assertEqual((h.engine.token, h.engine.counter), (token, counter))

    def test_sleep_wake_wall_jump(self):
        # macOS: monotonic may not advance across sleep, wall clock does.
        self._sleep_wake(mono_dt=0.05, wall_dt=30.0)

    def test_monotonic_jump(self):
        self._sleep_wake(mono_dt=30.0, wall_dt=30.0)

    def test_paired_ip_change(self):
        h = EngineHarness(pairing=paired_record())
        h.step()
        self.assertEqual(h.ack(status=ACK_CHALLENGE, flags=DEV_PAIRED, session=0), CS.DEVICE_FOUND)
        self.assertEqual(h.engine.challenge, b"\x01" * 8)
        self.assertEqual(h.ack(), CS.WAITING_FOR_STREAM)
        h.step()
        h.ack(src=DEV2)                       # fresh lease: other IP is not accepted
        self.assertEqual((h.engine.peer_ip, h.engine.stats["foreign_acks"]), (DEV[0], 1))
        h.run(4.0)                            # ACK stale (> 3.5 s), DHCP moved the device
        h.ack(src=DEV2)
        self.assertEqual((h.engine.peer_ip, h.engine.stats["ip_changes"]), (DEV2[0], 1))
        self.assertIn(("ip_changed", DEV2[0]), h.events)

    def test_unpaired_ip_change_only_after_invalidation(self):
        h = EngineHarness()
        h.step()
        h.ack()
        h.run(4.0)
        h.ack(src=DEV2)
        self.assertEqual(h.engine.peer_ip, DEV[0])

    def test_paired_hello_is_tagged_and_echoes_challenge(self):
        from vynl.core.protocol import parse_hello_v2
        h = EngineHarness(pairing=paired_record(), want_s24=True, want_audio_tag=True)
        h.step()
        hello = parse_hello_v2(h.sent()[0][0], h.engine.pairing.k_udp)
        self.assertTrue(hello["tag_valid"])
        self.assertEqual((hello["receiver_id"], hello["challenge"], hello["caps"]), (RID, bytes(8), 0x03))
        h.ack(status=ACK_CHALLENGE, flags=DEV_PAIRED)
        h.run(0.6)
        hello = parse_hello_v2(h.sent()[-1][0], h.engine.pairing.k_udp)
        self.assertEqual(hello["challenge"], b"\x01" * 8)
        self.assertGreater(hello["counter"], 1)
        # Paired desktops never send v1, even after the fallback delay.
        h.run(3)
        self.assertTrue(all(len(d) == 56 for d, _ in h.sent()))

    def test_paired_rejects_bad_tag_and_tracks_unauthorized(self):
        h = EngineHarness(pairing=paired_record())
        h.step()
        h.ack(key=bytes(32))                  # wrong key
        self.assertEqual(h.engine.stats["bad_tags"], 1)
        for _ in range(3):
            h.step(1.0)
            h.ack(status=ACK_UNAUTHORIZED, flags=DEV_PAIRED, key=b"", boot_id=0, session=0)
        self.assertIsNone(h.engine.peer)
        self.assertEqual((h.engine.fatal, h.engine.state), ("not_authorized", CS.ERROR))
        h.ack()                               # valid tagged ACK clears it
        self.assertIsNone(h.engine.fatal)
        self.assertEqual(h.engine.state, CS.WAITING_FOR_STREAM)

    def test_paired_device_unpaired_after_5s_untagged(self):
        h = EngineHarness(pairing=paired_record())
        for _ in range(12):
            h.step(0.5)
            h.ack(key=b"")                    # untagged open-mode ACKs
        self.assertEqual(h.engine.fatal, "device_unpaired")
        self.assertIsNone(h.engine.peer)
        h.engine.set_pairing(None)            # user forgets pairing -> open mode
        h.engine._apply_pending(h.t)
        self.assertIsNone(h.engine.fatal)
        h.step()
        self.assertEqual(h.ack(key=b""), CS.WAITING_FOR_STREAM)

    def test_ctl_seq_event_and_audio_tag_grant(self):
        h = EngineHarness(pairing=paired_record(), want_audio_tag=True)
        h.step()
        h.ack(flags=DEV_PAIRED | DEV_AUDIO_TAG | DEV_STREAMING | DEV_STREAM_REQUESTED, ctl_seq=4)
        self.assertIn(("ctl_seq", 4), h.events)
        self.assertTrue(h.engine.audio_tag_granted)
        h.audio(1)                            # untagged audio while tags granted -> rejected
        self.assertEqual(h.engine.stats["audio_packets"], 0)

    def test_stream_restore_nudges_device(self):
        calls = []

        class Api:
            def __init__(self, ip, bearer):
                calls.append((ip, bearer))

            def stream_start(self):
                return mock.Mock(ok=True)

        h = EngineHarness(device_api_factory=Api)
        h.step()
        for _ in range(100):
            h.step(0.05)
            h.ack(flags=DEV_STREAM_REQUESTED)     # requested but not STREAMING
        deadline = time.time() + 1
        while not calls and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(calls, [(DEV[0], None)])
        self.assertEqual(h.engine.stats["stream_restores"], 1)


class SocketTests(unittest.TestCase):
    def test_eaddrinuse_retries_instead_of_crashing(self):
        port = free_udp_port()
        blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        blocker.bind(("0.0.0.0", port))
        engine = ReceiverEngine(JitterBuffer(), port=port, device="127.0.0.1",
                                device_port=free_udp_port(), bind_retry_s=0.2)
        engine.start()
        try:
            deadline = time.time() + 2
            while engine.snapshot()["fatal"] != "bind_failed" and time.time() < deadline:
                time.sleep(0.02)
            snap = engine.snapshot()
            self.assertEqual((snap["fatal"], snap["fatal_detail"]), ("bind_failed", "EADDRINUSE"))
            time.sleep(0.1)
            self.assertEqual(engine.state, CS.ERROR)
            self.assertTrue(engine._thread.is_alive())
            blocker.close()
            deadline = time.time() + 2
            while engine.snapshot()["fatal"] is not None and time.time() < deadline:
                time.sleep(0.02)
            snap = engine.snapshot()
            self.assertIsNone(snap["fatal"])
            self.assertTrue(snap["socket_ok"])
            self.assertGreaterEqual(snap["bind_failures"], 1)
            time.sleep(0.1)
            self.assertEqual(engine.state, CS.DISCOVERING)
        finally:
            blocker.close()
            engine.stop()
        self.assertFalse(engine._thread.is_alive())
        self.assertEqual(engine.state, CS.DISCONNECTED)


class LoopbackTests(unittest.TestCase):
    def run_engine(self, device, seconds, until=None, **kwargs):
        jitter = JitterBuffer(150)
        engine = ReceiverEngine(jitter, port=free_udp_port(), device="127.0.0.1",
                                device_port=device.port, **kwargs)
        engine.start()
        stop = threading.Event()

        def consumer():  # stands in for the PortAudio callback
            next_t = time.monotonic()
            while not stop.is_set():
                jitter.pop(time.monotonic())
                next_t += 0.005
                time.sleep(max(0, next_t - time.monotonic()))
        threading.Thread(target=consumer, daemon=True).start()
        deadline = time.time() + seconds
        while time.time() < deadline and not (until and until(engine)):
            time.sleep(0.02)
        return engine, stop

    def test_open_v2_streams(self):
        device = FakeDevice().start()
        engine, stop = self.run_engine(device, 3, lambda e: e.state == CS.STREAMING)
        try:
            self.assertEqual(engine.state, CS.STREAMING)
            snap = engine.snapshot()
            self.assertEqual((snap["hello_version"], snap["format"], snap["auth"]), (2, "s16", "open"))
        finally:
            stop.set()
            engine.stop()
            device.close()

    def test_v013_device_v1_fallback(self):
        device = FakeDevice()
        device.v1_only = True
        device.start()
        engine, stop = self.run_engine(device, 5, lambda e: e.state == CS.STREAMING)
        try:
            self.assertEqual(engine.state, CS.STREAMING)
            self.assertEqual(engine.snapshot()["hello_version"], 1)
        finally:
            stop.set()
            engine.stop()
            device.close()

    def test_paired_s24_tagged_stream_and_reboot(self):
        device = FakeDevice(records={RID: KEY}).start()
        engine, stop = self.run_engine(device, 3, lambda e: e.state == CS.STREAMING,
                                       pairing=paired_record(), want_s24=True, want_audio_tag=True)
        try:
            self.assertEqual(engine.state, CS.STREAMING)
            snap = engine.snapshot()
            self.assertEqual((snap["format"], snap["audio_tag"], snap["auth"]), ("s24", True, "paired"))
            self.assertEqual(snap["jitter"]["format"], "s24")
            self.assertEqual(snap["fingerprint"], "630dcd2966c43366")
            device.reboot()
            deadline = time.time() + 3
            while time.time() < deadline and not (engine.snapshot()["device_reboots"] and
                                                  engine.state == CS.STREAMING):
                time.sleep(0.02)
            self.assertEqual(engine.snapshot()["device_reboots"], 1)
            self.assertEqual(engine.state, CS.STREAMING)
        finally:
            stop.set()
            engine.stop()
            device.close()

    def test_stream_restore_over_http(self):
        device = FakeDevice(send_audio=False).start()
        http = device.start_http()
        with mock.patch.object(receiver_module, "RESTORE_STALL_S", 0.3):
            engine, stop = self.run_engine(device, 4, lambda e: e.state == CS.STREAMING,
                                           device_api_factory=lambda ip, b: DeviceApi(http, b))
        try:
            self.assertEqual(engine.state, CS.STREAMING)
            self.assertEqual(engine.snapshot()["stream_restores"], 1)
            self.assertIn("/api/stream/start", [r[1] for r in device.http_requests])
        finally:
            stop.set()
            engine.stop()
            device.close()


class MixinAdapterTests(unittest.TestCase):
    def test_gui_adapter_keeps_attributes(self):
        import queue
        port = free_udp_port()
        device = FakeDevice().start()

        class Gui(NetworkLoopMixin):
            pass
        gui = Gui()
        gui.jitter = JitterBuffer(150)
        gui.port, gui.device, gui.broadcast = port, "127.0.0.1", "255.255.255.255"
        gui.stop = threading.Event()
        gui.messages = queue.Queue()
        gui.peer_ip = None
        gui.conn_state = CS.DISCONNECTED
        with mock.patch("vynl.core.pairing.load_pairing", return_value=None):
            engine = gui.create_receiver_engine()
        engine.device_port = device.port
        thread = threading.Thread(target=gui.network_loop, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 3
            while gui.conn_state not in (CS.BUFFERING, CS.STREAMING) and time.time() < deadline:
                time.sleep(0.02)
            self.assertIn(gui.conn_state, (CS.BUFFERING, CS.STREAMING))
            self.assertEqual(gui.peer_ip, "127.0.0.1")
            kinds = set()
            while not gui.messages.empty():
                kinds.add(gui.messages.get()[0])
            self.assertTrue({"conn-state", "status", "engine-event"} <= kinds)
            self.assertEqual(gui.receiver_snapshot()["peer_ip"], "127.0.0.1")
        finally:
            gui.stop.set()
            thread.join(1)
            device.close()


if __name__ == "__main__":
    unittest.main()
