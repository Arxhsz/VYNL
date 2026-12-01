"""CastController state machine (fake pychromecast) and OutputRegistry model."""
import concurrent.futures
import threading
import time
import unittest
import uuid
from unittest import mock

from vynl.core.audio_engine import AudioEngineMixin, find_local_output_device
from vynl.outputs.chromecast import CastController
from vynl.outputs.registry import OutputRegistry, sanitize_output_name, valid_output_id


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.01)
    return predicate()


class Info:
    def __init__(self, name, cast_type="audio", host="10.0.0.9"):
        self.uuid = uuid.uuid4()
        self.friendly_name = name
        self.model_name = "Nest Audio"
        self.cast_type = cast_type
        self.host = host


class Status:
    def __init__(self, player_state=None, idle_reason=None, content_id=None, app_id=None, status=None):
        self.player_state = player_state
        self.idle_reason = idle_reason
        self.content_id = content_id
        self.app_id = app_id
        self.status = status


class FakeSocket:
    is_stopped = False
    is_connected = True


class FakeMedia:
    def __init__(self, cast):
        self.cast = cast
        self.listeners = []
        self.played = []
        self.stopped = 0

    def register_status_listener(self, listener):
        self.listeners.append(listener)

    def play_media(self, url, content_type, **_kwargs):
        self.played.append(url)
        if self.cast.play_delay is None:
            return
        def report():
            time.sleep(self.cast.play_delay)
            for listener in list(self.listeners):
                listener.new_media_status(Status("PLAYING", content_id=url))
        threading.Thread(target=report, daemon=True).start()

    def stop(self, timeout=None):
        self.stopped += 1
        time.sleep(self.cast.stop_delay)

    def emit(self, status):
        for listener in list(self.listeners):
            listener.new_media_status(status)


class FakeCast:
    def __init__(self, name, cast_type="audio", play_delay=.02, hang=False, dead=False):
        self.cast_info = Info(name, cast_type)
        self.play_delay = play_delay
        self.stop_delay = 0.0
        self.hang = hang
        self.dead = dead
        self.media_controller = FakeMedia(self)
        self.socket_client = FakeSocket()
        self.connection_listeners = []
        self.status_listeners = []

    def wait(self, timeout=None):
        if self.hang:
            time.sleep(60)
        if self.dead:
            raise TimeoutError("wait timed out")

    def quit_app(self, timeout=None):
        pass

    def disconnect(self, timeout=None):
        pass

    def register_connection_listener(self, listener):
        self.connection_listeners.append(listener)

    def register_status_listener(self, listener):
        self.status_listeners.append(listener)

    def connection(self, status):
        for listener in list(self.connection_listeners):
            listener.new_connection_status(Status(status=status))


class FakeBrowser:
    stopped = 0

    def stop_discovery(self):
        FakeBrowser.stopped += 1


class FakeModule:
    def __init__(self, casts):
        self.casts = casts

    def get_chromecasts(self, timeout=None):
        return list(self.casts), FakeBrowser()


class FakeStream:
    port = 8766
    started = 0

    def start(self):
        self.started += 1

    def stream_url(self, ip):
        return f"http://{ip}:{self.port}/vynl.mp3"

    def close(self):
        pass


