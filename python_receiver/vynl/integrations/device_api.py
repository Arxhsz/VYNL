"""Thread-safe HTTP client for the VYNL device API (contract §4, §5, §8).

Every call returns an :class:`ApiResult` and never raises into the caller.
Requests are form-urlencoded, time out after <= 2 s, bypass any system HTTP
proxy (the bearer token must stay on the LAN), and the bearer is never part
of a repr, log line or error string.
"""
import json
import logging
import re
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger("vynl.device_api")

DEFAULT_TIMEOUT_S = 2.0
MAX_RESPONSE_BYTES = 65536
MAX_OUTPUTS = 12
OUTPUT_ID_MAX = 40
OUTPUT_NAME_MAX = 24
TITLE_MAX = 95
ARTIST_MAX = 63
RESULT_MESSAGE_MAX = 32
OUTPUT_ID_RE = re.compile(r"^[a-z0-9:_.-]{1,40}$")
OUTPUT_KINDS = ("local", "system", "cast", "cast_group")
OUTPUT_STATES = ("idle", "connecting", "connected", "failed", "disconnected")
MODES = ("normal", "raw", "zero")
GAIN_STEPS_DB = (-6, -3, 0, 3, 6)


@dataclass
class ApiResult:
    """Outcome of one HTTP call. ``status`` is None when no HTTP response arrived."""
    ok: bool
    status: Optional[int] = None
    data: Any = field(default=None)
    error: Optional[str] = None

    def __bool__(self):
        return self.ok


def sanitize_text(text, max_bytes):
    """Contract §4.2 name sanitizer: NFKD, drop combining marks, non-ASCII -> '?',
    collapse whitespace, strip, truncate to ``max_bytes`` (ASCII, so bytes == chars)."""
    if text is None:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    chars = []
    for ch in decomposed:
        if unicodedata.combining(ch):
            continue
        if ch.isspace():
            chars.append(" ")
        elif 0x20 <= ord(ch) <= 0x7E:
            chars.append(ch)
        else:
            chars.append("?")
    return " ".join("".join(chars).split())[:max_bytes].rstrip()


def valid_output_id(output_id):
    return isinstance(output_id, str) and bool(OUTPUT_ID_RE.match(output_id))


def order_outputs(outputs):
    """§4.2 order: local, system, Cast by casefolded name, groups by name; max 12."""
    rank = {"local": 0, "system": 1, "cast": 2, "cast_group": 3}
    ordered = sorted(outputs, key=lambda o: (rank.get(o.get("kind"), 4),
                                             str(o.get("name", "")).casefold()))
    return ordered[:MAX_OUTPUTS]


