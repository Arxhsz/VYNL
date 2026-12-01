"""Desktop side of VYNL pairing (contract §2.3, §2.4).

Usage from a worker thread (all calls block on HTTP, never raise)::

    session = start_pairing("192.168.1.40")      # /begin + /nonce
    if session.step == "enter_code":
        result = session.confirm("587 673", on_awaiting_button=show_press_knob)
        # result.ok / result.error / result.fingerprint / session.record

Only :attr:`PairingRecord.fingerprint` may be logged or shown. Keys, the
bearer, ``Z``, private exponents and the SAS are never logged.
"""
import datetime
import json
import logging
import os
import re
import secrets
import socket
import stat
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import crypto
from ..integrations.device_api import DeviceApi, sanitize_text

log = logging.getLogger("vynl.pairing")

PAIRING_FILENAME = "pairing.json"
PAIRING_VERSION = 1
RECEIVER_NAME_MAX = 32
PAIR_POLL_S = 0.5
PAIR_WAIT_S = 125.0  # device window is 120 s

# Error codes surfaced to the UI (PairingResult.error / PairingSession.error)
MESSAGES = {
    "unreachable": "VYNL did not answer. Check that it is on the same network.",
    "timeout": "VYNL did not answer in time.",
    "pairing_window_closed": "Open Settings > Pairing > Pair Receiver on VYNL first.",
    "pairing_busy": "VYNL is already pairing with another computer.",
    "pairing_full": "VYNL already has 4 paired receivers. Use Forget All on VYNL first.",
    "bad_response": "VYNL sent an unexpected answer.",
    "bad_public_value": "Pairing failed (invalid key from device).",
    "pairing_tampered": "Pairing failed: the exchange was tampered with. Try again.",
    "bad_code": "Enter the 6-digit code shown on VYNL.",
    "code_mismatch": "Code does not match. Pairing cancelled. Do NOT press the VYNL knob.",
    "confirm_failed": "VYNL rejected the confirmation. Pairing cancelled.",
    "failed": "Pairing failed on VYNL.",
    "cancelled": "Pairing was cancelled.",
    "expired": "The pairing window on VYNL expired.",
    "save_failed": "Paired, but the pairing file could not be saved.",
    "bad_state": "Pairing is not waiting for a code.",
}


def default_pairing_path():
    from ..settings import get_vynl_app_dir  # read-only use of the settings helper
    return os.path.join(get_vynl_app_dir(), PAIRING_FILENAME)


@dataclass(repr=False)
class PairingRecord:
    device_id: bytes
    receiver_id: bytes
    key: bytes
    receiver_name: str = ""
    paired_at: str = ""
    last_ip: Optional[str] = None

    def __post_init__(self):
        self.k_udp = crypto.derive_udp_key(self.key)
        self.k_audio = crypto.derive_audio_key(self.key)
        self.bearer = crypto.derive_bearer(self.key)
        self.fingerprint = crypto.fingerprint(self.key)

    def __repr__(self):
        return (f"PairingRecord(device_id={self.device_id.hex()}, fp={self.fingerprint}, "
                f"last_ip={self.last_ip!r})")

    __str__ = __repr__

    def to_json(self):
        return {"version": PAIRING_VERSION, "device_id": self.device_id.hex(),
                "receiver_id": self.receiver_id.hex(), "receiver_name": self.receiver_name,
                "key": self.key.hex(), "paired_at": self.paired_at, "last_ip": self.last_ip}

    @classmethod
    def from_json(cls, data):
        if not isinstance(data, dict) or data.get("version") != PAIRING_VERSION:
            raise ValueError("pairing version")
        device_id = bytes.fromhex(data["device_id"])
        receiver_id = bytes.fromhex(data["receiver_id"])
        key = bytes.fromhex(data["key"])
        if len(device_id) != 16 or len(receiver_id) != 16 or len(key) != 32:
            raise ValueError("pairing field size")
        if receiver_id == bytes(16):
            raise ValueError("zero receiver id")
        last_ip = data.get("last_ip")
        return cls(device_id, receiver_id, key, str(data.get("receiver_name", ""))[:64],
                   str(data.get("paired_at", "")), last_ip if isinstance(last_ip, str) else None)


# ---------------------------------------------------------------- storage
def load_pairing(path=None):
    """Load pairing.json; returns None when absent or invalid. Tightens wide modes."""
    path = path or default_pairing_path()
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        return None
    except OSError:
        log.warning("pairing file not accessible")
        return None
    if os.name == "posix" and mode & 0o077:
        try:
            os.chmod(path, 0o600)
            log.warning("pairing file permissions were too wide; set to 0600")
        except OSError:
            log.warning("pairing file permissions are too wide and could not be fixed")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            record = PairingRecord.from_json(json.load(handle))
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("pairing file is invalid; ignoring it")
        return None
    log.info("loaded pairing fp=%s", record.fingerprint)
    return record


