"""Pure recognition policy: request scheduling and track/position arbitration.

Nothing here touches Tk, the network, or the audio path, so every rule can be
unit-tested with synthetic clocks.

Track arbitration rules (``TrackArbiter.decide``):

* The first match, or any match while the current track is not yet
  *confident*, is accepted immediately. A track becomes confident once a
  second recognition of it agrees with the running clock (or once it was
  itself confirmed by two agreeing matches).
* A different track while a confident track is playing must be seen in two
  consecutive matches whose offsets describe one timeline (the second offset
  equals the first plus the elapsed wall time, within ``CONSISTENCY_TOLERANCE``)
  before the display switches. Exceptions that switch on one match:
  - a natural transition: the current track's clock has reached its end
    (``duration - TRACK_END_GRACE``) and the new match is near its own start;
  - the first match after sustained silence (record flipped or changed);
  - the match itself is strongly self-consistent: Shazam returned at least
    ``STRONG_OFFSET_MIN_COUNT`` fingerprint offsets spread by no more than
    ``STRONG_OFFSET_MAX_SPREAD`` seconds.
* For the same track, an offset within ``POSITION_TOLERANCE`` of the running
  clock produces a small bounded correction. Anything further away is a
  needle reposition (forward or backward) and is applied only after two
  consecutive matches agree on the new timeline. The displayed clock stays
  monotonic between confirmed repositions; a confirmed reposition is the only
  path that may move it backward.
* The same track recognized again near its start after its clock reached the
  end (or after silence) is a repeat play: the position restarts on one match.
"""
import time
from dataclasses import dataclass

POSITION_TOLERANCE = 8.0
CORRECTION_GAIN = .35
MAX_CORRECTION = 1.5
CONSISTENCY_TOLERANCE = 3.0
TRACK_END_GRACE = 15.0
NEW_TRACK_START_WINDOW = 45.0
STRONG_OFFSET_MIN_COUNT = 2
STRONG_OFFSET_MAX_SPREAD = .2

# Decision kinds.
NEW_TRACK = "new_track"
CORRECT = "correct"
REPOSITION = "reposition"
RESTART = "restart"
KEEP = "keep"
HOLD_SWITCH = "hold_switch"
HOLD_JUMP = "hold_jump"


@dataclass(frozen=True)
class Observation:
    identity: tuple
    position: object  # float seconds or None
    observed_at: float


@dataclass(frozen=True)
class Decision:
    kind: str
    position: object = None
    correction: float = 0.0


def offsets_strongly_agree(offsets):
    """True when one Shazam response carries several near-identical offsets."""
    values = [value for value in offsets or () if isinstance(value, (int, float))]
    if len(values) < STRONG_OFFSET_MIN_COUNT:
        return False
    return max(values) - min(values) <= STRONG_OFFSET_MAX_SPREAD


def _consistent(first, position, observed_at, tolerance=CONSISTENCY_TOLERANCE):
    """Two observations describe the same playback timeline."""
    if first.position is None or position is None:
        return True
    expected = first.position + (observed_at - first.observed_at)
    return abs(position - expected) <= tolerance


