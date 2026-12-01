"""Re-pairing after the device forgot this Mac or is paired with others (§2.6).

Fake-device end-to-end: the engine must find a pairing target although no
peer is accepted, pause HELLOs (no lease capture in open mode), and both
"Pair again" and "Forget pairing" must recover streaming.
"""
import threading
import time
import unittest
from unittest import mock

from test_core_fake_device import FakeDevice
from test_core_state import DEV, DEV2, EngineHarness, free_udp_port, paired_record
from vynl.core import receiver as receiver_module
from vynl.core.connection_state import ConnectionState as CS
from vynl.core.jitter_buffer import JitterBuffer
from vynl.core.pairing import start_pairing
from vynl.core.protocol import ACK_UNAUTHORIZED, DEV_PAIRED
from vynl.core.receiver import ReceiverEngine
from vynl.ui.pairing_panel import PairingPanelMixin


def wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class RepairLoopbackTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(receiver_module, "DEVICE_UNPAIRED_AFTER_S", 1.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self, device):
        self.device = device.start()
        self.http = device.start_http()
        self.http_port = int(self.http.rsplit(":", 1)[1])
        self.jitter = JitterBuffer(150)
        self.engine = ReceiverEngine(self.jitter, port=free_udp_port(), device="127.0.0.1",
                                     device_port=device.port, bind_host="127.0.0.1",
                                     pairing=paired_record(), auto_restore_stream=False)
        self.engine.start()
        stop = threading.Event()

        def consumer():
            while not stop.is_set():
                self.jitter.pop(time.monotonic())
                time.sleep(0.005)
        threading.Thread(target=consumer, daemon=True).start()
        self.addCleanup(device.close)
        self.addCleanup(self.engine.stop)
        self.addCleanup(stop.set)

    def assert_paused_with_target(self, fatal):
        engine = self.engine
        self.assertTrue(wait_for(lambda: engine.fatal == fatal, 6), engine.snapshot())
        snap = engine.snapshot()
        self.assertEqual((snap["state"], snap["peer_ip"], snap["candidate_ip"], snap["hello_hold"]),
                         (CS.ERROR.value, None, "127.0.0.1", True))
        self.assertEqual(engine.device_ip_hint(), "127.0.0.1")
        time.sleep(0.2)                     # let in-flight HELLOs land
        before = len(self.device.hellos)
        time.sleep(1.2)                     # > 2 HELLO intervals
        self.assertEqual(len(self.device.hellos), before, "HELLOs must pause")

    def pair_again(self):
        self.device.open_window()
        host = f"{self.engine.device_ip_hint()}:{self.http_port}"
        session = start_pairing(host, receiver_name="test", path=False)
        self.assertEqual(session.step, "enter_code", session.message)
        threading.Timer(0.2, self.device.press_knob).start()
        result = session.confirm(f"{self.device.pairing['sas']:06d}", poll_interval=0.05)
        self.assertTrue(result.ok, result)
        self.engine.set_pairing(session.record)
        return session.record

    def assert_streams(self, auth):
        engine = self.engine
        self.assertTrue(wait_for(lambda: engine.state == CS.STREAMING, 5), engine.snapshot())
        snap = engine.snapshot()
        self.assertEqual((snap["auth"], snap["fatal"], snap["hello_hold"]), (auth, None, False))

    def test_device_forgot_this_mac_pair_again(self):
        self.start(FakeDevice())                         # Forget All -> open mode
        self.assert_paused_with_target("device_unpaired")
        record = self.pair_again()
        self.assertIn(record.receiver_id, self.device.records)
        self.assert_streams("paired")

    def test_device_forgot_this_mac_forget_pairing_falls_back_to_open(self):
        self.start(FakeDevice())
        self.assert_paused_with_target("device_unpaired")
        self.engine.set_pairing(None)                    # Forget pairing
        self.assert_streams("open")

    def test_device_paired_with_someone_else_pair_again(self):
        other = bytes(range(0x10, 0x20))
        self.start(FakeDevice(records={other: bytes(32)}))
        self.assert_paused_with_target("not_authorized")
        self.pair_again()
        self.assertEqual(len(self.device.records), 2)
        self.assert_streams("paired")


class RepairUnitTests(unittest.TestCase):
    def test_second_device_rejecting_us_never_pauses_discovery(self):
        h = EngineHarness(pairing=paired_record())
        for _ in range(8):
            h.step(0.5)
            h.ack()                                       # our VYNL accepts us
            h.ack(status=ACK_UNAUTHORIZED, flags=DEV_PAIRED, key=b"", boot_id=0, session=0,
                  src=DEV2)                               # another VYNL rejects us
        self.assertIsNone(h.engine.fatal)
        self.assertFalse(h.engine.hello_hold)
        self.assertEqual(h.engine.peer_ip, DEV[0])

    def test_hold_stops_hellos_and_pairing_change_resumes(self):
        h = EngineHarness(pairing=paired_record())
        for _ in range(12):
            h.step(0.5)
            h.ack(key=b"")
        self.assertEqual(h.engine.fatal, "device_unpaired")
        self.assertIn(("pair_candidate", DEV[0]), h.events)
        h.sent()
        h.run(3.0)
        self.assertEqual(h.sent(), [])
        h.engine.set_pairing(paired_record())             # paired again
        h.engine._apply_pending(h.t)
        h.step()
        self.assertTrue(h.sent())

    def test_pairing_panel_targets_candidate_then_last_ip(self):
        class Panel(PairingPanelMixin):
            peer_ip = None
            device = None
            pairing_record = None
        panel = Panel()
        record = paired_record()
        record.last_ip = "10.0.0.9"
        panel.pairing_record = record
        panel.receiver_engine = ReceiverEngine(JitterBuffer(), port=free_udp_port(), pairing=record)
        self.assertEqual(panel.pairing_device_ip(), "10.0.0.9")
        panel.receiver_engine.candidate_ip = "10.0.0.7"
        self.assertEqual(panel.pairing_device_ip(), "10.0.0.7")
        panel.receiver_engine = None
        panel.pairing_record = None
        panel.device = "10.0.0.5"
        self.assertEqual(panel.pairing_device_ip(), "10.0.0.5")


if __name__ == "__main__":
    unittest.main()