class CastControllerTests(unittest.TestCase):
    def make(self, casts, **kwargs):
        self.muted = []
        self.states = []
        options = dict(cast_module=FakeModule(casts), local_ip_for=lambda _h: "10.0.0.2",
                       connect_timeout=1.0, playback_timeout=1.0, stop_timeout=.5,
                       recovery_timeout=1.0, quit_settle_s=0)
        options.update(kwargs)
        controller = CastController(FakeStream(), self.muted.append, **options)
        controller.add_listener(lambda snap: self.states.append(snap["state"]))
        self.addCleanup(controller.shutdown, 1.0)
        return controller

    def discover(self, controller):
        return controller.discover().result(5)

    def test_discovery_orders_devices_and_reports_groups_only_by_cast_type(self):
        casts = [FakeCast("kitchen"), FakeCast("Everywhere", "group"),
                 FakeCast("Bedroom Group", "audio")]
        controller = self.make(casts)
        devices = self.discover(controller)
        self.assertEqual([(d.name, d.kind) for d in devices],
                         [("Bedroom Group", "cast"), ("kitchen", "cast"), ("Everywhere", "cast_group")])
        self.assertTrue(devices[2].output_id.startswith("group:"))
        self.assertTrue(all(valid_output_id(d.output_id) for d in devices))
        self.assertEqual(self.states[:2], ["discovering", "idle"])

    def test_connect_mutes_mac_only_once_playing_and_stop_restores(self):
        cast = FakeCast("Kitchen")
        controller = self.make([cast])
        device = self.discover(controller)[0]
        started = time.perf_counter()
        future = controller.connect(device.output_id)
        self.assertLess(time.perf_counter() - started, .05)  # caller never blocks
        self.assertEqual(future.result(5)[0], "connected")
        self.assertIn("connecting", self.states)
        self.assertEqual(self.muted[-1], True)
        self.assertEqual(controller.snapshot()["active_id"], device.output_id)
        cast.stop_delay = .3  # slow speaker: the Mac is restored before it answers
        stop = controller.stop()
        self.assertEqual(self.muted[-1], False)
        self.assertEqual(stop.result(5)[0], "disconnected")
        self.assertEqual(cast.media_controller.stopped, 1)
        self.assertEqual(controller.snapshot()["active_id"], "")

    def test_dead_and_hung_speakers_fail_without_blocking(self):
        dead, hung = FakeCast("Dead", dead=True), FakeCast("Hung", hang=True)
        controller = self.make([dead, hung])
        devices = {d.name: d for d in self.discover(controller)}
        self.assertEqual(controller.connect(devices["Dead"].output_id).result(5)[0], "failed")
        self.assertEqual(self.muted[-1], False)
        started = time.perf_counter()
        future = controller.connect(devices["Hung"].output_id)
        self.assertLess(time.perf_counter() - started, .05)
        with self.assertRaises(Exception):
            future.result(10)
        self.assertEqual(controller.state, "failed")
        self.assertNotIn(True, self.muted)

    def test_unknown_output_fails(self):
        controller = self.make([])
        self.discover(controller)
        self.assertEqual(controller.connect("cast:nope").result(5), ("failed", "unknown output"))

    def test_speaker_drop_restores_mac_then_recovers(self):
        cast = FakeCast("Kitchen")
        controller = self.make([cast])
        device = self.discover(controller)[0]
        controller.connect(device.output_id).result(5)
        cast.socket_client.is_connected = False
        cast.connection("LOST")
        self.assertEqual(self.muted[-1], False)
        self.assertEqual(controller.state, "connecting")
        cast.socket_client.is_connected = True
        self.assertTrue(wait_until(lambda: controller.state == "connected"))
        self.assertEqual(self.muted[-1], True)
        self.assertEqual(len(cast.media_controller.played), 2)

    def test_speaker_drop_without_reconnect_ends_disconnected(self):
        cast = FakeCast("Kitchen")
        controller = self.make([cast])
        controller.connect(self.discover(controller)[0].output_id).result(5)
        cast.socket_client.is_connected = False
        cast.connection("LOST")
        self.assertTrue(wait_until(lambda: controller.state == "disconnected", 5))
        self.assertEqual(self.muted[-1], False)

    def test_media_ended_or_app_takeover_restores_mac(self):
        cast = FakeCast("Kitchen")
        controller = self.make([cast])
        device = self.discover(controller)[0]
        controller.connect(device.output_id).result(5)
        url = cast.media_controller.played[-1]
        cast.media_controller.emit(Status("IDLE", "CANCELLED", content_id=url))
        self.assertTrue(wait_until(lambda: controller.state == "disconnected"))
        self.assertEqual(self.muted[-1], False)
        controller.connect(device.output_id).result(5)
        for listener in cast.status_listeners:
            listener.new_cast_status(Status(app_id="233637DE"))
        self.assertTrue(wait_until(lambda: controller.state == "disconnected"))

    def test_switching_speakers_stops_previous(self):
        first, second = FakeCast("A"), FakeCast("B")
        controller = self.make([first, second])
        devices = self.discover(controller)
        controller.connect(devices[0].output_id).result(5)
        self.assertEqual(controller.connect(devices[1].output_id).result(5)[0], "connected")
        self.assertEqual(first.media_controller.stopped, 1)
        self.assertEqual(controller.snapshot()["active_id"], devices[1].output_id)

    def test_stop_while_connecting_supersedes_and_never_mutes(self):
        cast = FakeCast("Slow", play_delay=.4)
        controller = self.make([cast])
        device = self.discover(controller)[0]
        future = controller.connect(device.output_id)
        time.sleep(.1)
        controller.stop().result(5)
        self.assertEqual(future.result(5), ("failed", "superseded"))
        time.sleep(.5)
        self.assertNotIn(True, self.muted)
        self.assertGreaterEqual(cast.media_controller.stopped, 1)
        self.assertEqual(controller.state, "disconnected")

    def test_app_stop_event_shuts_cast_down(self):
        stop = threading.Event()
        cast = FakeCast("Kitchen")
        controller = self.make([cast], stop_event=stop)
        controller.connect(self.discover(controller)[0].output_id).result(5)
        stop.set()
        self.assertTrue(wait_until(lambda: cast.media_controller.stopped == 1))
        self.assertEqual(self.muted[-1], False)


