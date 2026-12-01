"""Lyrics: LRC parsing, provider lookup, timing estimation, and censorship."""
import re
import urllib.parse

from .metadata import _catalog_score, _read_json, normalize_track_text

CENSORED_WORDS = {
    "ass", "asshole", "bastard", "bitch", "bullshit", "cunt", "damn",
    "dick", "fuck", "fucker", "fucking", "motherfucker", "nigga", "nigger",
    "piss", "pussy", "shit", "slut", "whore",
}


def mask_explicit_words(text):
    """Mask explicit lyric words while retaining punctuation and line shape."""
    def replace(match):
        normalized = re.sub(r"[^a-z]", "", match.group(0).lower())
        return "*" * len(normalized) if normalized in CENSORED_WORDS else match.group(0)

    return re.sub(r"[A-Za-z]+(?:['’][A-Za-z]+)?", replace, text or "")


_LINE_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_WORD_TAG = re.compile(r"<(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)>")
_OFFSET_TAG = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z*'’]+")


def _tag_seconds(minutes, seconds):
    # "[mm:ss.xx]", "[mm:ss.xxx]" and the "[mm:ss:xx]" variant all occur.
    return int(minutes) * 60 + float(seconds.replace(":", "."))


def _parse_word_tags(body):
    """Split an enhanced-LRC body into (text, words).

    ``words`` is a list of (start, end_or_None, word, verified). A tag that
    precedes exactly one word gives that word a verified start; a segment
    holding several words is spread evenly inside its tagged span and marked
    unverified.
    """
    tags = list(_WORD_TAG.finditer(body))
    if not tags:
        return body.strip(), None
    segments = []
    lead = body[:tags[0].start()]
    for index, tag in enumerate(tags):
        end = tags[index + 1].start() if index + 1 < len(tags) else len(body)
        segments.append((_tag_seconds(tag.group(1), tag.group(2)), body[tag.end():end]))
    text = " ".join((lead + "".join(segment for _, segment in segments)).split())
    words = []
    for index, (start, segment) in enumerate(segments):
        found = _WORD.findall(segment)
        if not found:
            continue
        next_start = segments[index + 1][0] if index + 1 < len(segments) else None
        if len(found) == 1:
            words.append((start, next_start, found[0], True))
            continue
        span = ((next_start - start) if next_start is not None and next_start > start
                else .35 * len(found))
        for word_index, word in enumerate(found):
            words.append((start + span * word_index / len(found),
                          start + span * (word_index + 1) / len(found), word, False))
    return text, words or None


def parse_lrc(value):
    """Parse LRC, including [offset:], repeated line stamps and enhanced word tags.

    Returns sorted (start, text, words) tuples. Lines with a timestamp but no
    text are kept with ``text == ""``; they mark the end of the previous line
    (often an instrumental break). A positive ``[offset:ms]`` shows lyrics
    earlier, per the LRC convention.
    """
    offset = 0.0
    entries = []
    for raw_line in (value or "").splitlines():
        line = raw_line.strip()
        offset_match = _OFFSET_TAG.match(line)
        if offset_match:
            offset = int(offset_match.group(1)) / 1000.0
            continue
        stamps = []
        position = 0
        while True:
            match = _LINE_TAG.match(line, position)
            if not match:
                break
            stamps.append(_tag_seconds(match.group(1), match.group(2)))
            position = match.end()
        if not stamps:
            continue
        text, words = _parse_word_tags(line[position:])
        for stamp in stamps:
            shifted = None
            if words:
                # Word tags are absolute for the first stamp; repeated stamps
                # (a chorus listed once) reuse the same relative timing.
                delta = stamp - stamps[0]
                shifted = tuple((start + delta, None if end is None else end + delta,
                                 word, verified) for start, end, word, verified in words)
            entries.append((stamp, text, shifted))
    result = []
    for stamp, text, words in entries:
        if words:
            words = tuple((max(0.0, start - offset),
                           None if end is None else max(0.0, end - offset), word, verified)
                          for start, end, word, verified in words)
        result.append((max(0.0, stamp - offset), text, words))
    return sorted(result, key=lambda entry: entry[0])


