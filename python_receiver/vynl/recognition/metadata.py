"""Track identity normalization and catalog duration lookup."""
import difflib
import json
import re
import ssl
import urllib.parse
import urllib.request

_DURATION_CACHE = {}


def normalize_track_text(value):
    """Normalize catalog spelling without merging genuinely different songs."""
    value = (value or "").casefold()
    value = re.sub(
        r"[\[(].*?(feat\.?|ft\.?|remaster|version|edit|official\s+(?:music\s+)?video|"
        r"official\s+audio|lyric\s+video|visualizer).*?[\])]", " ", value)
    value = value.replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", value))


def track_identity(title, artist):
    return normalize_track_text(title), normalize_track_text(artist)


def _catalog_score(title, artist, candidate_title, candidate_artist):
    wanted_title, wanted_artist = track_identity(title, artist)
    found_title, found_artist = track_identity(candidate_title, candidate_artist)
    # Official uploads are often titled "Artist - Track". Treat that prefix as
    # provider decoration when the candidate artist confirms the same name.
    artist_prefix = found_artist + " "
    if found_artist and found_title.startswith(artist_prefix):
        found_title = found_title[len(artist_prefix):]
    title_score = difflib.SequenceMatcher(None, wanted_title, found_title).ratio()
    artist_score = difflib.SequenceMatcher(None, wanted_artist, found_artist).ratio()
    return title_score * .7 + artist_score * .3


def _best_catalog_duration(title, artist, candidates):
    best_score, best_duration = 0.0, None
    for candidate_title, candidate_artist, duration in candidates:
        if not isinstance(duration, (int, float)) or not 30 <= duration <= 1800:
            continue
        score = _catalog_score(title, artist, candidate_title, candidate_artist)
        if score > best_score:
            best_score, best_duration = score, float(duration)
    return best_duration if best_score >= .72 else None


def _read_json(url):
    import certifi
    request = urllib.request.Request(url, headers={"User-Agent": "VYNL/1.0"})
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(request, timeout=5, context=context) as response:
        return json.load(response)


def _read_bytes(url):
    import certifi
    request = urllib.request.Request(url, headers={"User-Agent": "VYNL/1.0"})
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(request, timeout=8, context=context) as response:
        return response.read()


def lookup_track_duration(title, artist):
    """Resolve and cache duration using two public catalogs with fuzzy validation."""
    cache_key = track_identity(title, artist)
    if cache_key in _DURATION_CACHE:
        return _DURATION_CACHE[cache_key]

    duration = None
    # Only remember "no duration" when every catalog answered. A network
    # failure must not pin a track to an unknown duration for the session.
    failed = False
    try:
        query = urllib.parse.urlencode({"term": f"{title} {artist}", "entity": "song", "limit": 15})
        result = _read_json(f"https://itunes.apple.com/search?{query}")
        tracks = result.get("results", []) if isinstance(result, dict) else []
        candidates = [(track.get("trackName"), track.get("artistName"),
                       track.get("trackTimeMillis", 0) / 1000) for track in tracks]
        duration = _best_catalog_duration(title, artist, candidates)
    except Exception:
        failed = True

    if duration is None:
        try:
            query = urllib.parse.urlencode({"q": f'track:"{title}" artist:"{artist}"', "limit": 15})
            result = _read_json(f"https://api.deezer.com/search?{query}")
            tracks = result.get("data", []) if isinstance(result, dict) else []
            candidates = [(track.get("title"), (track.get("artist") or {}).get("name"),
                           track.get("duration")) for track in tracks]
            duration = _best_catalog_duration(title, artist, candidates)
        except Exception:
            failed = True

    if duration is None:
        try:
            # Imported lazily: lyrics.py depends on this module's helpers.
            from .lyrics import lookup_lyrics
            lyrics = lookup_lyrics(title, artist)
            duration = lyrics.get("duration") if lyrics else None
        except Exception:
            failed = True

    if duration is not None or not failed:
        _DURATION_CACHE[cache_key] = duration
    return duration