class FakeController:
    def __init__(self, devices=(), result=("connected", "ok")):
        self.devices = list(devices)
        self.result = result
        self.state = "idle"
        self.active_id = ""
        self.listeners = []
        self.stops = 0

    def add_listener(self, callback):
        self.listeners.append(callback)

    def snapshot(self):
        return {"state": self.state, "message": "", "active_id": self.active_id,
                "target_id": "", "devices": list(self.devices)}

    def device(self, output_id):
        return next((d for d in self.devices if d.output_id == output_id), None)

    def connect(self, output_id):
        future = concurrent.futures.Future()
        if self.result[0] == "connected":
            self.state, self.active_id = "connected", output_id
        future.set_result(self.result)
        return future

    def stop(self):
        self.stops += 1
        self.state, self.active_id = "disconnected", ""
        future = concurrent.futures.Future()
        future.set_result(("disconnected", ""))
        return future

    def discover(self, _timeout=None):
        future = concurrent.futures.Future()
        future.set_result(self.devices)
        return future


class Device:
    def __init__(self, output_id, name, kind="cast"):
        self.output_id, self.name, self.kind = output_id, name, kind


class OutputRegistryTests(unittest.TestCase):
    def test_name_sanitization_matches_contract(self):
        self.assertEqual(sanitize_output_name("Beyoncé’s  Room\t\n"), "Beyonce?s Room")
        self.assertEqual(sanitize_output_name("Küche 🔊"), "Kuche ?")
        self.assertEqual(sanitize_output_name("x" * 40), "x" * 24)
        self.assertEqual(sanitize_output_name("   "), "Speaker")
        self.assertEqual(sanitize_output_name("a\x00b"), "a?b")
        name = sanitize_output_name("日本語のスピーカーリビングルーム和室")
        self.assertLessEqual(len(name.encode("ascii")), 24)

    def test_ids_ordering_and_limit(self):
        devices = [Device(f"cast:{i:032x}", name) for i, name in
                   enumerate(["zeta", "Alpha", "beta", "Gamma", "delta", "eps", "eta", "theta", "iota"])]
        devices += [Device(f"group:{i:032x}", f"Group {c}", "cast_group") for i, c in enumerate("CBA")]
        devices += [Device("cast:BAD ID", "bad"), Device("cast:" + "a" * 40, "too long")]
        registry = OutputRegistry(FakeController(devices), system_output_name=lambda: "MacBook Pro Speakers")
        outputs = registry.outputs()
        self.assertEqual(len(outputs), 12)
        self.assertEqual([o["id"] for o in outputs[:2]], ["local", "system"])
        self.assertEqual(outputs[1]["name"], "MacBook Pro Speakers")
        names = [o["name"] for o in outputs[2:11]]
        self.assertEqual(names, sorted(names, key=str.casefold))
        self.assertEqual(outputs[11]["name"], "Group A")  # groups after devices, truncated to 12
        for entry in outputs:
            self.assertTrue(valid_output_id(entry["id"]))
            self.assertLessEqual(len(entry["name"].encode()), 24)
            self.assertIn(entry["state"], ("idle", "connecting", "connected", "failed", "disconnected"))
        self.assertEqual(registry.snapshot()["active_id"], "local")

    def test_select_unknown_active_cast_and_system(self):
        device = Device("cast:" + "1" * 32, "Kitchen")
        controller = FakeController([device])
        reopened = []
        registry = OutputRegistry(controller, reopen_system_output=lambda: reopened.append(1) or "AirPlay TV",
                                  system_output_name=lambda: "MacBook Speakers")
        changes = []
        registry.add_listener(changes.append)
        self.assertEqual(registry.select("cast:missing").result(1)["message"], "unknown output")
        self.assertEqual(registry.select("local").result(1)["status"], "connected")
        result = registry.select(device.output_id).result(1)
        self.assertEqual(result["status"], "connected")
        self.assertEqual(registry.snapshot()["active_id"], device.output_id)
        result = registry.select("system").result(2)
        self.assertEqual((result["status"], result["message"]), ("connected", "AirPlay TV"))
        self.assertEqual(controller.stops, 1)
        self.assertEqual(reopened, [1])
        snapshot = registry.snapshot()
        self.assertEqual(snapshot["active_id"], "system")
        self.assertEqual(snapshot["outputs"][1]["name"], "AirPlay TV")
        self.assertTrue(changes)

    def test_failed_cast_and_failed_reopen_report_failed(self):
        device = Device("cast:" + "2" * 32, "Dead")
        def boom():
            raise OSError("device busy")
        registry = OutputRegistry(FakeController([device], ("failed", "speaker did not respond")),
                                  reopen_system_output=boom, system_output_name=lambda: None)
        self.assertEqual(registry.select(device.output_id).result(1),
                         {"output_id": device.output_id, "status": "failed",
                          "message": "speaker did not respond"})
        result = registry.select("system").result(2)
        self.assertEqual((result["status"], result["message"]), ("failed", "device busy"))
        self.assertEqual(registry.snapshot()["active_id"], "local")
        self.assertEqual(registry.outputs()[1]["name"], "System output")


