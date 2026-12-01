"""Desktop connection state machine (contract §1.1).

The state is *derived* every network-loop iteration from recent facts only,
by the pure function :func:`derive_state`. Never derive it from historical
totals (packet or ACK counts).
"""
import enum
import math
from dataclasses import dataclass
from typing import Optional, Tuple

from .protocol import ACK_TIMEOUT_S, AUDIO_RECENT_S


class ConnectionState(enum.Enum):
    """Authoritative connection state shared between the receiver engine and the UI."""
    DISCONNECTED = "disconnected"
    DISCOVERING = "discovering"
    DEVICE_FOUND = "device_found"
    CONNECTED = "connected"
    WAITING_FOR_STREAM = "waiting_for_stream"
    BUFFERING = "buffering"
    STREAMING = "streaming"
    RECONNECTING = "reconnecting"
    ERROR = "error"


@dataclass(frozen=True)
class StateInputs:
    """Inputs to :func:`derive_state`; ages are seconds (``math.inf`` = never)."""
    running: bool = True
    socket_ok: bool = True
    fatal: Optional[str] = None
    peer: Optional[Tuple[str, int]] = None
    ack_age: float = math.inf
    lease_ok: bool = False
    dev_stream_requested: Optional[bool] = None
    audio_age: float = math.inf
    jitter_playing: bool = False


def derive_state(inputs):
    """Contract §1.1 table, first matching row wins."""
    if not inputs.socket_ok and not inputs.running:
        return ConnectionState.DISCONNECTED
    if inputs.fatal is not None:
        return ConnectionState.ERROR
    if not inputs.socket_ok:
        # Running but not bound and no fatal code yet (start-up instant).
        return ConnectionState.DISCONNECTED
    if inputs.peer is None:
        return ConnectionState.DISCOVERING
    if inputs.audio_age <= AUDIO_RECENT_S:
        return ConnectionState.STREAMING if inputs.jitter_playing else ConnectionState.BUFFERING
    if inputs.ack_age > ACK_TIMEOUT_S:
        return ConnectionState.RECONNECTING
    if not inputs.lease_ok:
        return ConnectionState.DEVICE_FOUND
    if inputs.dev_stream_requested is True:
        return ConnectionState.WAITING_FOR_STREAM
    return ConnectionState.CONNECTED
