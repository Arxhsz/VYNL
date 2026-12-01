"""Background track enrichment: duration, lyrics, censor plan, and artwork.

Everything here blocks on the network and must run on a worker thread. Results
are cached per track identity so repeated recognitions of the same song (and
replays) do not repeat catalog, lyrics, or artwork requests.
"""
import collections
import io
import threading
import time

from .lyrics import lookup_lyrics, prepare_lyrics
from .metadata import _read_bytes, lookup_track_duration, track_identity

# Failed or empty lookups are retried after this long, successful ones are
# kept for the session (bounded by the LRU size).
NEGATIVE_TTL = 60.0


class TrackCache:
    """Small thread-safe LRU keyed by track identity (or artwork URL)."""

    def __init__(self, capacity=32, clock=time.monotonic):
        self._items = collections.OrderedDict()
        self._lock = threading.Lock()
        self._capacity = capacity
        self._clock = clock

    def get(self, key, field):
        with self._lock:
            entry = self._items.get(key)
            if entry is None or field not in entry:
                return None, False
            value, stored_at = entry[field]
            if value is None and self._clock() - stored_at > NEGATIVE_TTL:
                del entry[field]
                return None, False
            self._items.move_to_end(key)
            return value, True

    def put(self, key, field, value):
        with self._lock:
            entry = self._items.setdefault(key, {})
            entry[field] = (value, self._clock())
            self._items.move_to_end(key)
            while len(self._items) > self._capacity:
                self._items.popitem(last=False)

    def clear(self):
        with self._lock:
            self._items.clear()


TRACK_CACHE = TrackCache()
ARTWORK_CACHE = TrackCache(capacity=8)


def enrich_track(title, artist, duration=None, fallback_lines=None, provided_lyrics=None,
                 cache=TRACK_CACHE, duration_lookup=lookup_track_duration,
                 lyrics_lookup=lookup_lyrics):
    """Resolve duration and lyrics, then validate and pre-compute lyric data.

    Returns {"duration", "lyrics_data"}; ``lyrics_data`` already carries the
    display list (with instrumental markers) and the censor plan.
    """
    key = track_identity(title, artist)
    if not duration:
        duration, known = cache.get(key, "duration")
        if not known:
            try:
                duration = duration_lookup(title, artist)
            except Exception:
                duration = None
            cache.put(key, "duration", duration)
    lyrics = provided_lyrics
    if lyrics is None:
        lyrics, known = cache.get(key, "lyrics")
        if not known:
            try:
                lyrics = lyrics_lookup(title, artist, duration, fallback_lines)
            except Exception:
                lyrics = None
            cache.put(key, "lyrics", lyrics)
    if not duration and lyrics:
        duration = lyrics.get("duration")
    return {"duration": duration, "lyrics_data": prepare_lyrics(lyrics, duration)}


def load_artwork(url, asset_resolver=None, cache=ARTWORK_CACHE, fetch=_read_bytes):
    """Download/decode artwork and derive its palette. Returns (image, palette)."""
    from PIL import Image

    cached, known = cache.get(url, "artwork")
    if known and cached is not None:
        return cached
    if url.startswith("asset:"):
        with open(asset_resolver(url.removeprefix("asset:")), "rb") as handle:
            data = handle.read()
    else:
        data = fetch(url)
    image = Image.open(io.BytesIO(data)).convert("RGB")
    image.load()
    result = (image, album_palette(image))
    cache.put(url, "artwork", result)
    return result


def album_palette(image):
    """Extract and gently enrich three distinct album-cover colors."""
    import colorsys

    from PIL import Image
    sample = image.resize((72, 72), Image.Resampling.LANCZOS)
    quantized = sample.quantize(colors=10, method=Image.Quantize.MEDIANCUT)
    palette = quantized.getpalette()
    ranked = sorted(quantized.getcolors() or [], reverse=True)
    choices = []
    for _, index in ranked:
        color = tuple(palette[index * 3:index * 3 + 3])
        if max(color) < 34 or min(color) > 235:
            continue
        if any(sum((a - b) ** 2 for a, b in zip(color, prior)) < 2300
               for prior in choices):
            continue
        choices.append(color)
        if len(choices) == 3:
            break
    while len(choices) < 3:
        choices.append(((0, 191, 255), (148, 0, 211), (0, 0, 255))[len(choices)])
    hsv = [colorsys.rgb_to_hsv(*(component / 255 for component in color))
           for color in choices]
    anchor = max(hsv, key=lambda value: value[1])[0]
    muted_cover = max(value[1] for value in hsv) < .45
    offsets = (-.16, 0.0, .16)
    enriched = []
    for index, (hue, saturation, value) in enumerate(hsv):
        if muted_cover or saturation < .2:
            hue = (anchor + offsets[index]) % 1.0
        saturation = max(.38, min(.72, saturation * 1.28))
        value = max(.38, min(.82, value))
        rgb = colorsys.hsv_to_rgb(hue, saturation, value)
        enriched.append(tuple(round(component * 255) for component in rgb))
    return tuple("#" + "".join(f"{component:02x}" for component in color)
                 for color in enriched)