class FakeSoundDevice:
    """sounddevice stand-in: a device list, a default output, re-init counter."""

    def __init__(self, devices, default):
        self.devices = [dict(d) for d in devices]
        self.default = default
        self.reinits = 0
        self.opened = []
        self.after_reinit = None

    def query_devices(self, device=None, kind=None):
        if kind == "output":
            return dict(self.devices[self.default])
        if device is not None:
            return dict(self.devices[device])
        return [dict(d) for d in self.devices]

    def _terminate(self):
        pass

    def _initialize(self):
        self.reinits += 1
        if self.after_reinit:
            self.devices, self.default = self.after_reinit

    def RawOutputStream(self, **kwargs):
        stream = mock.Mock()
        stream.device = self.default if kwargs.get("device") is None else kwargs["device"]
        self.opened.append(stream.device)
        return stream


MIC = {"name": "MacBook Pro Microphone", "max_output_channels": 0}
SPEAKERS = {"name": "MacBook Pro Speakers", "max_output_channels": 2}
AIRPLAY = {"name": "Living Room", "max_output_channels": 2}
DAC = {"name": "USB DAC", "max_output_channels": 2}


class LocalOutputTests(unittest.TestCase):
    def engine(self, sd, device):
        engine = AudioEngineMixin()
        engine.callback = lambda *a: None
        engine.stream = sd.RawOutputStream(device=device)
        sd.opened.clear()
        return engine

    def test_find_local_output_prefers_built_in(self):
        sd = FakeSoundDevice([MIC, AIRPLAY, {"name": "External Headphones",
                                             "max_output_channels": 2}, SPEAKERS], 1)
        self.assertEqual(find_local_output_device(sd), (3, "MacBook Pro Speakers"))
        sd = FakeSoundDevice([MIC, AIRPLAY, DAC], 1)
        self.assertIsNone(find_local_output_device(sd))
        intel = FakeSoundDevice([{"name": "Built-in Output", "max_output_channels": 2}], 0)
        self.assertEqual(find_local_output_device(intel), (0, "Built-in Output"))

    def test_local_reopens_from_airplay_onto_built_in(self):
        sd = FakeSoundDevice([MIC, AIRPLAY, SPEAKERS], 1)       # default route = AirPlay
        # Re-initialising PortAudio renumbers devices; the built-in is resolved afterwards.
        sd.after_reinit = ([SPEAKERS, MIC, AIRPLAY], 2)
        engine = self.engine(sd, None)
        old = engine.stream
        with mock.patch.dict("sys.modules", {"sounddevice": sd}):
            name = engine.open_local_output()
        self.assertEqual(name, "MacBook Pro Speakers")
        old.stop.assert_called_once()
        old.close.assert_called_once()
        self.assertEqual((sd.reinits, sd.opened, engine.output_device), (1, [0], 0))
        engine.stream.start.assert_called_once()

    def test_local_is_noop_when_already_on_built_in(self):
        sd = FakeSoundDevice([MIC, SPEAKERS, AIRPLAY], 1)
        engine = self.engine(sd, None)
        old = engine.stream
        with mock.patch.dict("sys.modules", {"sounddevice": sd}):
            self.assertEqual(engine.open_local_output(), "MacBook Pro Speakers")
        old.stop.assert_not_called()
        self.assertEqual((sd.reinits, sd.opened), (0, []))

    def test_system_returns_to_current_default_after_local(self):
        sd = FakeSoundDevice([MIC, AIRPLAY, SPEAKERS], 1)
        engine = self.engine(sd, None)
        with mock.patch.dict("sys.modules", {"sounddevice": sd}):
            engine.open_local_output()
            self.assertEqual(engine.output_device, 2)
            self.assertEqual(engine.reopen_output_stream(), "Living Room")
        self.assertIsNone(engine.output_device)
        self.assertEqual(sd.opened, [2, 1])

    def test_no_built_in_falls_back_to_default(self):
        sd = FakeSoundDevice([MIC, AIRPLAY, DAC], 2)
        engine = self.engine(sd, 1)
        with mock.patch.dict("sys.modules", {"sounddevice": sd}):
            self.assertEqual(engine.open_local_output(), "USB DAC")
        self.assertEqual((sd.opened, engine.output_device), ([2], None))

    def test_registry_local_reopens_even_when_marked_active(self):
        calls = []
        registry = OutputRegistry(FakeController(), reopen_system_output=lambda: "Living Room",
                                  system_output_name=lambda: "Living Room",
                                  reopen_local_output=lambda: calls.append(1) or "MacBook Pro Speakers")
        self.assertEqual(registry.snapshot()["active_id"], "local")
        result = registry.select("local").result(2)
        self.assertEqual((result["status"], calls), ("connected", [1]))
        self.assertEqual(registry.select("system").result(2)["status"], "connected")
        self.assertEqual(registry.snapshot()["active_id"], "system")
        self.assertEqual(registry.select("local").result(2)["status"], "connected")
        self.assertEqual((calls, registry.snapshot()["active_id"]), ([1, 1], "local"))

    def test_registry_local_stops_cast_then_reopens_local(self):
        device = Device("cast:" + "3" * 32, "Kitchen")
        controller = FakeController([device])
        order = []
        registry = OutputRegistry(controller, system_output_name=lambda: "Living Room",
                                  reopen_local_output=lambda: order.append(("local", controller.stops))
                                  or "MacBook Pro Speakers")
        registry.select(device.output_id).result(1)
        self.assertEqual(registry.select("local").result(2)["status"], "connected")
        self.assertEqual(order, [("local", 1)])

    def test_registry_local_failure_reports_failed(self):
        def boom():
            raise OSError("device busy")
        registry = OutputRegistry(FakeController(), system_output_name=lambda: None,
                                  reopen_local_output=boom)
        result = registry.select("local").result(2)
        self.assertEqual((result["status"], result["message"]), ("failed", "device busy"))


if __name__ == "__main__":
    unittest.main()
