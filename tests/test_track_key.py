"""norm_str / track_key v2 and the v1 → v2 stored-key migration.

Run: python -m unittest discover -s tests
"""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_TMP.name) / "nastune.db"))

from app.services import db as db_mod                    # noqa: E402
from app.services import waveforms as wf                 # noqa: E402
from app.services.artwork_cache import _out_path         # noqa: E402
from app.services.track_key import (migrate_key_v2, norm_str,  # noqa: E402
                                    track_key)

# Expected values are what JS _normStr / _trackKey (utils.js) return — the two
# implementations must agree exactly.
NORM_CASES = {
    "Joy Division": "joy division",
    "  Björk  ": "bjork",
    "Sigur Rós": "sigur ros",
    "AC/DC": "ac dc",
    "Guns N’ Roses": "guns n roses",
    "Jay‐Z": "jay z",                        # U+2010 hyphen
    "Дельфин": "дельфин",                     # non-Latin → lowercased raw fallback
    "  ДДТ ": "ддт",
    "布袋寅泰": "布袋寅泰",
    "#####": "#####",
    "Ёлка": "ёлка",                          # NFD of Ё is Е+U+0308, but raw fallback keeps it composed
    "": "",
    None: "",
}


class NormStrTests(unittest.TestCase):
    def test_matches_js_rule(self):
        for raw, want in NORM_CASES.items():
            self.assertEqual(norm_str(raw), want, repr(raw))

    def test_case_and_space_insensitive_for_non_latin(self):
        self.assertEqual(track_key("Дельфин", "Звезда", 5, 1, "Имя"),
                         track_key(" ДЕЛЬФИН", "звезда ", 5, None, "имя"))
        self.assertEqual(track_key("Дельфин", "Звезда", 5, 1, "Имя"), "дельфин|||звезда|||5")


class MigrateKeyTests(unittest.TestCase):
    def test_v1_keys_become_v2_keys(self):
        cases = [
            # (v1 key as stored, inputs that produced it)
            ("Дельфин|||Звезда|||5", ("Дельфин", "Звезда", 5, 1, "Имя")),
            ("#####|||В этой жизни|||10", ("#####", "В этой жизни", 10, 1, "x")),
            ("布袋寅泰||||||07 battle without honor", ("布袋寅泰", "", None, None, "07. Battle Without Honor")),
            ("ддт|||Альбом|||2. Песня ", ("ДДТ", "Альбом", 3, 2, " Песня ")),
            ("joy division|||closer|||2.isolation", ("Joy Division", "Closer", 3, 2, "Isolation")),
        ]
        for v1, args in cases:
            self.assertEqual(migrate_key_v2(v1), track_key(*args), v1)

    def test_ascii_keys_unchanged(self):
        for k in ("joy division|||closer|||1", "a|||b|||2.title", "x|||y|||title words"):
            self.assertEqual(migrate_key_v2(k), k)

    def test_unsplittable_key_left_alone(self):
        self.assertEqual(migrate_key_v2("A|||B|||C|||D"), "A|||B|||C|||D")


class StoredKeyMigrationTests(unittest.TestCase):
    def test_init_db_migrates_once(self):
        path = Path(_TMP.name) / "migrate.db"
        orig = db_mod.DB_PATH
        db_mod.DB_PATH = path
        try:
            asyncio.run(db_mod.init_db())
            v1, v1b, ascii_key = "Дельфин|||Звезда|||5", "ДЕЛЬФИН|||Звезда|||5", "a|||b|||1"
            v2 = "дельфин|||звезда|||5"
            old_art = _out_path("Дельфин", "Звезда")
            old_art.parent.mkdir(parents=True, exist_ok=True)
            old_art.write_bytes(b"jpg")
            old_wave, old_lv = wf._paths_for(v1)
            old_wave.parent.mkdir(parents=True, exist_ok=True)
            old_wave.write_bytes(b"wave")
            old_lv.write_bytes(b"lv")
            with sqlite3.connect(path) as c:
                c.execute("DELETE FROM settings WHERE key='track_key_version'")  # pretend v1 DB
                c.executemany("INSERT INTO ipod_track_ratings VALUES(?,?,?)",
                              [(v1, 2, 10), (v1b, 4, 20), (ascii_key, 3, 30)])
                c.executemany("INSERT INTO ipod_track_playcounts VALUES(?,?,?)", [(v1, 7, 10)])
                c.execute("INSERT INTO plex_tracks(rating_key, track_key, updated_at) VALUES('9', ?, 0)", (v1,))
                c.execute("INSERT INTO artwork_cache(artist_key, album_key, path, content_hash) "
                          "VALUES('Дельфин','Звезда',?, 'h')", (str(old_art),))
                c.execute("INSERT INTO artwork_refs VALUES(1, 'source', '7')")
                c.execute("INSERT INTO waveforms(rating_key, track_key, status, wave_path, levels_path, updated_at) "
                          "VALUES('9', ?, 'ok', ?, ?, 0)", (v1, str(old_wave), str(old_lv)))

            asyncio.run(db_mod.init_db())

            with sqlite3.connect(path) as c:
                self.assertEqual(dict(c.execute("SELECT track_key, rating FROM ipod_track_ratings")),
                                 {v2: 4, ascii_key: 3})   # MAX wins on collision
                self.assertEqual(c.execute("SELECT track_key FROM ipod_track_playcounts").fetchall(), [(v2,)])
                self.assertEqual(c.execute("SELECT track_key FROM plex_tracks").fetchone(), (v2,))
                ak, lk, art = c.execute("SELECT artist_key, album_key, path FROM artwork_cache").fetchone()
                self.assertEqual((ak, lk, art), ("дельфин", "звезда", str(_out_path("дельфин", "звезда"))))
                key, wave, lv = c.execute("SELECT track_key, wave_path, levels_path FROM waveforms").fetchone()
                self.assertEqual((key, wave, lv), (v2, *map(str, wf._paths_for(v2))))
                self.assertEqual(c.execute("SELECT value FROM settings WHERE key='track_key_version'").fetchone(), ("2",))
            self.assertTrue(Path(art).exists() and Path(wave).exists() and Path(lv).exists())
            self.assertFalse(old_art.exists() or old_wave.exists() or old_lv.exists())

            # Second start: no-op (a v1-looking row written now stays as is)
            with sqlite3.connect(path) as c:
                c.execute("INSERT INTO ipod_track_ratings VALUES('X|||Y|||1', 1, 1)")
            asyncio.run(db_mod.init_db())
            with sqlite3.connect(path) as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM ipod_track_ratings WHERE track_key='X|||Y|||1'").fetchone(), (1,))
        finally:
            db_mod.DB_PATH = orig


if __name__ == "__main__":
    unittest.main()
