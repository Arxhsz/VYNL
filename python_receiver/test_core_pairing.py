"""Pairing client, credential storage and device HTTP API (contract §2, §4, §5, §8)."""
import json
import logging
import os
import stat
import tempfile
import threading
import unittest

from test_core_fake_device import FakeDevice
from vynl.core import crypto
from vynl.core.pairing import (PairingRecord, forget_pairing, load_pairing, normalize_code,
                               save_pairing, start_pairing, update_last_ip)
from vynl.integrations.device_api import DeviceApi, order_outputs, sanitize_text


class PairingFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "VYNL", "pairing.json")
        self.device = FakeDevice()
        self.host = self.device.start_http()
        self.device.open_window()

    def tearDown(self):
        self.device.close()
        self.tmp.cleanup()

    def device_code(self):
        return f"{self.device.pairing['sas']:06d}"

    def test_happy_path(self):
        logs = []
        handler = logging.Handler()
        handler.emit = lambda record: logs.append(record.getMessage())
        logger = logging.getLogger("vynl")
        logger.addHandler(handler)
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            session = start_pairing(self.host, receiver_name="Studio’s MacBook Pro", path=self.path)
            self.assertEqual(session.step, "enter_code", session.message)
            code = self.device_code()
            awaiting = []

            def knob(result):
                awaiting.append(result.message)
                threading.Timer(0.2, self.device.press_knob).start()
            result = session.confirm(code[:3] + " " + code[3:], on_awaiting_button=knob, poll_interval=0.05)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        self.assertTrue(result.ok, result)
        self.assertEqual(awaiting, ["Code accepted. Press the VYNL knob."])
        key = self.device.records[session.record.receiver_id]
        self.assertEqual(session.record.key, key)
        self.assertEqual(result.fingerprint, crypto.fingerprint(key))
        self.assertEqual(session.record.receiver_name, "Studio?s MacBook Pro")
        # Stored 0600 in a 0700 directory, readable back.
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.path)).st_mode), 0o700)
        loaded = load_pairing(self.path)
        self.assertEqual((loaded.key, loaded.device_id, loaded.last_ip),
                         (key, self.device.device_id, "127.0.0.1"))
        # No key, bearer, code or SAS in logs/repr; fingerprint only.
        secrets_ = [key.hex(), loaded.bearer, code]
        text = "\n".join(logs) + repr(loaded) + str(loaded) + repr(session)
        for secret in secrets_:
            self.assertNotIn(secret, text)
        self.assertIn(loaded.fingerprint, text)
        # Bearer authenticates against the paired device.
        api = DeviceApi(self.host, loaded.bearer)
        self.assertTrue(api.stream_start().ok)
        self.assertEqual(DeviceApi(self.host).stream_start().status, 401)
        self.assertNotIn(loaded.bearer, repr(api))

    def test_wrong_code_cancels_without_confirm(self):
        session = start_pairing(self.host, path=self.path)
        code = self.device_code()
        wrong = f"{(int(code) + 1) % 1000000:06d}"
        self.assertEqual(session.submit_code("12345").error, "bad_code")   # retype allowed
        self.assertEqual(session.step, "enter_code")
        result = session.confirm(wrong)
        self.assertFalse(result.ok)
        self.assertEqual((result.error, session.step), ("code_mismatch", "cancelled"))
        self.assertIn("Do NOT press", result.message)
        paths = [r[1] for r in self.device.http_requests]
        self.assertIn("/api/pair/cancel", paths)
        self.assertNotIn("/api/pair/confirm", paths)
        self.assertEqual(self.device.pairing["state"], "cancelled")
        self.assertFalse(os.path.exists(self.path))

    def test_forged_device_confirmation_rejected(self):
        self.device.forge_confirm = True
        session = start_pairing(self.host, path=self.path)
        threading.Timer(0.2, self.device.press_knob).start()
        result = session.confirm(self.device_code(), poll_interval=0.05)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "pairing_tampered")
        self.assertIsNone(session.record)
        self.assertFalse(os.path.exists(self.path))

    def test_commit_mismatch_aborts(self):
        self.device.tamper_commit = True
        session = start_pairing(self.host, path=self.path)
        self.assertEqual((session.step, session.error), ("failed", "pairing_tampered"))

    def test_device_rejects_forged_receiver_confirmation(self):
        session = start_pairing(self.host, path=self.path)
        session._secrets["key"] = bytes(32)       # receiver side derived a different key (MITM)
        result = session.confirm(self.device_code())
        self.assertEqual(result.error, "confirm_failed")
        self.assertEqual(self.device.pairing["state"], "failed")

    def _cancel_posts(self):
        return [r for r in self.device.http_requests if r[1] == "/api/pair/cancel"]

    def test_nonce_failure_cancels_device_window(self):
        original = self.device.http_post

        def post(path, fields, auth):
            if path == "/api/pair/nonce":
                self.device.http_requests.append(("POST", path, auth, fields))
                return 500, {"ok": False, "error": "internal"}
            return original(path, fields, auth)
        self.device.http_post = post
        session = start_pairing(self.host, path=self.path)
        self.assertEqual(session.step, "failed")
        self.assertEqual(len(self._cancel_posts()), 1)
        self.assertEqual(self.device.pairing["state"], "cancelled")

    def test_bad_nonce_response_cancels_device_window(self):
        original = self.device.http_post

        def post(path, fields, auth):
            if path == "/api/pair/nonce":
                self.device.http_requests.append(("POST", path, auth, fields))
                return 200, {"ok": True, "nonce": "zz"}
            return original(path, fields, auth)
        self.device.http_post = post
        session = start_pairing(self.host, path=self.path)
        self.assertEqual((session.step, session.error), ("failed", "bad_response"))
        self.assertEqual(len(self._cancel_posts()), 1)
        self.assertEqual(self.device.pairing["state"], "cancelled")

    def test_confirm_timeout_cancels_device_window(self):
        session = start_pairing(self.host, path=self.path)
        original = self.device.http_post

        def post(path, fields, auth):
            if path == "/api/pair/confirm":
                self.device.http_requests.append(("POST", path, auth, fields))
                return 504, {"ok": False, "error": "timeout"}
            return original(path, fields, auth)
        self.device.http_post = post
        result = session.submit_code(self.device_code())
        self.assertFalse(result.ok)
        self.assertEqual(session.step, "failed")
        self.assertEqual(len(self._cancel_posts()), 1)
        self.assertEqual(self.device.pairing["state"], "cancelled")

    def test_cancel_post_failure_never_raises(self):
        class Api:
            def pair_begin(self, *_args):
                from vynl.integrations.device_api import ApiResult
                return ApiResult(True, 200, {"pairing_id": "00" * 8, "device_id": "11" * 16,
                                             "pub": "zz", "commit": "22" * 32})

            def pair_cancel(self, _pid):
                raise OSError("network down")
        session = start_pairing("127.0.0.1", path=self.path, api=Api())
        self.assertEqual((session.step, session.error), ("failed", "bad_response"))

    def test_window_closed_and_unreachable(self):
        self.device.pairing["state"] = "closed"
        self.assertEqual(start_pairing(self.host, path=self.path).error, "pairing_window_closed")
        unreachable = start_pairing("127.0.0.1:9", path=self.path)
        self.assertEqual((unreachable.step, unreachable.error), ("failed", "unreachable"))

    def test_cancel_while_waiting_for_knob(self):
        session = start_pairing(self.host, path=self.path)
        self.assertTrue(session.submit_code(self.device_code()).ok)
        threading.Timer(0.2, session.cancel).start()
        result = session.wait_until_paired(timeout=5, poll_interval=0.05)
        self.assertEqual(result.error, "cancelled")
        self.assertEqual(self.device.pairing["state"], "cancelled")

    def test_forget_removes_local_and_device_record(self):
        session = start_pairing(self.host, path=self.path)
        threading.Timer(0.1, self.device.press_knob).start()
        self.assertTrue(session.confirm(self.device_code(), poll_interval=0.05).ok)
        record = load_pairing(self.path)
        removed, device_result = forget_pairing(self.path, DeviceApi(self.host, record.bearer))
        self.assertTrue(removed)
        self.assertTrue(device_result.ok)
        self.assertEqual(self.device.records, {})
        self.assertIsNone(load_pairing(self.path))
        self.assertEqual(forget_pairing(self.path), (False, None))


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "pairing.json")
        self.record = PairingRecord(bytes(range(16, 32)), bytes(range(0xA0, 0xB0)), bytes(range(32)),
                                    "Mac", "2026-11-30T12:00:00Z", "192.168.1.50")

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_contract_schema(self):
        save_pairing(self.record, self.path)
        with open(self.path) as handle:
            data = json.load(handle)
        self.assertEqual(set(data), {"version", "device_id", "receiver_id", "receiver_name", "key",
                                     "paired_at", "last_ip"})
        loaded = load_pairing(self.path)
        self.assertEqual((loaded.fingerprint, loaded.bearer), ("630dcd2966c43366",
                         "a028461cb030266e037f517db6cd458ebbce6db109bc855212a879f3b10e111f"))
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_wide_mode_is_tightened(self):
        save_pairing(self.record, self.path)
        os.chmod(self.path, 0o644)
        with self.assertLogs("vynl.pairing", level="WARNING") as logs:
            self.assertIsNotNone(load_pairing(self.path))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertNotIn(self.record.key.hex(), "\n".join(logs.output))

    def test_invalid_files_are_ignored(self):
        for content in ("", "{", json.dumps({"version": 2}),
                        json.dumps({"version": 1, "device_id": "00", "receiver_id": "11", "key": "22"})):
            with open(self.path, "w") as handle:
                handle.write(content)
            os.chmod(self.path, 0o600)
            self.assertIsNone(load_pairing(self.path))
        self.assertIsNone(load_pairing(os.path.join(self.tmp.name, "missing.json")))

    def test_update_last_ip(self):
        save_pairing(self.record, self.path)
        self.assertTrue(update_last_ip("192.168.1.99", self.path))
        self.assertEqual(load_pairing(self.path).last_ip, "192.168.1.99")
        self.assertFalse(update_last_ip("192.168.1.99", self.path))

    def test_normalize_code(self):
        self.assertEqual(normalize_code("587 673"), "587673")
        self.assertEqual(normalize_code(" 587673 "), "587673")
        for bad in ("58767", "5876733", "58a673", None):
            self.assertIsNone(normalize_code(bad))


