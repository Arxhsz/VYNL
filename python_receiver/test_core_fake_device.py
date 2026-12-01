"""In-process fake VYNL device (UDP v1/v2 + HTTP pairing) implementing the
device side of docs/V014_CONTRACT.md for tests. No test cases live here."""
import json
import secrets
import select
import socket
import struct
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from vynl.core import crypto
from vynl.core.protocol import (ACK_BUSY, ACK_CHALLENGE, ACK_OK, ACK_UNAUTHORIZED, CAP_AUDIO_TAG,
                                CAP_S24, DEV_AUDIO_TAG, DEV_PAIR_WINDOW_OPEN, DEV_PAIRED,
                                DEV_STREAM_REQUESTED, DEV_STREAMING, FORMAT_S16, FORMAT_S24,
                                FRAMES, PAYLOAD_SIZE, ZERO_CHALLENGE, ZERO_ID, encode_ack_v1,
                                encode_ack_v2, encode_audio, parse_hello_v2)


def tone_payload(fmt, seq):
    """Deterministic non-silent payload whose first sample encodes the sequence."""
    width = 2 if fmt == FORMAT_S16 else 3
    value = (seq % 1000) + 1
    frame = value.to_bytes(width, "little", signed=True) * 2
    return frame * FRAMES


class FakeDevice:
    def __init__(self, records=None, stream_requested=True, send_audio=True, clock_ppm=0.0):
        self.records = dict(records or {})        # receiver_id -> K
        self.replay = {}
        self.boot_id = secrets.randbits(32) or 1
        self.challenge = secrets.token_bytes(8)
        self.prev_challenge = self.challenge
        self.stream_requested = stream_requested
        self.send_audio = send_audio
        self.drop_acks = False
        self.v1_only = False      # behave like v0.13 firmware (ignore 56-byte HELLOs)
        self.clock_ppm = clock_ppm
        self.lease = None
        self.session = 0
        self.seq = 0
        self.ctl_seq = 0
        self.hellos = []
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._run, daemon=True)
        # pairing
        self.window_open = False
        self.pairing = None
        self.forge_confirm = False
        self.http = None
        # speakers / now playing (contract §4, §5)
        self.speakers = None          # last published list: {"rev", "active", "outputs"}
        self.speaker_publishes = []
        self.selection = None
        self.speaker_request_id = 0
        self.speaker_results = []
        self.now_playing_posts = []

    # ---------------------------------------------------------------- UDP
    @property
    def paired_mode(self):
        return bool(self.records)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(1)
        self.sock.close()
        if self.http is not None:
            self.http.shutdown()
            self.http.server_close()

    def reboot(self):
        with self.lock:
            self.boot_id = secrets.randbits(32) or 1
            self.challenge = self.prev_challenge = secrets.token_bytes(8)
            self.replay.clear()
            self.lease = None
            self.session = 0

    def move_to(self, ip):
        """Simulate a DHCP address change: rebind the UDP socket on ``ip`` (same port)."""
        new = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        new.bind((ip, self.port))
        with self.lock:
            old, self.sock = self.sock, new
        old.close()

    def select_speaker(self, output_id):
        """OLED Speakers > Select: new pending selection, ctl_seq++ (§4.3 step 3)."""
        with self.lock:
            self.speaker_request_id += 1
            self.selection = {"request_id": self.speaker_request_id, "output_id": output_id,
                              "status": "pending"}
            self.ctl_seq = (self.ctl_seq + 1) & 0xFFFF
            return self.speaker_request_id

    def _new_session(self):
        self.session = secrets.randbits(32) or 1

    def _flags(self, rid_known, lease_is_this):
        flags = DEV_PAIRED if self.paired_mode else 0
        if self.stream_requested:
            flags |= DEV_STREAM_REQUESTED
        if lease_is_this and self.stream_requested and self.send_audio:
            flags |= DEV_STREAMING
        if lease_is_this and self.lease.get("audio_tag"):
            flags |= DEV_AUDIO_TAG
        if self.window_open:
            flags |= DEV_PAIR_WINDOW_OPEN
        return flags

    def _handle(self, data, addr):
        self.hellos.append((len(data), addr))
        if len(data) == 12 and data[:4] == b"VYHL" and data[4] == 1:
            if self.paired_mode:
                return
            port, token = struct.unpack("!HI", data[6:12])
            if self.lease and self.lease["version"] == 2 and (self.lease["ip"], self.lease["token"]) == (addr[0], token):
                return
            self._lease(addr[0], port, token, 1, 0, None)
            if not self.drop_acks:
                self.sock.sendto(encode_ack_v1(port, token), addr)
            return
        if len(data) != 56 or data[:4] != b"VYHL" or self.v1_only:
            return
        hello = parse_hello_v2(data)
        port, token, rid = hello["port"], hello["token"], hello["receiver_id"]
        if not self.paired_mode:
            self._lease(addr[0], port, token, 2, hello["caps"], None)
            ack = encode_ack_v2(ACK_OK, port, token, self.lease["format"], self._flags(False, True),
                                0, self.boot_id, self.session, hello["counter"])
            if not self.drop_acks:
                self.sock.sendto(ack, addr)
            return
        key = self.records.get(rid)
        if rid == ZERO_ID or key is None:
            self.sock.sendto(encode_ack_v2(ACK_UNAUTHORIZED, port, token, 0, DEV_PAIRED, 0, 0, 0,
                                           hello["counter"]), addr)
            return
        k_udp = crypto.derive_udp_key(key)
        if not parse_hello_v2(data, k_udp)["tag_valid"]:
            self.sock.sendto(encode_ack_v2(ACK_UNAUTHORIZED, port, token, 0, DEV_PAIRED, 0, 0, 0,
                                           hello["counter"]), addr)
            return
        if hello["challenge"] not in (self.challenge, self.prev_challenge) or hello["challenge"] == ZERO_CHALLENGE:
            ack = encode_ack_v2(ACK_CHALLENGE, port, token, 0, self._flags(True, False), self.ctl_seq,
                                self.boot_id, 0, hello["counter"], self.challenge, k_udp)
            if not self.drop_acks:
                self.sock.sendto(ack, addr)
            return
        last = self.replay.get(rid)
        if last and last[0] == token and hello["counter"] <= last[1]:
            return
        self.replay[rid] = (token, hello["counter"])
        if self.lease and self.lease["rid"] != rid and self.lease["ip"] != addr[0]:
            status = ACK_BUSY
            this = False
        else:
            self._lease(addr[0], port, token, 2, hello["caps"], rid, key)
            status, this = ACK_OK, True
        ack = encode_ack_v2(status, port, token, self.lease["format"] if this else 0,
                            self._flags(True, this), self.ctl_seq, self.boot_id,
                            self.session if this else 0, hello["counter"], self.challenge, k_udp)
        if not self.drop_acks:
            self.sock.sendto(ack, addr)

    def _lease(self, ip, port, token, version, caps, rid, key=None):
        fmt = FORMAT_S24 if (version == 2 and caps & CAP_S24) else FORMAT_S16
        tag = bool(rid and key and caps & CAP_AUDIO_TAG)
        current = self.lease
        same = current and (current["ip"], current["port"], current["token"]) == (ip, port, token)
        if same and current["version"] == version and current["format"] == fmt and current["audio_tag"] == tag:
            current["seen"] = time.monotonic()
            return
        self.lease = {"ip": ip, "port": port, "token": token, "version": version, "format": fmt,
                      "rid": rid, "audio_tag": tag, "key": key, "seen": time.monotonic()}
        self._new_session()

    def _run(self):
        next_send = time.monotonic()
        while not self.stop.is_set():
            wait = max(0.0, min(0.005, next_send - time.monotonic()))
            sock = self.sock
            try:
                readable, _, _ = select.select([sock], [], [], wait)
            except (OSError, ValueError):
                continue  # socket swapped by move_to()
            if readable:
                try:
                    data, addr = sock.recvfrom(2048)
                except OSError:
                    continue
                with self.lock:
                    self._handle(data, addr)
            now = time.monotonic()
            if now >= next_send:
                with self.lock:
                    self._send_block()
                next_send += 0.005 / (1 + self.clock_ppm / 1e6)
                if now - next_send > 0.1:
                    next_send = now

    def _send_block(self):
        lease = self.lease
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        if not (lease and self.stream_requested and self.send_audio):
            return
        if time.monotonic() - lease["seen"] > 10:
            self.lease = None
            return
        fmt = lease["format"]
        k_audio = crypto.derive_audio_key(lease["key"]) if lease["audio_tag"] else None
        packet = encode_audio(lease["version"], self.session, self.seq, tone_payload(fmt, self.seq),
                              fmt, k_audio, lease["token"], self.boot_id)
        try:
            self.sock.sendto(packet, (lease["ip"], lease["port"]))
        except OSError:
            pass

    # ---------------------------------------------------------------- HTTP pairing
    def start_http(self):
        device = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                query = dict(urllib.parse.parse_qsl(url.query))
                code, body = device.http_get(url.path, query, self.headers.get("Authorization"))
                self._reply(code, body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                fields = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
                code, body = device.http_post(self.path, fields, self.headers.get("Authorization"))
                self._reply(code, body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.http_requests = []
        return f"127.0.0.1:{self.http.server_address[1]}"

    def open_window(self):
        x_d = crypto.dh_private()
        self.pairing = {"state": "open", "x_d": x_d, "y_d": crypto.dh_public(x_d)}
        self.window_open = True
        self.device_id = getattr(self, "device_id", secrets.token_bytes(16))

    def _authorized(self, auth):
        if not self.paired_mode:
            return True
        return any(auth == "Bearer " + crypto.derive_bearer(k) for k in self.records.values())

    def http_get(self, path, query, auth):
        self.http_requests.append(("GET", path, auth))
        p = self.pairing
        if path == "/api/status":
            return 200, {"api": 2, "state": "idle", "paired": self.paired_mode}
        if path == "/api/pair/status":
            if not p or query.get("pairing_id") != p.get("pairing_id"):
                return 404, {"ok": False, "error": "unknown_pairing"}
            if p["state"] == "paired":
                confirm = crypto.confirm_device(p["K"], p["TH"])
                if self.forge_confirm:
                    confirm = bytes(32)
                return 200, {"ok": True, "state": "paired", "confirm": confirm.hex(), "slot": 0}
            return 200, {"ok": True, "state": p["state"]}
        if path == "/api/speakers":
            if not self._authorized(auth):
                return 401, {"ok": False, "error": "unauthorized"}
            listing = self.speakers or {"rev": 0, "active": "", "outputs": []}
            return 200, {"ok": True, "boot_id": f"{self.boot_id:08x}", "ctl_seq": self.ctl_seq,
                         "rev": listing["rev"], "active_id": listing["active"],
                         "outputs": listing["outputs"],
                         "selection": dict(self.selection) if self.selection else None}
        return 404, {"ok": False, "error": "not_found"}

    def http_post(self, path, fields, auth):
        self.http_requests.append(("POST", path, auth, fields))
        p = self.pairing
        if path == "/api/pair/begin":
            if not p or p["state"] != "open":
                return 409, {"ok": False, "error": "pairing_window_closed"}
            y_r = int(fields["pub"], 16)
            if not crypto.dh_check_public(y_r):
                return 400, {"ok": False, "error": "bad_request"}
            p.update(state="committed", pairing_id=secrets.token_hex(8), y_r=y_r,
                     rid=bytes.fromhex(fields["receiver_id"]), nd=secrets.token_bytes(16),
                     z=crypto.dh_shared(y_r, p["x_d"]))
            commit = crypto.pair_commit(p["nd"], p["y_d"], y_r)
            if getattr(self, "tamper_commit", False):
                commit = bytes(32)
            return 200, {"ok": True, "pairing_id": p["pairing_id"], "device_id": self.device_id.hex(),
                         "pub": crypto.int_to_bytes(p["y_d"]).hex(), "commit": commit.hex(), "dh_group": 14}
        if path == "/api/pair/nonce":
            if not p or p["state"] != "committed" or fields.get("pairing_id") != p["pairing_id"]:
                return 409, {"ok": False, "error": "bad_state"}
            nr = bytes.fromhex(fields["nonce"])
            p["TH"] = crypto.pair_transcript(self.device_id, p["rid"], p["y_r"], p["y_d"], nr, p["nd"])
            p["K"] = crypto.pair_key(p["z"], nr, p["nd"], p["TH"])
            p["sas"] = crypto.pair_sas(p["TH"])
            p["state"] = "sas_shown"
            return 200, {"ok": True, "nonce": p["nd"].hex()}
        if path == "/api/pair/confirm":
            if not p or p["state"] != "sas_shown" or fields.get("pairing_id") != p["pairing_id"]:
                return 409, {"ok": False, "error": "bad_state"}
            if not crypto.compare(bytes.fromhex(fields["mac"]), crypto.confirm_receiver(p["K"], p["TH"])):
                p["state"] = "failed"
                self.window_open = False
                return 403, {"ok": False, "error": "confirm_failed"}
            p["state"] = "awaiting_button"
            return 202, {"ok": True, "state": "awaiting_button"}
        if path == "/api/pair/cancel":
            # Firmware: cancel only terminates a still-open window.
            if (p and fields.get("pairing_id") == p.get("pairing_id")
                    and p["state"] not in ("paired", "failed", "cancelled", "expired")):
                p["state"] = "cancelled"
                self.window_open = False
            return 200, {"ok": True}
        if not self._authorized(auth):
            return 401, {"ok": False, "error": "unauthorized"}
        if path == "/api/stream/start":
            self.stream_requested = True
            self.send_audio = True
            return 200, {"ok": True, "stream_requested": True}
        if path == "/api/stream/stop":
            self.stream_requested = False
            return 200, {"ok": True, "stream_requested": False}
        if path == "/api/led/purple":
            return 200, {"ok": True}
        if path == "/api/now-playing":
            if fields.get("clear") != "1" and not fields.get("title"):
                return 400, {"ok": False, "error": "title_required"}
            self.now_playing_posts.append((fields, auth))
            return 200, {"ok": True}
        if path == "/api/speakers":
            count = int(fields.get("n", "0"))
            outputs = [{"id": fields[f"id{i}"], "name": fields[f"name{i}"],
                        "kind": fields[f"kind{i}"], "state": fields[f"state{i}"]}
                       for i in range(count)]
            self.speakers = {"rev": int(fields.get("rev", "0")), "active": fields.get("active", ""),
                             "outputs": outputs}
            self.speaker_publishes.append(self.speakers)
            return 200, {"ok": True, "rev": self.speakers["rev"], "count": count}
        if path == "/api/speakers/result":
            with self.lock:
                selection = self.selection
                if (not selection or selection["status"] != "pending"
                        or str(selection["request_id"]) != fields.get("request_id")):
                    return 409, {"ok": False, "error": "stale_request"}
                selection["status"] = fields.get("status")
                self.speaker_results.append(dict(fields))
                self.ctl_seq = (self.ctl_seq + 1) & 0xFFFF
            return 200, {"ok": True}
        if path == "/api/pair/forget":
            for rid, key in list(self.records.items()):
                if auth == "Bearer " + crypto.derive_bearer(key):
                    del self.records[rid]
            return 200, {"ok": True, "remaining": len(self.records)}
        return 404, {"ok": False, "error": "not_found"}

    def press_knob(self):
        p = self.pairing
        if p and p["state"] == "awaiting_button":
            self.records[p["rid"]] = p["K"]
            p["state"] = "paired"
            self.window_open = False
            return True
        return False
