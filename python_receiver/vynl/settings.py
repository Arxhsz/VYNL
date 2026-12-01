"""User preference storage and application-support paths.

Gain migration policy (contract §7.1):
- Desktop output gain steps are -6, -3, 0, +3, +6 dB; new installs default to 0 dB.
- A stored +9 dB (removed step) migrates to +6 dB, the closest remaining step.
- A stored +6 dB is kept as-is. Earlier builds rewrote the whole settings file on
  every launch, so a +6 written by an old default cannot be told apart from a
  deliberate user choice; overriding it would silently make playback 6 dB quieter
  for users who picked it. Users who want unity gain select 0 dB once.
- Any other stored value (including booleans and strings) falls back to 0 dB.
"""
import json
import math
import os
import sys
import tempfile


def get_vynl_app_dir():
    """Return the platform-appropriate application support directory."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~/AppData/Roaming")
        return os.path.join(base, "VYNL")
    return os.path.expanduser("~/Library/Application Support/VYNL")


SPOTIFY_CONFIG = os.path.join(get_vynl_app_dir(), "spotify.json")
SETTINGS_PATH = os.path.join(get_vynl_app_dir(), "settings.json")

# Desktop output gain steps (contract §7.1) and the UI cycle order, which
# mirrors the firmware NORMAL gain cycle 0 -> +3 -> +6 -> -3 -> -6 -> 0.
GAIN_STEPS_DB = (-6.0, -3.0, 0.0, 3.0, 6.0)
GAIN_CYCLE_DB = (0.0, 3.0, 6.0, -3.0, -6.0)
# Removed or legacy gain values and what they become on load.
GAIN_MIGRATIONS_DB = {9.0: 6.0}

LATENCY_PROFILES = ("low", "balanced", "max")
RECOGNITION_INTERVALS = (6, 8, 10)

DEFAULT_SETTINGS = {
    "auto_identify": True,
    "output_gain_db": 0.0,
    "recognition_interval": 8,
    "spotify_sync": False,
    "censor_mode": False,
    "latency_profile": "balanced",
    "s24_enabled": False,
    "audio_tag_enabled": False,
}


def _is_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def normalize_gain_db(value):
    """Return a valid desktop gain step for ``value`` or None if it is unusable."""
    if not _is_number(value):
        return None
    value = float(value)
    value = GAIN_MIGRATIONS_DB.get(value, value)
    return value if value in GAIN_STEPS_DB else None


def next_gain_db(current):
    """Next step in the UI cycle; unknown values restart at 0 dB."""
    current = normalize_gain_db(current)
    if current is None:
        return GAIN_CYCLE_DB[0]
    return GAIN_CYCLE_DB[(GAIN_CYCLE_DB.index(current) + 1) % len(GAIN_CYCLE_DB)]


def _validate_bool(value):
    return value if isinstance(value, bool) else None


def _validate_interval(value):
    if _is_number(value) and int(value) == value and int(value) in RECOGNITION_INTERVALS:
        return int(value)
    return None


def _validate_profile(value):
    return value if isinstance(value, str) and value in LATENCY_PROFILES else None


# key -> validator returning the normalized value or None (= use default).
SETTING_VALIDATORS = {
    "auto_identify": _validate_bool,
    "output_gain_db": normalize_gain_db,
    "recognition_interval": _validate_interval,
    "spotify_sync": _validate_bool,
    "censor_mode": _validate_bool,
    "latency_profile": _validate_profile,
    "s24_enabled": _validate_bool,
    "audio_tag_enabled": _validate_bool,
}


def validate_settings(values):
    """Return a complete, valid settings dict built from ``values``."""
    settings = dict(DEFAULT_SETTINGS)
    if not isinstance(values, dict):
        return settings
    for key, validator in SETTING_VALIDATORS.items():
        if key in values:
            normalized = validator(values[key])
            if normalized is not None:
                settings[key] = normalized
    return settings


def load_app_settings(path=SETTINGS_PATH):
    """Load the small user preference file without making startup fragile."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
    except (FileNotFoundError, OSError, ValueError, TypeError, UnicodeDecodeError):
        return dict(DEFAULT_SETTINGS)
    return validate_settings(stored)


def save_app_settings(settings, path=SETTINGS_PATH):
    """Atomically save preferences so a forced quit cannot corrupt them.

    Known keys are validated (invalid values are replaced by defaults); unknown
    keys are written through unchanged so newer/other components keep theirs.
    """
    data = dict(settings) if isinstance(settings, dict) else {}
    data.update(validate_settings(data))
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, mode=0o700, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
