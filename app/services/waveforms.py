"""Per-track waveform ("seekprint") pre-computation from Plex loudness data.

Plex's loudness analysis stores a per-track curve at ~10 values/second (EBU R128
momentary loudness: 400 ms trailing window, a value every 100 ms, dB/LUFS) — the data Plexamp draws in its seek bar. This
module fetches that curve for every track in the linked server's music
sections, reduces it to a compact bar waveform sized for the iPod Classic's
320×240 screen, and stores it next to the database. Nothing here touches the
iPod or the iTunesDB.

Files (under ``DB_PATH.parent / "waveforms"``), named by the sha1 of the nasTune
track key so a reader holding only a track's tags can find its file without
the DB::

    <hh>/<sha1(track_key)>.wave       reduced waveform (format below)
    <hh>/<sha1(track_key)>.levels.gz  raw levels: gzip of int16 LE centi-dB
                                      (value/100 = dB), -32768 = no value

``hh`` = first two hex chars of the sha1. Several Plex items with the same
track key (duplicates across sections) share one file.

``.wave`` format, version 1 — all little-endian, 12-byte header::

    offset size  type     field
    0      4     char[4]  magic        b"NTWV"
    4      1     u8       version      1
    5      2     u16      bars         number of bars
    7      1     u8       half_height  max bar half-height in px
    8      4     u32      duration_ms  track duration
    12     bars  u8[]     bar values   each in 1..half_height

Bar ``i`` covers ``[i*duration/bars, (i+1)*duration/bars)``. Render mirrored
around a centre line: ``v`` px above and ``v`` px below. Defaults replace the
iPod Classic's Now Playing progress bar, measured at 204×14 px (LCD x 58–262,
y 206–220, between the elapsed/remaining labels): one value per pixel
column → 204 values, drawn solid like Plexamp's seek-bar waveform. A reader
wanting gapped bars takes the max of each group (max of 3 → 68 bars of 2 px +
1 px gap) — the result matches a 68-bar reduction to within 1–2 px. Height may
exceed the bar: nothing sits above/below it
except the album-art reflection (art ends at y 178, reflection fades out by
~y 204) and the bar's own reflection. ±12 px on the bar's centre line (y 213)
spans y 201–225, touching only the near-white reflection tail; ±24 is the
hard limit (art above, screen edge below). Measured from an Apple product
render, so ±1 px; readers should scale to the header's bars/half_height.
"""
import array
import asyncio
import gzip
import hashlib
import json
import logging
import math
import os
import re
import shutil
import struct
import sys
import time
import uuid
from pathlib import Path

import aiosqlite
import httpx

from app.services import plex as plex_svc
from app.services.db import DB_PATH

log = logging.getLogger(__name__)

WAVEFORM_DIR = DB_PATH.parent / "waveforms"

# Device-format parameters. Changing any of them makes the next build
# re-reduce every track from its stored .levels.gz (no Plex calls).
WAVE_BARS = 204         # one value per pixel column of the 204 px progress bar
WAVE_HALF_HEIGHT = 12   # ±12 = 24 px centred on the bar (y 201–225)
# Matched to Plexamp: its seek-bar outline is linear in dB (≈1.05 px/dB, 0 px
# ≈15 dB under the track's peak) over Plex's subsample points, which are plain
# dB means. Fitting our columns to a Plexamp screenshot (Дельфин – Имя, 204 px
# wide) gave 0.96 px RMS with mean pooling + 14 dB, vs 4.6 px for max + 30 dB.
WAVE_WINDOW_DB = 14.0
WAVE_POOL = "mean"           # "mean" (Plexamp look) or "max" (keeps short transients)

WAVE_MAGIC = b"NTWV"
WAVE_VERSION = 1
_HEADER = struct.Struct("<4sBHBI")  # magic, version, bars, half_height, duration_ms

FETCH_CONCURRENCY = 4        # parallel per-track Plex requests — don't hammer the server
_CENTI_DB_NONE = -32768      # int16 sentinel for a non-finite level

SETTING_AFTER_IMPORT = "waveforms_after_import"


# ── pure processing ──────────────────────────────────────────────────────────