class DeviceApiTests(unittest.TestCase):
    def setUp(self):
        self.device = FakeDevice(records={bytes(16): bytes(32)})
        self.host = self.device.start_http()

    def tearDown(self):
        self.device.close()

    def test_never_raises_and_short_timeout(self):
        api = DeviceApi("10.255.255.1:80", timeout=10)
        self.assertLessEqual(api.timeout, 2.0)
        self.assertFalse(DeviceApi(None).status().ok)
        self.assertEqual(DeviceApi(None).status().error, "no_device")
        self.assertEqual(DeviceApi("127.0.0.1:9").status().error, "unreachable")
        self.assertEqual(DeviceApi(self.host).set_mode("bogus").error, "bad_request")
        self.assertEqual(DeviceApi(self.host).set_gain(9).error, "bad_request")

    def test_auth_and_status(self):
        bearer = crypto.derive_bearer(bytes(32))
        api = DeviceApi(host_provider=lambda: self.host, bearer_provider=lambda: bearer)
        self.assertTrue(api.status().ok)
        self.assertNotIn("Authorization", str(self.device.http_requests[-1]))  # status is open
        self.assertTrue(api.speakers_poll().ok)
        self.assertEqual(self.device.http_requests[-1][2], "Bearer " + bearer)
        unauth = DeviceApi(self.host).speakers_poll()
        self.assertEqual((unauth.ok, unauth.status, unauth.error), (False, 401, "unauthorized"))
        self.assertNotIn(bearer, repr(api) + repr(unauth))

    def test_payload_sanitizing(self):
        self.assertEqual(sanitize_text("  Café\tdel  Mar 🎵 ", 24), "Cafe del Mar ?")
        self.assertEqual(len(sanitize_text("x" * 100, 95)), 95)
        outputs = [{"id": "cast:b", "name": "b", "kind": "cast"},
                   {"id": "group:a", "name": "A", "kind": "cast_group"},
                   {"id": "system", "name": "AirPlay", "kind": "system"},
                   {"id": "cast:a", "name": "A", "kind": "cast"},
                   {"id": "local", "name": "Mac", "kind": "local"},
                   {"id": "BAD ID", "name": "x", "kind": "cast"}]
        ordered = [o["id"] for o in order_outputs(outputs[:5])]
        self.assertEqual(ordered, ["local", "system", "cast:a", "cast:b", "group:a"])
        api = DeviceApi(self.host, crypto.derive_bearer(bytes(32)))
        api.speakers_publish(3, "local", outputs)
        fields = self.device.http_requests[-1][3]
        self.assertEqual((fields["n"], fields["id0"], fields["active"]), ("5", "local", "local"))
        api.now_playing("Ünïcode Title", "Artist", 215, 61234, True)
        fields = self.device.http_requests[-1][3]
        self.assertEqual((fields["title"], fields["position_ms"], fields["elapsed"], fields["playing"]),
                         ("Unicode Title", "61234", "61", "1"))
        self.assertEqual(api.now_playing("").error, "title_required")


if __name__ == "__main__":
    unittest.main()
