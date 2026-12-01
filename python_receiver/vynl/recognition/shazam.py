"""Shazam recognition and response parsing."""
import os
import ssl
import statistics
import warnings

from ..core.protocol import BLOCK_MS

RECOGNITION_SECONDS = 10
RECOGNITION_BLOCKS = RECOGNITION_SECONDS * 1000 // BLOCK_MS
AUTO_RECOGNITION_INTERVAL = 8
MIN_NEW_RECOGNITION_SECONDS = 6
MIN_NEW_RECOGNITION_BLOCKS = MIN_NEW_RECOGNITION_SECONDS * 1000 // BLOCK_MS
# Upper bound for one complete Shazam request (ShazamIO retries included).
RECOGNITION_TIMEOUT = 30.0


def parse_recognition_result(result):
    """Return a small stable view of Shazam's response dictionary."""
    track = result.get("track") if isinstance(result, dict) else None
    if not isinstance(track, dict):
        return None
    images = track.get("images") or {}
    lyrics = []
    for section in track.get("sections") or []:
        if not isinstance(section, dict) or section.get("type") != "LYRICS":
            continue
        for line in section.get("text") or []:
            if isinstance(line, str) and line.strip():
                lyrics.append(line.strip())
    duration = track.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = None
    offsets = [match.get("offset") for match in result.get("matches", [])
               if isinstance(match, dict) and isinstance(match.get("offset"), (int, float))]
    match_offset = statistics.median(offsets) if offsets else None
    return {
        "title": track.get("title") or "Unknown title",
        "artist": track.get("subtitle") or "Unknown artist",
        "artwork": images.get("coverarthq") or images.get("coverart") or "",
        "url": track.get("url") or "",
        "duration": duration,
        "lyrics": lyrics,
        # Shazam's offset is the position in the reference recording matching
        # the beginning of our captured query window.
        "match_offset": match_offset,
        # All fingerprint offsets; several near-identical values let the
        # track arbiter trust a single response (see tracking.py).
        "offsets": tuple(offsets),
    }


def write_recognition_wav(path, pcm, channels, rate):
    """Write the captured window as 16-bit PCM WAV for the fingerprinting client."""
    import wave
    with wave.open(path, "wb") as wav:
        wav.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)


def recognize_pcm(pcm, channels, rate, timeout=RECOGNITION_TIMEOUT):
    """Blocking, bounded recognition of one PCM window. Run off the Tk thread."""
    import asyncio
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".wav") as handle:
        write_recognition_wav(handle.name, pcm, channels, rate)
        return asyncio.run(asyncio.wait_for(recognize_file(handle.name), timeout))


async def recognize_file(path):
    import certifi
    from aiohttp_retry import ExponentialRetry
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Couldn't find ffmpeg or avconv.*")
        from shazamio import Shazam
        from shazamio.client import HTTPClient

    class TrustedHTTPClient(HTTPClient):
        async def request(self, method, url, *args, **kwargs):
            # Python.org macOS builds may not inherit the Keychain trust store.
            kwargs.setdefault("ssl", ssl.create_default_context(cafile=certifi.where()))
            return await super().request(method, url, *args, **kwargs)

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    # ShazamIO 0.8.1 creates a request client per recognition and exposes no
    # context-manager/close API; keep the compatibility surface deliberately small.
    retries = ExponentialRetry(attempts=3, max_timeout=8, statuses={429, 500, 502, 503, 504})
    client = TrustedHTTPClient(retry_options=retries)
    return parse_recognition_result(await Shazam(http_client=client).recognize(path))
