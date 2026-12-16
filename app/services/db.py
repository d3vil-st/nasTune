import logging
import os
from pathlib import Path

import aiosqlite

log = logging.getLogger(__name__)

DB_PATH = Path(os.environ.get("DB_PATH", "/data/nastune.db"))

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS walkman_devices (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    serial           TEXT    NOT NULL,
    storage_type     TEXT    NOT NULL,
    model            TEXT,
    marketing_name   TEXT,
    vendor           TEXT,
    firmware         TEXT,
    music_path       TEXT    NOT NULL DEFAULT 'MUSIC',
    scan_status      TEXT    NOT NULL DEFAULT 'idle',
    scan_processed   INTEGER NOT NULL DEFAULT 0,
    scan_total       INTEGER NOT NULL DEFAULT 0,
    scan_current_file TEXT,
    scan_error       TEXT,
    last_scanned_at  INTEGER,
    track_count      INTEGER NOT NULL DEFAULT 0,
    UNIQUE(serial, storage_type)
);

CREATE TABLE IF NOT EXISTS walkman_tracks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id       INTEGER NOT NULL REFERENCES walkman_devices(id) ON DELETE CASCADE,
    path            TEXT    NOT NULL,
    title           TEXT,
    artist          TEXT,
    albumartist     TEXT,
    album           TEXT,
    disc_nr         INTEGER,
    track_nr        INTEGER,
    duration_ms     INTEGER,
    bitrate         INTEGER,
    samplerate      INTEGER,
    bits_per_sample INTEGER,
    year            INTEGER,
    genre           TEXT,
    composer        TEXT,
    size            INTEGER,
    filetype        TEXT,
    has_artwork     INTEGER NOT NULL DEFAULT 0,
    mediatype       TEXT    NOT NULL DEFAULT 'music',
    scanned_at      INTEGER NOT NULL,
    UNIQUE(device_id, path)
);

CREATE INDEX IF NOT EXISTS idx_wt_device  ON walkman_tracks(device_id);
CREATE INDEX IF NOT EXISTS idx_wt_artist  ON walkman_tracks(device_id, albumartist, artist);

CREATE TABLE IF NOT EXISTS sources (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    type             TEXT    NOT NULL DEFAULT 'folder',
    name             TEXT    NOT NULL,
    path             TEXT    NOT NULL,
    added_at         INTEGER NOT NULL,
    last_scanned_at  INTEGER,
    scan_status      TEXT    NOT NULL DEFAULT 'pending',
    scan_error       TEXT,
    track_count      INTEGER NOT NULL DEFAULT 0,
    scan_processed   INTEGER NOT NULL DEFAULT 0,
    scan_total       INTEGER NOT NULL DEFAULT 0,
    scan_current_file TEXT
);

CREATE TABLE IF NOT EXISTS source_tracks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id   INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    path        TEXT    NOT NULL,
    artist      TEXT,
    albumartist TEXT,
    album       TEXT,
    title       TEXT,
    disc_nr     INTEGER,
    track_nr    INTEGER,
    duration_ms INTEGER,
    bitrate     INTEGER,
    samplerate  INTEGER,
    year        INTEGER,
    size            INTEGER,
    file_mtime      INTEGER,
    codec           TEXT,
    bits_per_sample INTEGER,
    scanned_at      INTEGER NOT NULL,
    UNIQUE(source_id, path)
);

CREATE INDEX IF NOT EXISTS idx_st_source   ON source_tracks(source_id);
CREATE INDEX IF NOT EXISTS idx_st_artist   ON source_tracks(source_id, albumartist, artist);