class TrackArbiter:
    """Decide how each recognition result changes the active track and clock."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.identity = None
        self.confident = False
        self.pending_switch = None
        self.pending_jump = None
        self.after_silence = False

    def mark_silence(self):
        """Sustained silence: the next match may be a different record side."""
        self.after_silence = True
        self.pending_jump = None

    def decide(self, identity, position, observed_at, predicted=None, duration=None,
               strong=False):
        """Return a Decision for one match.

        ``predicted`` is the running clock's position at ``observed_at`` for the
        current track (None when no clock is running); ``duration`` is the
        current track's locked duration.
        """
        has_position = isinstance(position, (int, float))
        position = float(position) if has_position else None
        track_ended = (isinstance(duration, (int, float)) and duration > 0 and
                       predicted is not None and predicted >= duration - TRACK_END_GRACE)
        near_start = position is None or position <= NEW_TRACK_START_WINDOW

        if self.identity is None or identity != self.identity:
            self.pending_jump = None
            natural = (self.after_silence or (track_ended and near_start) or strong)
            pending = self.pending_switch
            confirmed = (pending is not None and pending.identity == identity and
                         _consistent(pending, position, observed_at))
            if self.identity is None or not self.confident or natural or confirmed:
                self.identity = identity
                self.confident = bool(confirmed)
                self.pending_switch = None
                self.after_silence = False
                return Decision(NEW_TRACK, position)
            self.pending_switch = Observation(identity, position, observed_at)
            return Decision(HOLD_SWITCH, position)

        # Same track.
        self.pending_switch = None
        if position is None or predicted is None:
            self.after_silence = False
            return Decision(KEEP)
        error = position - predicted
        if abs(error) <= POSITION_TOLERANCE:
            self.pending_jump = None
            self.confident = True
            self.after_silence = False
            correction = max(-MAX_CORRECTION, min(MAX_CORRECTION, error * CORRECTION_GAIN))
            return Decision(CORRECT, position, correction)
        if near_start and error < 0 and (track_ended or self.after_silence):
            # Same song played again from the top (repeat or re-dropped needle).
            self.pending_jump = None
            self.after_silence = False
            return Decision(RESTART, position)
        jump = self.pending_jump
        if jump is not None and _consistent(jump, position, observed_at):
            self.pending_jump = None
            self.confident = True
            self.after_silence = False
            kind = RESTART if (error < 0 and near_start) else REPOSITION
            return Decision(kind, position)
        self.pending_jump = Observation(identity, position, observed_at)
        return Decision(HOLD_JUMP, position)


class RecognitionScheduler:
    """One-at-a-time request cadence with capped exponential back-off.

    ``interval`` is the user's cadence setting and is measured from the start
    of one request to the start of the next. Service failures (exceptions,
    timeouts) back off as ``interval * 2**failures`` up to ``BACKOFF_CAP``;
    a successful response, including "no match", clears the back-off. A
    manual Identify may bypass back-off, but never overlaps an in-flight
    request and never fires more often than ``MIN_FORCE_SPACING``.
    """

    BACKOFF_CAP = 120.0
    MIN_FORCE_SPACING = 2.0

    def __init__(self, interval, first_delay, now=None):
        now = time.monotonic() if now is None else now
        self.interval = float(interval)
        self.next_attempt = now + first_delay
        self.failures = 0
        self.in_flight = False
        self.last_attempt = None

    def due(self, now, force=False):
        if self.in_flight:
            return False
        if force:
            return self.last_attempt is None or now - self.last_attempt >= self.MIN_FORCE_SPACING
        return now >= self.next_attempt

    def defer(self, now, seconds):
        self.next_attempt = max(self.next_attempt, now + seconds) if self.failures else now + seconds

    def started(self, now):
        self.in_flight = True
        self.last_attempt = now
        self.next_attempt = now + self.interval

    def succeeded(self, now):
        self.in_flight = False
        self.failures = 0
        self.next_attempt = max(self.next_attempt, now + 1.0)

    def failed(self, now):
        self.in_flight = False
        self.failures += 1
        delay = min(self.BACKOFF_CAP, self.interval * (2 ** self.failures))
        self.next_attempt = now + delay
        return delay

    def backing_off(self, now):
        return self.failures > 0 and now < self.next_attempt


NOW_PLAYING_KEEPALIVE = 15.0
NOW_PLAYING_DRIFT = 1.5


def now_playing_publish_due(last, identity, playing, position, now):
    """Contract §5 cadence: change, play/pause, >1.5 s drift, or 15 s keep-alive.

    ``last`` is ``(identity, playing, position, sent_at)`` of the previous send
    or None.
    """
    if last is None:
        return True
    last_identity, last_playing, last_position, sent_at = last
    if identity != last_identity or playing != last_playing:
        return True
    if now - sent_at >= NOW_PLAYING_KEEPALIVE:
        return True
    device_estimate = last_position + ((now - sent_at) if last_playing else 0.0)
    return abs(position - device_estimate) > NOW_PLAYING_DRIFT
