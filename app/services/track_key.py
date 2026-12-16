import re
import unicodedata


def _norm_str(s: str) -> str:
    """Python twin of JS _normStr (utils.js) — the two must return identical strings.

    Strings with no ASCII letter/digit left after normalisation (Cyrillic, CJK,
    "#####") fall back to the trimmed, lowercased raw text so they stay distinct.
    Until key version 2 this returned the raw text with its case and spaces,
    while JS lowercased it — keys built in the browser missed backend keys for
    every non-Latin name. migrate_key_v2 converts stored v1 keys.
    """
    raw = str(s or '').strip().lower()
    norm = unicodedata.normalize('NFD', raw)
    norm = ''.join(c for c in norm if unicodedata.category(c) != 'Mn')
    norm = re.sub(r'[^a-z0-9]+', ' ', norm).strip()
    return norm or raw  # symbol-only strings mustn't all collapse to the same empty key


norm_str = _norm_str  # public alias used by artwork_cache

TRACK_KEY_VERSION = 2


def migrate_component_v2(comp: str) -> str:
    """v1 → v2 for one normalised component (artist, album, or a title).

    A v1 component is either already-normalised ASCII (lower/strip are no-ops)
    or the raw fallback text, which v2 trims and lowercases.
    """
    return comp.strip().lower()


def migrate_key_v2(key: str) -> str:
    """v1 → v2 for a full 'artist|||album|||[disc.]part' track key."""
    parts = key.split('|||')
    if len(parts) != 3:
        return key  # raw text containing '|||' — can't be split safely, leave it
    # The disc prefix is ASCII digits + '.', which a raw-fallback title can't
    # start with (it has no ASCII digits by definition).
    m = re.match(r'^(\d+\.)?(.*)$', parts[2], re.S)
    return '|||'.join((migrate_component_v2(parts[0]), migrate_component_v2(parts[1]),
                       (m.group(1) or '') + migrate_component_v2(m.group(2))))


def track_key(artist: str, album: str, track_nr: int | None, disc_nr: int | None, title: str) -> str:
    disc_prefix = f"{disc_nr}." if (disc_nr or 0) > 1 else ""
    if disc_prefix:
        # Multi-disc: use title because iPod/iTunes stores global track numbers
        # while file tags store per-disc numbers — they never agree.
        track_part = _norm_str(title)
    else:
        track_part = str(track_nr) if (track_nr or 0) > 0 else _norm_str(title)
    return f"{_norm_str(artist)}|||{_norm_str(album)}|||{disc_prefix}{track_part}"


def lib_track_key(track: dict, group_artist: str, album_name: str) -> str:
    """Key for a track object from a parsed device library (gpod.py _parse output).

    Podcasts key by show name (the album) as the artist component — the track's
    own artist tag holds the episode author and differs from the show grouping.
    Must stay in step with JS _buildDeviceMap / _buildSrcKeyMap in device.js.
    """
    if track.get('mediatype') == 'podcast':
        artist = album_name
    else:
        artist = track.get('artist') or group_artist
    return track_key(artist, album_name, track.get('track_nr'), track.get('disc_nr'), track.get('title', ''))