CREATE TABLE IF NOT EXISTS ipod_track_ratings (
    track_key   TEXT PRIMARY KEY,
    rating      INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ipod_track_playcounts (
    track_key   TEXT PRIMARY KEY,
    playcount   INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ipod_devices (
    id           INTEGER PRIMARY KEY,
    uuid         TEXT UNIQUE NOT NULL,
    model        TEXT,
    ipod_name    TEXT,
    capacity     INTEGER,
    first_seen   INTEGER NOT NULL DEFAULT (unixepoch()),
    last_seen    INTEGER NOT NULL DEFAULT (unixepoch()),
    library_json TEXT
);

CREATE TABLE IF NOT EXISTS ipod_device_settings (
    device_id  INTEGER PRIMARY KEY REFERENCES ipod_devices(id) ON DELETE CASCADE,
    force_aac  INTEGER,
    auto_sync  INTEGER NOT NULL DEFAULT 0,
    native_flac INTEGER,
    waveforms  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ipod_sync_rules (
    id          INTEGER PRIMARY KEY,
    device_id   INTEGER NOT NULL REFERENCES ipod_devices(id) ON DELETE CASCADE,
    media_type  TEXT NOT NULL DEFAULT 'music',
    enabled     INTEGER NOT NULL DEFAULT 0,
    source_id   INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    UNIQUE(device_id, media_type)
);

CREATE TABLE IF NOT EXISTS walkman_device_settings (
    device_id  INTEGER PRIMARY KEY REFERENCES walkman_devices(id) ON DELETE CASCADE,
    force_aac  INTEGER
);

CREATE TABLE IF NOT EXISTS walkman_sync_rules (
    id          INTEGER PRIMARY KEY,
    device_id   INTEGER NOT NULL REFERENCES walkman_devices(id) ON DELETE CASCADE,
    media_type  TEXT NOT NULL DEFAULT 'music',
    enabled     INTEGER NOT NULL DEFAULT 0,
    source_id   INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    UNIQUE(device_id, media_type)
);

CREATE TABLE IF NOT EXISTS artwork_cache (
    id           INTEGER PRIMARY KEY,
    artist_key   TEXT NOT NULL,
    album_key    TEXT NOT NULL,
    path         TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    UNIQUE(artist_key, album_key)
);

CREATE INDEX IF NOT EXISTS idx_artwork_keys ON artwork_cache(artist_key, album_key);

CREATE TABLE IF NOT EXISTS artwork_refs (
    artwork_id   INTEGER NOT NULL REFERENCES artwork_cache(id) ON DELETE CASCADE,
    owner_type   TEXT NOT NULL,
    owner_id     TEXT NOT NULL,
    PRIMARY KEY (artwork_id, owner_type, owner_id)
);

CREATE INDEX IF NOT EXISTS idx_artwork_refs ON artwork_refs(owner_type, owner_id);

CREATE TABLE IF NOT EXISTS plex_sessions (
    token        TEXT PRIMARY KEY,
    plex_user_id INTEGER NOT NULL,
    username     TEXT,
    thumb        TEXT,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS plex_users (
    plex_user_id  INTEGER PRIMARY KEY,
    username      TEXT,
    email         TEXT,
    thumb         TEXT,
    role          TEXT    NOT NULL DEFAULT 'user',
    enabled       INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    last_login_at INTEGER
);

CREATE TABLE IF NOT EXISTS plex_tracks (
    rating_key  TEXT PRIMARY KEY,
    track_key   TEXT NOT NULL,
    title       TEXT,
    artist      TEXT,
    album       TEXT,
    updated_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plex_tracks_key ON plex_tracks(track_key);

CREATE TABLE IF NOT EXISTS smart_playlists (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    match_all  INTEGER NOT NULL DEFAULT 1,
    limit_n    INTEGER,
    limit_unit TEXT NOT NULL DEFAULT 'items',
    limit_by   TEXT NOT NULL DEFAULT 'random',
    live       INTEGER NOT NULL DEFAULT 0,
    rules      TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS waveforms (
    rating_key      TEXT PRIMARY KEY,
    track_key       TEXT,
    stream_id       TEXT,
    duration_ms     INTEGER,
    sample_count    INTEGER,
    status          TEXT NOT NULL,          -- ok | missing | error
    error           TEXT,
    wave_path       TEXT,
    levels_path     TEXT,
    params          TEXT,                   -- json: bars / half_height / window_db / version
    plex_updated_at INTEGER,
    updated_at      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_waveforms_key ON waveforms(track_key);

CREATE TABLE IF NOT EXISTS sync_failures (
    path       TEXT PRIMARY KEY,
    file_mtime REAL NOT NULL,
    size       INTEGER NOT NULL,
    reason     TEXT,
    failed_at  INTEGER NOT NULL
);
"""


async def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(_SCHEMA)
        # Migrate existing databases that lack the progress columns
        async with db.execute("PRAGMA table_info(sources)") as cur:
            existing_cols = {row[1] for row in await cur.fetchall()}
        async with db.execute("PRAGMA table_info(source_tracks)") as cur:
            st_cols = {row[1] for row in await cur.fetchall()}
        for col, ddl in [
            ("codec",           "ALTER TABLE source_tracks ADD COLUMN codec           TEXT"),
            ("bits_per_sample", "ALTER TABLE source_tracks ADD COLUMN bits_per_sample INTEGER"),
            ("disc_nr",         "ALTER TABLE source_tracks ADD COLUMN disc_nr         INTEGER"),
            ("pub_date",        "ALTER TABLE source_tracks ADD COLUMN pub_date        TEXT"),
        ]:
            if col not in st_cols:
                await db.execute(ddl)

        for col, ddl in [
            ("scan_processed",    "ALTER TABLE sources ADD COLUMN scan_processed    INTEGER NOT NULL DEFAULT 0"),
            ("scan_total",        "ALTER TABLE sources ADD COLUMN scan_total        INTEGER NOT NULL DEFAULT 0"),
            ("scan_current_file", "ALTER TABLE sources ADD COLUMN scan_current_file TEXT"),
        ]:
            if col not in existing_cols:
                await db.execute(ddl)

        async with db.execute("PRAGMA table_info(walkman_tracks)") as cur:
            wt_cols = {row[1] for row in await cur.fetchall()}
        if "has_artwork" not in wt_cols:
            await db.execute("ALTER TABLE walkman_tracks ADD COLUMN has_artwork INTEGER NOT NULL DEFAULT 0")
        if "mediatype" not in wt_cols:
            await db.execute("ALTER TABLE walkman_tracks ADD COLUMN mediatype TEXT NOT NULL DEFAULT 'music'")

        async with db.execute("PRAGMA table_info(ipod_devices)") as cur:
            ipod_cols = {row[1] for row in await cur.fetchall()}
        if "ipod_name" not in ipod_cols:
            await db.execute("ALTER TABLE ipod_devices ADD COLUMN ipod_name TEXT")

        async with db.execute("PRAGMA table_info(ipod_device_settings)") as cur:
            ids_cols = {row[1] for row in await cur.fetchall()}
        if "auto_sync" not in ids_cols:
            await db.execute("ALTER TABLE ipod_device_settings ADD COLUMN auto_sync INTEGER NOT NULL DEFAULT 0")
        if "native_flac" not in ids_cols:
            await db.execute("ALTER TABLE ipod_device_settings ADD COLUMN native_flac INTEGER")
        if "waveforms" not in ids_cols:
            await db.execute("ALTER TABLE ipod_device_settings ADD COLUMN waveforms INTEGER NOT NULL DEFAULT 0")

        # Rename legacy type='folder' to 'music' for all existing sources
        await db.execute("UPDATE sources SET type='music' WHERE type='folder'")

        await db.commit()
        await _migrate_track_keys_v2(db)


async def _migrate_track_keys_v2(db: aiosqlite.Connection) -> None:
    """Re-key stored data after norm_str's v2 change (non-Latin fallback lowercased).

    v1 kept the raw text's case/spaces where JS lowercased it, so for Cyrillic,
    CJK and symbol-only names the browser's keys never matched these rows.
    Ratings/playcounts merge MAX-wins on collision (as every writer does),
    artwork and waveform files are renamed to the sha1 of their new key.
    Runs once; guarded by settings.track_key_version.
    """
    from app.services.track_key import (TRACK_KEY_VERSION, migrate_component_v2,
                                         migrate_key_v2)
    async with db.execute("SELECT value FROM settings WHERE key='track_key_version'") as cur:
        row = await cur.fetchone()
    if row and int(row[0]) >= TRACK_KEY_VERSION:
        return

    counts = {}
    for table, col in (("ipod_track_ratings", "rating"), ("ipod_track_playcounts", "playcount")):
        async with db.execute(f"SELECT track_key, {col}, updated_at FROM {table}") as cur:
            rows = [(k, v, ts, migrate_key_v2(k)) for k, v, ts in await cur.fetchall()]
        changed = [(new, v, ts, old) for old, v, ts, new in rows if new != old]
        for new, v, ts, old in changed:
            await db.execute(f"DELETE FROM {table} WHERE track_key=?", (old,))
            await db.execute(
                f"""INSERT INTO {table}(track_key, {col}, updated_at) VALUES(?,?,?)
                    ON CONFLICT(track_key) DO UPDATE SET
                      {col} = MAX({col}, excluded.{col}),
                      updated_at = MAX(updated_at, excluded.updated_at)""",
                (new, v, ts),
            )
        counts[table] = len(changed)

    async with db.execute("SELECT rating_key, track_key FROM plex_tracks") as cur:
        changed = [(migrate_key_v2(k), rk) for rk, k in await cur.fetchall() if migrate_key_v2(k) != k]
    await db.executemany("UPDATE plex_tracks SET track_key=? WHERE rating_key=?", changed)
    counts["plex_tracks"] = len(changed)

    counts["artwork_cache"] = await _migrate_artwork_v2(db, migrate_component_v2)
    counts["waveforms"] = await _migrate_waveforms_v2(db, migrate_key_v2)

    await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('track_key_version', ?)",
                     (str(TRACK_KEY_VERSION),))
    await db.commit()
    if any(counts.values()):
        log.info("track keys migrated to v%d: %s", TRACK_KEY_VERSION, counts)


def _move(src: str, dst: Path) -> None:
    """Rename a cache file to its new key's name; drop it if the target exists."""
    s = Path(src)
    if s == dst or not s.exists():
        return
    if dst.exists():
        s.unlink(missing_ok=True)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(s, dst)


async def _migrate_artwork_v2(db: aiosqlite.Connection, mig) -> int:
    from app.services.artwork_cache import _out_path
    async with db.execute("SELECT id, artist_key, album_key, path FROM artwork_cache") as cur:
        rows = await cur.fetchall()
    n = 0
    for aid, ak, lk, path in rows:
        nak, nlk = mig(ak), mig(lk)
        if (nak, nlk) == (ak, lk):
            continue
        n += 1
        async with db.execute("SELECT id FROM artwork_cache WHERE artist_key=? AND album_key=?",
                              (nak, nlk)) as cur:
            existing = await cur.fetchone()
        if existing:  # two v1 spellings collapse to one: keep the existing entry
            await db.execute("""INSERT OR IGNORE INTO artwork_refs (artwork_id, owner_type, owner_id)
                                SELECT ?, owner_type, owner_id FROM artwork_refs WHERE artwork_id=?""",
                             (existing[0], aid))
            await db.execute("DELETE FROM artwork_refs WHERE artwork_id=?", (aid,))
            await db.execute("DELETE FROM artwork_cache WHERE id=?", (aid,))
            Path(path).unlink(missing_ok=True)
            continue
        dst = _out_path(nak, nlk)
        _move(path, dst)
        await db.execute("UPDATE artwork_cache SET artist_key=?, album_key=?, path=? WHERE id=?",
                         (nak, nlk, str(dst), aid))
    return n


async def _migrate_waveforms_v2(db: aiosqlite.Connection, mig) -> int:
    from app.services.waveforms import _paths_for
    async with db.execute("SELECT rating_key, track_key, wave_path, levels_path FROM waveforms") as cur:
        rows = await cur.fetchall()
    n = 0
    for rk, key, wave, levels in rows:
        new = mig(key or "")
        if not key or new == key:
            continue
        n += 1
        nwave, nlevels = _paths_for(new)
        if wave:
            _move(wave, nwave)
        if levels:
            _move(levels, nlevels)
        await db.execute(
            "UPDATE waveforms SET track_key=?, wave_path=?, levels_path=? WHERE rating_key=?",
            (new, str(nwave) if wave else None, str(nlevels) if levels else None, rk),
        )
    return n