class DeviceApi:
    """HTTP client bound to one device host (``"ip"`` or ``"ip:port"``).

    ``host_provider`` / ``bearer_provider`` (callables) let the client follow
    the receiver engine's current peer IP and pairing without re-creation.
    """

    def __init__(self, host=None, bearer=None, timeout=DEFAULT_TIMEOUT_S,
                 host_provider=None, bearer_provider=None):
        self._lock = threading.Lock()
        self._host = host
        self._bearer = bearer
        self._host_provider = host_provider
        self._bearer_provider = bearer_provider
        self.timeout = min(float(timeout), DEFAULT_TIMEOUT_S)
        # No proxies: a LAN bearer token must never be sent to a proxy.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __repr__(self):
        with self._lock:
            host = self._host
            authed = bool(self._bearer) or self._bearer_provider is not None
        return f"DeviceApi(host={host!r}, auth={'bearer' if authed else 'none'})"

    # ------------------------------------------------------------ configuration
    def set_host(self, host):
        with self._lock:
            self._host = host

    def set_bearer(self, bearer):
        with self._lock:
            self._bearer = bearer

    @property
    def host(self):
        with self._lock:
            host, provider = self._host, self._host_provider
        if provider is not None:
            try:
                return provider() or host
            except Exception:  # provider must never break a call
                return host
        return host

    def _current_bearer(self):
        with self._lock:
            bearer, provider = self._bearer, self._bearer_provider
        if provider is not None:
            try:
                return provider() or bearer
            except Exception:
                return bearer
        return bearer

    # ------------------------------------------------------------ transport
    def request(self, method, path, fields=None, auth=True, timeout=None):
        """Perform one request; returns ApiResult and never raises."""
        host = self.host
        if not host:
            return ApiResult(False, None, None, "no_device")
        url = f"http://{host}{path}"
        body = None
        headers = {"Accept": "application/json"}
        if fields is not None and method != "GET":
            body = urllib.parse.urlencode(fields).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif method == "POST":
            body = b""
        if auth:
            bearer = self._current_bearer()
            if bearer:
                headers["Authorization"] = "Bearer " + bearer
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        limit = min(DEFAULT_TIMEOUT_S, timeout or self.timeout)
        try:
            with self._opener.open(req, timeout=limit) as response:
                status = response.status
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1)
            except Exception:
                raw = b""
            finally:
                exc.close()
            data = _decode(raw)
            error = data.get("error") if isinstance(data, dict) else None
            log.debug("%s %s -> %s", method, path, status)
            return ApiResult(False, status, data, error or f"http_{status}")
        except (TimeoutError, OSError, ValueError, urllib.error.URLError) as exc:
            reason = getattr(exc, "reason", exc)
            code = "timeout" if isinstance(reason, TimeoutError) or "timed out" in str(reason) else "unreachable"
            log.debug("%s %s -> %s", method, path, code)
            return ApiResult(False, None, None, code)
        except Exception:  # never raise into UI / worker callers
            log.debug("%s %s -> unexpected error", method, path)
            return ApiResult(False, None, None, "unexpected")
        log.debug("%s %s -> %s", method, path, status)
        if len(raw) > MAX_RESPONSE_BYTES:
            return ApiResult(False, status, None, "too_large")
        data = _decode(raw)
        if data is None:
            return ApiResult(False, status, None, "bad_response")
        ok = 200 <= status < 300 and (not isinstance(data, dict) or data.get("ok", True) is not False)
        error = None if ok else (data.get("error") if isinstance(data, dict) else None) or "failed"
        return ApiResult(ok, status, data, error)

    def get(self, path, auth=True):
        return self.request("GET", path, None, auth)

    def post(self, path, fields=None, auth=True):
        return self.request("POST", path, fields or {}, auth)

    # ------------------------------------------------------------ endpoints
    def status(self):
        return self.get("/api/status", auth=False)

    def stream_start(self):
        return self.post("/api/stream/start")

    def stream_stop(self):
        return self.post("/api/stream/stop")

    def set_mode(self, mode):
        mode = str(mode).lower()
        if mode not in MODES:
            return ApiResult(False, None, None, "bad_request")
        return self.post(f"/api/mode/{mode}")

    def set_gain(self, db):
        try:
            value = int(db)
        except (TypeError, ValueError):
            return ApiResult(False, None, None, "bad_request")
        if value not in GAIN_STEPS_DB:
            return ApiResult(False, None, None, "bad_request")
        return self.post("/api/gain", {"db": str(value)})

    def led_purple(self):
        return self.post("/api/led/purple")

    def now_playing(self, title, artist="", duration_s=0, position_ms=None, playing=True):
        """§5. Also sends legacy ``elapsed`` so v0.13 firmware keeps working."""
        title = sanitize_text(title, TITLE_MAX)
        if not title:
            return ApiResult(False, None, None, "title_required")
        fields = {"title": title, "artist": sanitize_text(artist, ARTIST_MAX),
                  "duration": str(max(0, min(65535, int(duration_s or 0)))),
                  "playing": "1" if playing else "0"}
        if position_ms is not None:
            position_ms = max(0, min(0xFFFFFFFF, int(position_ms)))
            fields["position_ms"] = str(position_ms)
            fields["elapsed"] = str(min(65535, position_ms // 1000))
        return self.post("/api/now-playing", fields)

    def clear_now_playing(self):
        return self.post("/api/now-playing", {"clear": "1"})

    def speakers_publish(self, rev, active_id, outputs):
        """POST /api/speakers. ``outputs``: dicts with id, name, kind, state."""
        fields = {"rev": str(int(rev) & 0xFFFFFFFF),
                  "active": active_id if valid_output_id(active_id or "") else ""}
        entries = [o for o in outputs if valid_output_id(o.get("id"))
                   and o.get("kind") in OUTPUT_KINDS]
        entries = order_outputs(entries)
        fields["n"] = str(len(entries))
        for index, entry in enumerate(entries):
            fields[f"id{index}"] = entry["id"]
            fields[f"name{index}"] = sanitize_text(entry.get("name", ""), OUTPUT_NAME_MAX) or "?"
            fields[f"kind{index}"] = entry["kind"]
            state = entry.get("state", "idle")
            fields[f"state{index}"] = state if state in OUTPUT_STATES else "idle"
        return self.post("/api/speakers", fields)

    def speakers_poll(self):
        return self.get("/api/speakers")

    def speakers_result(self, request_id, status, message=""):
        if status not in ("connected", "failed"):
            return ApiResult(False, None, None, "bad_request")
        return self.post("/api/speakers/result", {
            "request_id": str(int(request_id)), "status": status,
            "message": sanitize_text(message, RESULT_MESSAGE_MAX)})

    def pair_forget(self, scope="self"):
        return self.post("/api/pair/forget", {"scope": "all" if scope == "all" else "self"})

    # Pairing endpoints are window-gated, never bearer-authenticated.
    def pair_begin(self, receiver_id_hex, receiver_name, pub_hex):
        return self.post("/api/pair/begin", {"receiver_id": receiver_id_hex,
                                             "receiver_name": receiver_name,
                                             "pub": pub_hex}, auth=False)

    def pair_nonce(self, pairing_id, nonce_hex):
        return self.post("/api/pair/nonce", {"pairing_id": pairing_id, "nonce": nonce_hex},
                         auth=False)

    def pair_confirm(self, pairing_id, mac_hex):
        return self.post("/api/pair/confirm", {"pairing_id": pairing_id, "mac": mac_hex},
                         auth=False)

    def pair_status(self, pairing_id):
        query = urllib.parse.urlencode({"pairing_id": pairing_id})
        return self.request("GET", f"/api/pair/status?{query}", None, auth=False)

    def pair_cancel(self, pairing_id):
        return self.post("/api/pair/cancel", {"pairing_id": pairing_id}, auth=False)


def _decode(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