def save_pairing(record, path=None):
    """Atomic 0600 write (dir 0700): open tmp O_CREAT|O_TRUNC 0600, fsync, replace."""
    path = path or default_pairing_path()
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    temporary = path + ".tmp"
    payload = (json.dumps(record.to_json(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)
    log.info("saved pairing fp=%s", record.fingerprint)


def update_last_ip(ip, path=None):
    """Persist a device IP change (§1.2). Best effort; returns bool."""
    record = load_pairing(path)
    if record is None or record.last_ip == ip:
        return False
    record.last_ip = ip
    try:
        save_pairing(record, path)
        return True
    except OSError:
        return False


def forget_pairing(path=None, api=None, scope="self"):
    """Forget the local pairing. With ``api`` (a bearer-configured DeviceApi),
    first asks the device to drop our record (best effort). Returns
    ``(local_removed, device_result_or_None)``."""
    path = path or default_pairing_path()
    device_result = None
    if api is not None:
        device_result = api.pair_forget(scope)
    try:
        os.remove(path)
        removed = True
    except FileNotFoundError:
        removed = False
    except OSError:
        log.warning("could not remove pairing file")
        removed = False
    log.info("pairing forgotten (local=%s)", removed)
    return removed, device_result


# ---------------------------------------------------------------- pairing flow
@dataclass
class PairingResult:
    ok: bool
    state: str
    error: Optional[str] = None
    message: str = ""
    fingerprint: Optional[str] = None


def normalize_code(code):
    digits = re.sub(r"\s+", "", str(code or ""))
    return digits if re.fullmatch(r"\d{6}", digits) else None


def default_receiver_name():
    return sanitize_text(socket.gethostname(), RECEIVER_NAME_MAX) or "VYNL receiver"


class PairingSession:
    """One pairing attempt. ``step`` is ``enter_code`` after a successful
    :func:`start_pairing`, then ``awaiting_button`` and finally ``paired`` or
    ``failed``/``cancelled``. ``error``/``message`` explain failures."""

    def __init__(self, api, device_ip, receiver_name, path):
        self.api = api
        self.device_ip = device_ip
        self.receiver_name = receiver_name
        self.path = path
        self.step = "starting"
        self.error = None
        self.message = ""
        self.record = None
        self.fingerprint = None
        self.pairing_id = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._secrets = None  # dict with x_r, K, TH, sas... never repr'd

    def __repr__(self):
        return f"PairingSession(device={self.device_ip!r}, step={self.step!r}, error={self.error!r})"

    def _cancel_device(self):
        """Best-effort POST /api/pair/cancel so the device window frees now
        instead of after its 120 s timeout. Never raises."""
        if not self.pairing_id:
            return
        try:
            self.api.pair_cancel(self.pairing_id)
        except Exception:
            log.debug("pair cancel failed")

    def _fail(self, error, step="failed", cancel_device=False):
        if cancel_device:
            self._cancel_device()
        self.step = step
        self.error = error
        self.message = MESSAGES.get(error, MESSAGES["failed"])
        self._secrets = None
        log.info("pairing %s reason=%s", step, error)
        return PairingResult(False, step, error, self.message)

    # -- phase 1: begin + nonce (called by start_pairing)
    def _start(self):
        receiver_id = secrets.token_bytes(16)
        x_r = crypto.dh_private()
        y_r = crypto.dh_public(x_r)
        begin = self.api.pair_begin(receiver_id.hex(), self.receiver_name,
                                    crypto.int_to_bytes(y_r).hex())
        if not begin.ok:
            return self._fail(_api_error(begin))
        data = begin.data if isinstance(begin.data, dict) else {}
        try:
            self.pairing_id = str(data["pairing_id"])
            device_id = bytes.fromhex(data["device_id"])
            y_d_bytes = bytes.fromhex(data["pub"])
            commit = bytes.fromhex(data["commit"])
            if (len(device_id) != 16 or len(y_d_bytes) != crypto.DH_BYTES or len(commit) != 32
                    or not re.fullmatch(r"[0-9a-fA-F]{16}", self.pairing_id)
                    or data.get("dh_group", 14) != 14):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            return self._fail("bad_response")
        y_d = int.from_bytes(y_d_bytes, "big")
        if not crypto.dh_check_public(y_d):
            return self._fail("bad_public_value", cancel_device=True)
        z = crypto.dh_shared(y_d, x_r)
        nr = secrets.token_bytes(16)
        nonce = self.api.pair_nonce(self.pairing_id, nr.hex())
        if not nonce.ok:
            return self._fail(_api_error(nonce), cancel_device=True)
        try:
            nd = bytes.fromhex(nonce.data["nonce"])
            if len(nd) != 16:
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError):
            return self._fail("bad_response", cancel_device=True)
        if not crypto.compare(crypto.pair_commit(nd, y_d, y_r), commit):
            return self._fail("pairing_tampered", cancel_device=True)
        th = crypto.pair_transcript(device_id, receiver_id, y_r, y_d, nr, nd)
        key = crypto.pair_key(z, nr, nd, th)
        self._secrets = {"device_id": device_id, "receiver_id": receiver_id, "th": th,
                         "key": key, "sas": f"{crypto.pair_sas(th):06d}"}
        self.step = "enter_code"
        self.message = "Type the 6-digit code shown on VYNL."
        log.info("pairing code entry step (device %s)", self.device_ip)
        return PairingResult(True, self.step, None, self.message)

    # -- phase 2: user code
    def submit_code(self, code):
        """Compare the typed code with our SAS; on match POST /confirm (-> 202)."""
        with self._lock:
            if self.step != "enter_code" or self._secrets is None:
                return PairingResult(False, self.step, "bad_state", MESSAGES["bad_state"])
            digits = normalize_code(code)
            if digits is None:
                # Not a 6-digit code: let the user retype, nothing sent.
                return PairingResult(False, self.step, "bad_code", MESSAGES["bad_code"])
            if not crypto.compare(digits.encode(), self._secrets["sas"].encode()):
                return self._fail("code_mismatch", "cancelled", cancel_device=True)
            sec = self._secrets
            mac = crypto.confirm_receiver(sec["key"], sec["th"])
            result = self.api.pair_confirm(self.pairing_id, mac.hex())
            if not result.ok:
                return self._fail(_api_error(result, default="confirm_failed"),
                                  cancel_device=True)
            self.step = "awaiting_button"
            self.message = "Code accepted. Press the VYNL knob."
            return PairingResult(True, self.step, None, self.message)

    # -- phase 3: wait for the knob press
    def wait_until_paired(self, timeout=PAIR_WAIT_S, poll_interval=PAIR_POLL_S):
        if self.step != "awaiting_button" or self._secrets is None:
            return PairingResult(False, self.step, "bad_state", MESSAGES["bad_state"])
        deadline = time.monotonic() + timeout
        while not self._cancel.is_set():
            status = self.api.pair_status(self.pairing_id)
            data = status.data if isinstance(status.data, dict) else {}
            state = data.get("state") if status.ok else None
            if state == "paired":
                return self._finish(data)
            if state in ("failed", "cancelled", "expired"):
                return self._fail(state if state != "failed" else "failed",
                                  "cancelled" if state == "cancelled" else "failed")
            if status.status == 404:
                return self._fail("expired")
            if time.monotonic() >= deadline:
                return self._fail("expired", cancel_device=True)
            self._cancel.wait(poll_interval)
        return self._fail("cancelled", "cancelled", cancel_device=True)

    def _finish(self, data):
        sec = self._secrets
        try:
            confirm = bytes.fromhex(data["confirm"])
        except (KeyError, ValueError, TypeError):
            return self._fail("pairing_tampered")
        if not crypto.compare(confirm, crypto.confirm_device(sec["key"], sec["th"])):
            return self._fail("pairing_tampered")
        record = PairingRecord(sec["device_id"], sec["receiver_id"], sec["key"],
                               self.receiver_name,
                               datetime.datetime.now(datetime.timezone.utc)
                               .strftime("%Y-%m-%dT%H:%M:%SZ"),
                               self.device_ip.split(":")[0] if self.device_ip else None)
        self._secrets = None
        self.record = record
        self.fingerprint = record.fingerprint
        try:
            if self.path is not False:
                save_pairing(record, self.path)
        except OSError:
            self.step = "paired"
            self.error = "save_failed"
            self.message = MESSAGES["save_failed"]
            return PairingResult(False, "paired", "save_failed", self.message, record.fingerprint)
        self.step = "paired"
        self.message = f"Paired. Fingerprint {record.fingerprint}"
        log.info("PAIR ok fp=%s", record.fingerprint)
        return PairingResult(True, "paired", None, self.message, record.fingerprint)

    def confirm(self, code, on_awaiting_button=None, timeout=PAIR_WAIT_S,
                poll_interval=PAIR_POLL_S):
        """submit_code + (callback) + wait_until_paired."""
        result = self.submit_code(code)
        if not result.ok:
            return result
        if on_awaiting_button is not None:
            try:
                on_awaiting_button(result)
            except Exception:
                log.debug("on_awaiting_button callback failed")
        return self.wait_until_paired(timeout, poll_interval)

    def cancel(self):
        """Abort from any thread; POSTs /cancel if a pairing id exists."""
        self._cancel.set()
        with self._lock:
            if self.step in ("enter_code", "starting"):
                self._fail("cancelled", "cancelled", cancel_device=True)


def _api_error(result, default="failed"):
    if result.error in MESSAGES:
        return result.error
    if result.status is None:
        return result.error if result.error in ("timeout", "unreachable") else "unreachable"
    return default if result.status in (403,) else (result.error if result.error in MESSAGES else default)


def start_pairing(device_ip, receiver_name=None, path=None, api=None):
    """Begin pairing with the device at ``device_ip`` ("ip" or "ip:port").

    Blocking (run in a worker thread). Returns a :class:`PairingSession`
    whose ``step`` is ``enter_code`` on success or ``failed`` with ``error``.
    ``path=None`` saves to the app-dir pairing.json; ``path=False`` skips saving.
    """
    api = api or DeviceApi(device_ip)
    name = sanitize_text(receiver_name, RECEIVER_NAME_MAX) if receiver_name else default_receiver_name()
    session = PairingSession(api, device_ip, name, path)
    try:
        session._start()
    except Exception:  # never raise into the UI worker
        session._fail("failed", cancel_device=True)
    return session