def parse_synced_lyrics(value):
    """Parse LRC lines into stable (seconds, text) tuples (word tags removed)."""
    return [(start, text) for start, text, _ in parse_lrc(value) if text]


def parse_synced_lyrics_detail(value):
    """Return (timed, words, breaks) for a lyrics_data record.

    ``words`` aligns with ``timed`` (None where a line has no word tags) and
    ``breaks`` lists the times of empty timestamped lines.
    """
    timed, words, breaks = [], [], []
    for start, text, line_words in parse_lrc(value):
        if text:
            timed.append((start, text))
            words.append(line_words)
        else:
            breaks.append(start)
    return timed, (words if any(words) else None), breaks


def _select_lyrics_record(title, artist, records, duration=None):
    """Select the same recording, using duration to reject another song edition."""
    best = None
    best_score = 0.0
    for record in records:
        if not isinstance(record, dict):
            continue
        score = _catalog_score(title, artist, record.get("trackName", ""),
                               record.get("artistName", ""))
        found_duration = record.get("duration")
        if duration and isinstance(found_duration, (int, float)):
            difference = abs(float(found_duration) - float(duration))
            # Timed lyrics from a live, remastered, or extended recording can
            # look correct while drifting badly. Prefer no lyrics to the wrong
            # timeline when a trusted catalogue duration is already known.
            if difference > 12:
                continue
            score += .12 if difference <= 2 else max(-.18, .08 - difference / 80)
        # Prefer genuine LRC timing over a marginally closer spelling. LRCLIB
        # often labels an official upload as "Artist - Topic" while an exact
        # artist/title row contains only untimed text.
        if parse_synced_lyrics(record.get("syncedLyrics")):
            score += .22
        elif record.get("plainLyrics"):
            score += .02
        if score > best_score:
            best, best_score = record, score
    return best if best_score >= .68 else None


def estimate_lyric_timing(lines, duration):
    """Create a conservative line timeline when a provider has text but no LRC."""
    lines = [line.strip() for line in lines if isinstance(line, str) and line.strip()]
    if not lines or not isinstance(duration, (int, float)) or duration <= 20:
        return []
    intro = min(10.0, duration * .07)
    usable = max(1.0, duration - intro - min(8.0, duration * .05))
    weights = [max(2, len(re.findall(r"\w+", line))) for line in lines]
    total = sum(weights)
    cursor = intro
    timed = []
    for line, weight in zip(lines, weights):
        timed.append((cursor, line))
        cursor += usable * weight / total
    return timed


CENSOR_PAD = .06
INSTRUMENTAL_GAP_SECONDS = 10.0
GAP_MARKER = "♪"
LYRICS_DURATION_TOLERANCE = 6.0
LYRICS_DURATION_TOLERANCE_RATIO = .04


def _is_flagged(word):
    normalized = word.casefold().replace("'", "").replace("’", "")
    obscured = "*" in normalized
    normalized = normalized.replace("*", "")
    if normalized in CENSORED_WORDS:
        return True
    # Providers sometimes pre-mask words ("f***"); trust the visible initial.
    return obscured and normalized[:1] in {"f", "s", "b", "c", "n"}


def natural_line_end(start, text, next_start=None, words=None, breaks=()):
    """Estimate when a sung line finishes, bounded by the next line.

    Uses the last verified word time when available, then an explicit blank
    LRC line, then a speaking-rate estimate.
    """
    if words:
        last_start, last_end, _, _ = words[-1]
        end = (last_end if last_end is not None else last_start + .6) + .3
        return min(end, next_start) if next_start is not None else end
    for stamp in breaks or ():
        if start < stamp and (next_start is None or stamp <= next_start):
            return stamp
    count = len(_WORD.findall(text or ""))
    end = start + min(7.0, max(2.5, .55 * count + 1.2))
    return min(end, next_start) if next_start is not None else end