def make_waveform(levels: list[float], bars: int = WAVE_BARS,
                  half_height: int = WAVE_HALF_HEIGHT,
                  window_db: float = WAVE_WINDOW_DB,
                  pool: str = WAVE_POOL) -> bytes:
    """Reduce a loudness curve (dB) to ``bars`` uint8 bar heights in 1..half_height.

    Pool each bar's samples (mean in dB like Plex's own subsampling, or max so
    short transients survive) → per-track dB window [top − window_db, top] →
    3-tap [¼ ½ ¼] smoothing → quantize. Non-finite levels count as silence.
    Shorter-than-``bars`` input repeats the nearest sample.
    """
    if bars < 1 or not 1 <= half_height <= 255 or window_db <= 0 or pool not in ("mean", "max"):
        raise ValueError("bars ≥ 1, half_height in 1..255, window_db > 0, pool mean|max required")
    vals = [float(x) for x in levels]
    finite = [v for v in vals if math.isfinite(v)]
    if not finite:
        return bytes([1] * bars)
    floor = min(finite)
    vals = [v if math.isfinite(v) else floor for v in vals]

    n = len(vals)
    if n >= bars:
        chunks = [vals[i * n // bars:(i + 1) * n // bars] for i in range(bars)]
        pooled = [max(c) if pool == "max" else sum(c) / len(c) for c in chunks]
    else:
        pooled = [vals[min(n - 1, int((i + 0.5) * n / bars))] for i in range(bars)]

    top = max(pooled)
    bottom = top - window_db
    norm = [min(1.0, max(0.0, (v - bottom) / window_db)) for v in pooled]

    padded = [norm[0], *norm, norm[-1]]
    smooth = [0.25 * padded[i] + 0.5 * padded[i + 1] + 0.25 * padded[i + 2]
              for i in range(bars)]

    return bytes(1 + round(s * (half_height - 1)) for s in smooth)


def encode_wave(bars: bytes, half_height: int, duration_ms: int) -> bytes:
    return _HEADER.pack(WAVE_MAGIC, WAVE_VERSION, len(bars), half_height,
                        max(0, min(int(duration_ms or 0), 0xFFFFFFFF))) + bars


def parse_wave(data: bytes) -> dict:
    """Inverse of encode_wave. Raises ValueError on a malformed file."""
    if len(data) < _HEADER.size:
        raise ValueError("short .wave header")
    magic, version, bars, half_height, duration_ms = _HEADER.unpack_from(data, 0)
    if magic != WAVE_MAGIC or version != WAVE_VERSION:
        raise ValueError(f"not a v{WAVE_VERSION} .wave file")
    payload = data[_HEADER.size:]
    if len(payload) != bars:
        raise ValueError(f"expected {bars} bars, got {len(payload)}")
    return {"version": version, "bars": list(payload), "half_height": half_height,
            "duration_ms": duration_ms}


def encode_levels(levels: list[float]) -> bytes:
    """Raw levels → gzip'd int16 LE centi-dB (lossless to 0.01 dB)."""
    a = array.array("h", (
        max(-32767, min(32767, round(v * 100))) if math.isfinite(v) else _CENTI_DB_NONE
        for v in (float(x) for x in levels)
    ))
    if sys.byteorder == "big":
        a.byteswap()
    return gzip.compress(a.tobytes(), mtime=0)


def decode_levels(data: bytes) -> list[float]:
    a = array.array("h")
    a.frombytes(gzip.decompress(data))
    if sys.byteorder == "big":
        a.byteswap()
    return [v / 100 if v != _CENTI_DB_NONE else float("-inf") for v in a]


def current_params() -> str:
    return json.dumps({"bars": WAVE_BARS, "half_height": WAVE_HALF_HEIGHT,
                       "window_db": WAVE_WINDOW_DB, "pool": WAVE_POOL,
                       "version": WAVE_VERSION},
                      sort_keys=True)


# ── file store ───────────────────────────────────────────────────────────────

def _paths_for(track_key: str) -> tuple[Path, Path]:
    h = hashlib.sha1(track_key.encode()).hexdigest()
    base = WAVEFORM_DIR / h[:2] / h
    return base.with_suffix(".wave"), base.with_suffix(".levels.gz")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique tmp name: duplicate Plex items sharing a track key may write concurrently
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ── Plex API ─────────────────────────────────────────────────────────────────
# Verified against PMS 1.43.6 (2026-12-15):
# - The section listing (/library/sections/{id}/all?type=10) omits Part.Stream
#   unless asked with includeElements=Stream (includeStreams=1 does nothing);
#   iter_all_tracks(include_streams=True) does that, so the audio stream id
#   comes with the page. /library/metadata/{key} is only a fallback.
# - GET /library/streams/{id}/levels (Accept: application/json) returns
#   {"MediaContainer": {"size": 2977, "totalSamples": "2977",
#                       "Level": [{"v": -23.6}, ...]}}
#   — floats in dB, clamped by Plex at about -40 (silence reads -39.9). Without
#   `subsample` it returns every native point (10/s: 2977 for a 297.7 s
#   track); subsample above that count is capped to it, below it Plex averages
#   (Plexamp asks subsample=128). We omit it and reduce ourselves.
# - An unknown stream answers 404 (HTML body). A track Plex hasn't analysed
#   has no `loudness` on its audio stream; levels for it come back 404 or
#   empty — both recorded as status 'missing', not errors.
# TODO: tracks Plex never analysed could fall back to a local ffmpeg `ebur128`
#       pass over the matched source file.

async def _fetch_stream_id(rating_key: str) -> str | None:
    data = await plex_svc._server(f"/library/metadata/{rating_key}")
    items = data.get("MediaContainer", {}).get("Metadata") or []
    stream = plex_svc._audio_stream(items[0].get("Media") or []) if items else None
    return str(stream["id"]) if stream else None


async def _fetch_levels(stream_id: str) -> list[float]:
    try:
        data = await plex_svc._server(f"/library/streams/{stream_id}/levels")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return []
        raise
    levels = (data or {}).get("MediaContainer", {}).get("Level") or []
    out = []
    for lv in levels:
        v = lv.get("v") if isinstance(lv, dict) else lv
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            out.append(float("-inf"))
    return out


# ── build task ───────────────────────────────────────────────────────────────

_status: dict = {"status": "idle", "processed": 0, "total": 0, "ok": 0,
                 "unchanged": 0, "missing": 0, "errors": 0, "removed": 0,
                 "error": None, "started_at": None, "finished_at": None}
_task: asyncio.Task | None = None


def waveform_status() -> dict:
    return dict(_status)


def start_waveform_build() -> bool:
    global _task
    if _task and not _task.done():
        return False
    _status.update(status="running", processed=0, total=0, ok=0, unchanged=0,
                   missing=0, errors=0, removed=0, error=None,
                   started_at=int(time.time()), finished_at=None)
    _task = asyncio.create_task(_run_build())
    return True


async def build_after_import_enabled() -> bool:
    return (await plex_svc._get_setting(SETTING_AFTER_IMPORT)) == "true"


async def _load_rows() -> dict[str, dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM waveforms") as cur:
            return {r["rating_key"]: dict(r) for r in await cur.fetchall()}


async def _process(t: dict, row: dict | None, params: str) -> dict:
    """Return the new waveforms row for one Plex track (never raises)."""
    rk = t["rating_key"]
    track_key = t.get("source_key") or plex_svc._keys_for(t)[0]
    duration_ms = t.get("duration_ms") or 0
    updated_at = t.get("updated_at")
    now = int(time.time())
    wave_path, levels_path = _paths_for(track_key)
    base = {"rating_key": rk, "track_key": track_key, "duration_ms": duration_ms,
            "plex_updated_at": updated_at, "updated_at": now, "params": params,
            "error": None, "wave_path": None, "levels_path": None,
            "stream_id": row.get("stream_id") if row else None,
            "sample_count": row.get("sample_count") if row else None}

    try:
        if row and row["status"] == "ok" and row["plex_updated_at"] == updated_at:
            old_levels = Path(row["levels_path"]) if row["levels_path"] else None
            if (row["params"] == params and row["track_key"] == track_key
                    and Path(row["wave_path"] or "").exists()):
                return {**row, "_outcome": "unchanged"}
            if old_levels and old_levels.exists():
                # Params or key changed — re-reduce locally, no Plex call
                levels = decode_levels(await asyncio.to_thread(old_levels.read_bytes))
                await _write_files(wave_path, levels_path, levels, duration_ms,
                                   write_levels=old_levels != levels_path)
                return {**base, "status": "ok", "wave_path": str(wave_path),
                        "levels_path": str(levels_path), "_outcome": "ok"}

        stream_id = t.get("audio_stream_id") or await _fetch_stream_id(rk)
        if not stream_id:
            return {**base, "status": "missing", "error": "no audio stream", "_outcome": "missing"}
        if t.get("has_loudness") is False:
            # Not analysed yet (levels would 404) — skip the request, retry next run
            base["stream_id"] = stream_id
            return {**base, "status": "missing", "_outcome": "missing"}
        levels = await _fetch_levels(stream_id)
        base.update(stream_id=stream_id, sample_count=len(levels))
        if not levels:
            return {**base, "status": "missing", "_outcome": "missing"}
        await _write_files(wave_path, levels_path, levels, duration_ms)
        return {**base, "status": "ok", "wave_path": str(wave_path),
                "levels_path": str(levels_path), "_outcome": "ok"}
    except Exception as exc:  # one bad track must not stop the build
        log.warning("waveform: %s (%s) failed: %s", rk, t.get("title"), exc)
        if row and row["status"] == "ok":
            # Keep the previous waveform; its stale updatedAt makes the next run retry
            return {**row, "error": str(exc)[:500], "_outcome": "error"}
        return {**base, "status": "error", "error": str(exc)[:500], "_outcome": "error"}


async def _write_files(wave_path: Path, levels_path: Path, levels: list[float],
                       duration_ms: int, write_levels: bool = True) -> None:
    # Pass the module constants explicitly: default args are bound at def time.
    bars = make_waveform(levels, WAVE_BARS, WAVE_HALF_HEIGHT, WAVE_WINDOW_DB, WAVE_POOL)
    wave = encode_wave(bars, WAVE_HALF_HEIGHT, duration_ms)

    def _write():
        _atomic_write(wave_path, wave)
        if write_levels:
            _atomic_write(levels_path, encode_levels(levels))
    await asyncio.to_thread(_write)


_COLS = ("rating_key", "track_key", "stream_id", "duration_ms", "sample_count", "status",
         "error", "wave_path", "levels_path", "params", "plex_updated_at", "updated_at")


async def _save_rows(rows: list[dict]) -> None:
    if not rows:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executemany(
            f"INSERT OR REPLACE INTO waveforms ({','.join(_COLS)}) "
            f"VALUES ({','.join('?' * len(_COLS))})",
            [tuple(r.get(c) for c in _COLS) for r in rows],
        )
        await db.commit()


async def _unlink_unreferenced(paths: set[str]) -> None:
    """Delete files no remaining waveforms row points at."""
    if not paths:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT wave_path, levels_path FROM waveforms WHERE status='ok'"
        ) as cur:
            live = {p for row in await cur.fetchall() for p in row if p}

    def _rm():
        for p in paths - live:
            try:
                Path(p).unlink(missing_ok=True)
            except OSError as exc:
                log.warning("waveform: failed to delete %s: %s", p, exc)
    await asyncio.to_thread(_rm)


_COUNTER = {"ok": "ok", "unchanged": "ok", "missing": "missing", "error": "errors"}


async def _run_build() -> None:
    try:
        params = current_params()
        rows = await _load_rows()
        seen: set[str] = set()
        orphaned: set[str] = set()
        source_index = await plex_svc.load_source_index()
        sem = asyncio.Semaphore(FETCH_CONCURRENCY)
        t0 = time.monotonic()

        async def _one(t):
            async with sem:
                return await _process(t, rows.get(t["rating_key"]), params)

        _status["total"] = await plex_svc.count_all_tracks()
        async for page, _ in plex_svc.iter_all_tracks(include_streams=True):
            await plex_svc.match_to_sources(page, index=source_index)
            page = [t for t in page if t.get("rating_key") and t["rating_key"] not in seen]
            seen.update(t["rating_key"] for t in page)
            results = []
            # Chunks keep the status counters moving during a 1000-track page.
            for i in range(0, len(page), 50):
                chunk = await asyncio.gather(*[_one(t) for t in page[i:i + 50]])
                for new in chunk:
                    outcome = new.pop("_outcome")
                    if outcome == "unchanged":
                        _status["unchanged"] += 1
                    _status[_COUNTER[outcome]] += 1
                    old = rows.get(new["rating_key"])
                    if old:
                        orphaned.update(p for p in (old["wave_path"], old["levels_path"])
                                        if p and p not in (new["wave_path"], new["levels_path"]))
                    results.append(new)
                _status["processed"] += len(chunk)
            await _save_rows(results)

        # Full run finished — drop rating keys Plex no longer has.
        gone = [rk for rk in rows if rk not in seen]
        if gone and seen:
            async with aiosqlite.connect(DB_PATH) as db:
                for i in range(0, len(gone), 500):
                    chunk = gone[i:i + 500]
                    await db.execute(
                        f"DELETE FROM waveforms WHERE rating_key IN ({','.join('?' * len(chunk))})",
                        chunk,
                    )
                await db.commit()
            for rk in gone:
                orphaned.update(p for p in (rows[rk]["wave_path"], rows[rk]["levels_path"]) if p)
            _status["removed"] = len(gone)
        elif gone:
            log.warning("waveform: Plex returned no tracks — skipping cleanup of %d rows", len(gone))
        await _unlink_unreferenced(orphaned)

        elapsed = time.monotonic() - t0
        fetched = _status["processed"] - _status["unchanged"]
        _status.update(status="done", finished_at=int(time.time()))
        log.info("waveform build done in %.0fs: %d tracks, %d ok (%d unchanged), %d missing, "
                 "%d errors, %d removed — %.0f ms/track fetched",
                 elapsed, _status["processed"], _status["ok"], _status["unchanged"],
                 _status["missing"], _status["errors"], _status["removed"],
                 1000 * elapsed / fetched if fetched else 0)
    except Exception as exc:
        log.exception("waveform build failed")
        _status.update(status="error", error=str(exc), finished_at=int(time.time()))


# ── lookup ───────────────────────────────────────────────────────────────────

async def get_waveform(track_key: str) -> bytes | None:
    """Return the .wave bytes for a nasTune track key, or None."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT wave_path FROM waveforms WHERE track_key=? AND status='ok' "
            "ORDER BY updated_at DESC LIMIT 1",
            (track_key,),
        ) as cur:
            row = await cur.fetchone()
    if not row or not row[0]:
        return None
    p = Path(row[0])
    try:
        return await asyncio.to_thread(p.read_bytes)
    except OSError:
        return None


async def get_waveforms(track_keys: list[str]) -> dict[str, bytes]:
    """Batch form of get_waveform: {track_key: .wave bytes} for the keys that have one."""
    keys = list(dict.fromkeys(k for k in track_keys if k))
    paths: dict[str, str] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            async with db.execute(
                f"SELECT track_key, wave_path FROM waveforms WHERE status='ok' "
                f"AND track_key IN ({','.join('?' * len(chunk))}) ORDER BY updated_at",
                chunk,
            ) as cur:
                for k, p in await cur.fetchall():
                    if p:
                        paths[k] = p      # newest row wins (ordered ascending)

    def _read():
        out = {}
        for k, p in paths.items():
            try:
                out[k] = Path(p).read_bytes()
            except OSError:
                pass
        return out
    return await asyncio.to_thread(_read)


async def disk_usage() -> dict:
    """Byte totals per file type (for the status payload / integration report)."""
    def _walk():
        wave = levels = n = 0
        if WAVEFORM_DIR.exists():
            for f in WAVEFORM_DIR.rglob("*"):
                if f.name.endswith(".wave"):
                    wave += f.stat().st_size
                    n += 1
                elif f.name.endswith(".levels.gz"):
                    levels += f.stat().st_size
        return {"files": n, "wave_bytes": wave, "levels_bytes": levels}
    return await asyncio.to_thread(_walk)


# ── gpod-utils waveform generation (the iPod's WaveformDB, gpod-utils ≥ 1.7.0) ─
# gpod-utils makes the iPod's waveforms itself from the audio (gpod-cp -G while
# copying, gpod-verify -M <mount> -G for tracks already there), with a C port of
# make_waveform: fed Plex's levels it reproduces these .wave files byte for
# byte, and from the audio 99 % of bars match (rest ±1 px). On the iPod they're
# stored as NTWV v1 records in iPod_Control/Waveforms/WaveformDB + Wn.wvd, keyed
# by track dbid (not per-track files); `gpod-verify -M <mount> -w` lists them. nasTune only opts
# an iPod in (ipod_device_settings.waveforms) and passes the flags; the Plex
# build above feeds nasTune's own track-list column.

_SUMMARY_RE = re.compile(r"^waveforms: (\d+) written, (\d+) unchanged, (\d+) skipped, (\d+) deleted")
_supports_cache: dict[str, bool] = {}
_GENERATE_FLAG = b"--waveforms-generate"   # not "--waveforms": the removed -W manifest option shared that prefix


async def gpod_supports_waveforms(tool: str) -> bool:
    """True when `tool --help` lists --waveforms-generate (gpod-utils that makes waveforms)."""
    path = shutil.which(tool)
    if not path:
        return False
    try:
        cache_key = f"{path}:{os.stat(path).st_mtime_ns}"
    except OSError:
        return False
    if cache_key not in _supports_cache:
        try:
            proc = await asyncio.create_subprocess_exec(
                tool, "--help", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
            _supports_cache[cache_key] = _GENERATE_FLAG in out
        except (OSError, asyncio.TimeoutError):
            _supports_cache[cache_key] = False
    return _supports_cache[cache_key]


def parse_summary(line: str) -> dict | None:
    """`waveforms: W written, U unchanged, S skipped, D deleted` → counts dict."""
    m = _SUMMARY_RE.match(line.strip())
    if not m:
        return None
    return dict(zip(("written", "unchanged", "skipped", "deleted"), map(int, m.groups())))