def with_instrumental_markers(timed, words=None, breaks=(), duration=None,
                              min_gap=INSTRUMENTAL_GAP_SECONDS):
    """Insert neutral GAP_MARKER lines into long intros/breaks/outros.

    Display-only: censorship and duration guards always use the real lines.
    """
    timed = list(timed or [])
    if not timed:
        return []
    display = []
    if timed[0][0] >= min_gap:
        display.append((0.0, GAP_MARKER))
    for index, (start, text) in enumerate(timed):
        display.append((start, text))
        next_start = timed[index + 1][0] if index + 1 < len(timed) else None
        line_words = words[index] if words and index < len(words) else None
        end = natural_line_end(start, text, next_start, line_words, breaks)
        boundary = next_start if next_start is not None else duration
        if isinstance(boundary, (int, float)) and boundary - end >= min_gap:
            display.append((end, GAP_MARKER))
    return display


def build_censor_plan(timed_lines, words=None, pad=CENSOR_PAD):
    """Return {"intervals", "verified", "mode"} for synchronized lyric lines.

    Lines with enhanced-LRC word tags yield *verified* windows; other lines
    spread their duration across words, which is only an *estimate*. Every
    window is padded by ``pad`` seconds on each side and overlaps are merged.
    ``mode`` is "verified", "estimated", "mixed", or None when nothing is muted.
    """
    raw = []
    timed_lines = list(timed_lines or [])
    for index, line in enumerate(timed_lines):
        line_start, text = line[0], line[1]
        if not isinstance(line_start, (int, float)) or not isinstance(text, str):
            continue
        line_words = words[index] if words and index < len(words) else None
        if line_words:
            for word_index, (start, end, word, verified) in enumerate(line_words):
                if not _is_flagged(word):
                    continue
                if end is None or end <= start:
                    following = (line_words[word_index + 1][0]
                                 if word_index + 1 < len(line_words) else None)
                    end = min(following, start + .6) if following else start + .45
                raw.append((max(0.0, start - pad), end + pad, bool(verified)))
            continue
        found = _WORD.findall(text)
        if not found:
            continue
        next_start = (timed_lines[index + 1][0] if index + 1 < len(timed_lines)
                      else line_start + max(2.0, len(found) * .38))
        if float(next_start) - line_start <= 8.0:
            line_end = float(next_start)
        else:
            # Followed by a long break: don't smear words across the gap.
            line_end = max(natural_line_end(line_start, text, next_start), line_start + 4.0)
        line_end = max(line_start + .35, line_end)
        word_span = (line_end - line_start) / len(found)
        for word_index, word in enumerate(found):
            if not _is_flagged(word):
                continue
            start = max(0.0, line_start + word_index * word_span - pad)
            end = min(line_end + pad, line_start + (word_index + 1) * word_span + pad)
            raw.append((start, end, False))
    merged = []
    for start, end, verified in sorted(raw):
        if merged and start <= merged[-1][1] + .04:
            previous = merged[-1]
            merged[-1] = (previous[0], max(previous[1], end), previous[2] and verified)
        else:
            merged.append((start, end, verified))
    flags = {verified for _, _, verified in merged}
    mode = (None if not merged else "verified" if flags == {True}
            else "estimated" if flags == {False} else "mixed")
    return {
        "intervals": tuple((start, end) for start, end, _ in merged),
        "verified": tuple(verified for _, _, verified in merged),
        "mode": mode,
    }


def build_censor_intervals(timed_lines, words=None):
    """(start, end) mute windows in track seconds, as the audio engine consumes."""
    return build_censor_plan(timed_lines, words)["intervals"]


def lyrics_timing_mismatch(lyrics_data, catalog_duration):
    """Reason string when synced lyrics cannot belong to this recording, else None."""
    if not lyrics_data or lyrics_data.get("estimated"):
        return None
    if not isinstance(catalog_duration, (int, float)) or catalog_duration <= 0:
        return None
    tolerance = max(LYRICS_DURATION_TOLERANCE,
                    catalog_duration * LYRICS_DURATION_TOLERANCE_RATIO)
    lyric_duration = lyrics_data.get("duration")
    if (isinstance(lyric_duration, (int, float)) and lyric_duration > 0 and
            abs(lyric_duration - catalog_duration) > tolerance):
        return "duration mismatch"
    timed = lyrics_data.get("timed") or []
    if timed and timed[-1][0] > catalog_duration + 2.0:
        return "timestamps past end"
    return None


def prepare_lyrics(lyrics_data, catalog_duration=None):
    """Normalize, validate, and pre-compute display/censor data. Off the Tk thread.

    * lines become (float, str) tuples;
    * synced lyrics whose edition disagrees with the catalog duration are
      downgraded to an estimated timeline (``sync_rejected`` says why);
    * ``display`` adds neutral instrumental-gap markers;
    * ``censor`` holds the mute plan (empty for estimated timelines).
    """
    if not lyrics_data:
        return None
    data = dict(lyrics_data)
    timed = [(float(line[0]), str(line[1])) for line in data.get("timed") or []
             if len(line) >= 2 and isinstance(line[0], (int, float))]
    data["timed"] = timed
    words = data.get("words")
    if words is not None and len(words) != len(timed):
        words = None
    data["words"] = words
    reason = lyrics_timing_mismatch(data, catalog_duration)
    if reason:
        plain = data.get("plain") or [text for _, text in timed]
        data.update(timed=estimate_lyric_timing(plain, catalog_duration), estimated=True,
                    words=None, breaks=[], sync_rejected=reason,
                    duration=float(catalog_duration))
    if data.get("estimated"):
        data["display"] = list(data["timed"])
        data["censor"] = {"intervals": (), "verified": (), "mode": None}
    else:
        duration = data.get("duration") or catalog_duration
        data["display"] = with_instrumental_markers(
            data["timed"], data.get("words"), data.get("breaks") or (), duration)
        data["censor"] = build_censor_plan(data["timed"], data.get("words"))
    return data


def lookup_lyrics(title, artist, duration=None, fallback_lines=None):
    """Resolve lyrics through exact and fuzzy LRCLIB searches with a plain-text fallback."""
    variants = [title]
    simplified = re.split(r"\s+(?:/|–|—)\s+|\s*[([](?:feat\.?|ft\.?).*", title,
                          maxsplit=1, flags=re.IGNORECASE)[0].strip()
    if simplified and normalize_track_text(simplified) != normalize_track_text(title):
        variants.append(simplified)
    records = []
    seen = set()
    for candidate in variants:
        queries = [urllib.parse.urlencode({"track_name": candidate, "artist_name": artist}),
                   urllib.parse.urlencode({"q": f"{candidate} {artist}"})]
        for query in queries:
            try:
                result = _read_json(f"https://lrclib.net/api/search?{query}")
            except Exception:
                continue
            for record in result if isinstance(result, list) else []:
                key = record.get("id") or (record.get("trackName"), record.get("artistName"),
                                            record.get("duration"))
                if key not in seen:
                    seen.add(key)
                    records.append(record)
    best = _select_lyrics_record(title, artist, records, duration)
    secondary_plain = [line.strip() for line in (fallback_lines or [])
                       if isinstance(line, str) and line.strip()]
    secondary_sources = ["Shazam"] if secondary_plain else []
    try:
        url = ("https://api.lyrics.ovh/v1/" + urllib.parse.quote(artist, safe="") + "/" +
               urllib.parse.quote(title, safe=""))
        secondary_result = _read_json(url)
        provider_lines = [line.strip() for line in
                          (secondary_result.get("lyrics") or "").splitlines() if line.strip()]
        if provider_lines:
            secondary_plain.extend(provider_lines)
            secondary_sources.append("lyrics.ovh")
    except Exception:
        pass
    if best is not None:
        plain = [line.strip() for line in (best.get("plainLyrics") or "").splitlines()
                 if line.strip()]
        timed, words, breaks = parse_synced_lyrics_detail(best.get("syncedLyrics"))
        resolved_duration = (float(best["duration"])
                             if isinstance(best.get("duration"), (int, float)) else duration)
        return {
            "duration": resolved_duration,
            "timed": timed or estimate_lyric_timing(plain, resolved_duration),
            "words": words if timed else None,
            "breaks": breaks if timed else [],
            "plain": plain,
            "estimated": not bool(timed),
            "provider": "LRCLIB",
            "alternate_plain": secondary_plain,
            "sources": tuple(["LRCLIB", *secondary_sources]),
        }

    plain = secondary_plain
    if not plain:
        return None
    return {
        "duration": duration,
        "timed": estimate_lyric_timing(plain, duration),
        "plain": plain,
        "estimated": True,
        "provider": "fallback",
        "alternate_plain": secondary_plain,
        "sources": tuple(secondary_sources),
    }
