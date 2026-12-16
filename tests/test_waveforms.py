"""Waveform reduction, file format and incremental build.

Run: python -m unittest discover -s tests   (no extra dependencies)
"""
import asyncio
import json
import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

# DB_PATH / WAVEFORM_DIR are resolved at import time — point them at a temp dir first.
_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_TMP.name) / "nastune.db"))

from app.services import db as db_mod          # noqa: E402
from app.services import plex as plex_svc      # noqa: E402
from app.services import waveforms as wf       # noqa: E402


class MakeWaveformTests(unittest.TestCase):
    def test_output_length_matches_bars(self):
        for n in (1, 7, 84, 85, 86, 2400):
            for bars in (1, 10, 85):
                out = wf.make_waveform([-20.0 - (i % 13) for i in range(n)], bars=bars)
                self.assertEqual(len(out), bars, (n, bars))
                self.assertIsInstance(out, bytes)

    def test_constant_input_is_flat_line_at_max(self):
        out = wf.make_waveform([-14.0] * 1000)
        self.assertEqual(set(out), {wf.WAVE_HALF_HEIGHT})

    def test_values_below_window_clamp_to_one(self):
        # Loud first half, deep silence (far below top − 30 dB) second half
        levels = [-10.0] * 500 + [-90.0] * 500
        out = wf.make_waveform(levels)
        self.assertEqual(out[0], wf.WAVE_HALF_HEIGHT)
        mid = len(out) // 2
        self.assertEqual(set(out[mid + 1:]), {1})     # one bar of smoothing at the seam
        self.assertGreaterEqual(min(out), 1)

    def test_all_non_finite_input_is_floor(self):
        self.assertEqual(set(wf.make_waveform([float("-inf")] * 50)), {1})
        self.assertEqual(set(wf.make_waveform([])), {1})

    def test_single_spike_survives_max_pooling(self):
        levels = [-40.0] * 3000
        levels[1234] = -8.0
        out = wf.make_waveform(levels, window_db=30.0, pool="max")
        spike_bar = 1234 * wf.WAVE_BARS // 3000
        self.assertEqual(max(out), out[spike_bar])
        # Smoothing spreads it to neighbours, but it stays the clear peak
        self.assertGreater(out[spike_bar], out[spike_bar - 1])
        self.assertGreater(out[spike_bar - 1], out[0])
        self.assertEqual(out[0], 1)

    def test_mean_pooling_averages_in_db(self):
        # bar 0: all -10 dB; bar 1: one -10 spike in -30 → mean -25, max -10
        levels = [-10.0] * 4 + [-10.0, -30.0, -30.0, -30.0]
        kw = dict(bars=2, half_height=11, window_db=20.0)
        # max: both bars at the top → flat 11, 11
        self.assertEqual(list(wf.make_waveform(levels, pool="max", **kw)), [11, 11])
        # mean: norm [1, .25] → smoothed [.8125, .4375] → 1 + round(x·10) = [9, 5]
        self.assertEqual(list(wf.make_waveform(levels, pool="mean", **kw)), [9, 5])
        with self.assertRaises(ValueError):
            wf.make_waveform(levels, pool="median")

    def test_short_input_repeats_nearest_sample(self):
        out = wf.make_waveform([-10.0, -40.0], bars=10, half_height=12, window_db=30.0)
        self.assertEqual(len(out), 10)
        # First half high, second half at the floor (modulo 1-bar smoothing at the seam)
        self.assertEqual(out[0], 12)
        self.assertEqual(out[9], 1)
        self.assertEqual(list(out[:4]), [12] * 4)
        self.assertEqual(list(out[6:]), [1] * 4)

    def test_range_is_1_to_half_height(self):
        out = wf.make_waveform([math.sin(i / 7) * 25 - 30 for i in range(5000)], half_height=20)
        self.assertTrue(all(1 <= v <= 20 for v in out))

    def test_rejects_bad_params(self):
        with self.assertRaises(ValueError):
            wf.make_waveform([0.0], bars=0)
        with self.assertRaises(ValueError):
            wf.make_waveform([0.0], half_height=256)


class FileFormatTests(unittest.TestCase):
    def test_header_round_trip(self):
        bars = wf.make_waveform([-20.0 - (i % 9) for i in range(900)])
        data = wf.encode_wave(bars, wf.WAVE_HALF_HEIGHT, 245_123)
        self.assertEqual(data[:4], b"NTWV")
        self.assertEqual(len(data), 12 + wf.WAVE_BARS)
        # Byte-level layout a C reader would rely on
        self.assertEqual(data[4], 1)
        self.assertEqual(data[5] | data[6] << 8, wf.WAVE_BARS)
        self.assertEqual(data[7], wf.WAVE_HALF_HEIGHT)
        self.assertEqual(int.from_bytes(data[8:12], "little"), 245_123)
        parsed = wf.parse_wave(data)
        self.assertEqual(parsed["bars"], list(bars))
        self.assertEqual(parsed["half_height"], wf.WAVE_HALF_HEIGHT)
        self.assertEqual(parsed["duration_ms"], 245_123)
        self.assertEqual(parsed["version"], wf.WAVE_VERSION)

    def test_parse_rejects_garbage(self):
        good = wf.encode_wave(b"\x01\x02\x03", 12, 1000)
        for bad in (b"", b"XXXX" + good[4:], good[:-1], good + b"\x00"):
            with self.assertRaises(ValueError):
                wf.parse_wave(bad)

    def test_levels_round_trip(self):
        levels = [-23.45, -0.01, 0.0, -150.5, float("-inf"), float("nan")]
        out = wf.decode_levels(wf.encode_levels(levels))
        self.assertEqual(out[:4], [-23.45, -0.01, 0.0, -150.5])
        self.assertEqual(out[4:], [float("-inf")] * 2)


class _FakePlex:
    """Stands in for the Plex HTTP layer; counts levels/metadata calls."""

    def __init__(self, tracks: list[dict], levels: dict[str, list[float]]):
        self.tracks = tracks          # raw-ish listing items
        self.levels = levels          # stream_id -> levels
        self.calls = 0

    async def iter_all_tracks(self, include_streams=False):
        page = [dict(t) for t in self.tracks]
        yield page, len(page)

    async def count_all_tracks(self):
        return len(self.tracks)

    async def load_source_index(self):
        return {}, {}

    async def match_to_sources(self, tracks, index=None):
        for t in tracks:
            t["source_key"] = None

    async def server(self, path, params=None, extra_headers=None):
        self.calls += 1
        if path.startswith("/library/metadata/"):
            rk = path.rsplit("/", 1)[1]
            return {"MediaContainer": {"Metadata": [{"Media": [{"Part": [{"Stream": [
                {"streamType": 1, "id": 1}, {"streamType": 2, "id": f"s{rk}"}]}]}]}]}}
        sid = path.split("/")[3]
        return {"MediaContainer": {"Level": [{"v": v} for v in self.levels.get(sid, [])]}}


def _track(rk, title, updated_at=100):
    return {"rating_key": rk, "title": title, "artist": "Artist", "grandparent_artist": "Artist",
            "album": "Album", "track_nr": int(rk), "disc_nr": 1, "duration_ms": 60_000,
            "updated_at": updated_at, "audio_stream_id": None, "file": None}


class PlexMetaTests(unittest.TestCase):
    def test_audio_stream_and_loudness_flag(self):
        md = {"ratingKey": 5, "Media": [{"Part": [{"file": "/m/a.flac", "Stream": [
            {"streamType": 2, "id": 41405, "loudness": "-11.78"}]}]}], "updatedAt": 9}
        t = plex_svc._plex_track_meta(md)
        self.assertEqual((t["audio_stream_id"], t["has_loudness"], t["updated_at"]), ("41405", True, 9))
        del md["Media"][0]["Part"][0]["Stream"][0]["loudness"]
        self.assertIs(plex_svc._plex_track_meta(md)["has_loudness"], False)
        del md["Media"][0]["Part"][0]["Stream"]
        t = plex_svc._plex_track_meta(md)
        self.assertEqual((t["audio_stream_id"], t["has_loudness"]), (None, None))


class IncrementalBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(db_mod.init_db())

    def setUp(self):
        with sqlite3.connect(db_mod.DB_PATH) as c:
            c.execute("DELETE FROM waveforms")
        self._orig = (plex_svc.iter_all_tracks, plex_svc.load_source_index,
                      plex_svc.match_to_sources, plex_svc._server, plex_svc.count_all_tracks)
        self._params = (wf.WAVE_BARS,)

    def tearDown(self):
        (plex_svc.iter_all_tracks, plex_svc.load_source_index,
         plex_svc.match_to_sources, plex_svc._server, plex_svc.count_all_tracks) = self._orig
        wf.WAVE_BARS, = self._params

    def _install(self, fake):
        plex_svc.iter_all_tracks = fake.iter_all_tracks
        plex_svc.load_source_index = fake.load_source_index
        plex_svc.match_to_sources = fake.match_to_sources
        plex_svc._server = fake.server
        plex_svc.count_all_tracks = fake.count_all_tracks

    def _build(self):
        async def run():
            self.assertTrue(wf.start_waveform_build())
            await wf._task
            return wf.waveform_status()
        st = asyncio.run(run())
        self.assertEqual(st["status"], "done", st.get("error"))
        return st

    def _rows(self):
        with sqlite3.connect(db_mod.DB_PATH) as c:
            c.row_factory = sqlite3.Row
            return {r["rating_key"]: dict(r) for r in c.execute("SELECT * FROM waveforms")}

    def test_incremental_lifecycle(self):
        loud = [-12.0 - (i % 20) for i in range(600)]
        fake = _FakePlex([_track("1", "One"), _track("2", "Two")], {"s1": loud})
        self._install(fake)

        st = self._build()
        self.assertEqual((st["ok"], st["missing"], st["errors"]), (1, 1, 0))
        self.assertEqual((st["processed"], st["total"]), (2, 2))
        self.assertEqual(fake.calls, 4)  # metadata + levels for both
        rows = self._rows()
        self.assertEqual(rows["1"]["status"], "ok")
        self.assertEqual(rows["2"]["status"], "missing")
        wave = Path(rows["1"]["wave_path"])
        self.assertTrue(wave.exists() and Path(rows["1"]["levels_path"]).exists())
        self.assertEqual(wave.parent.name, wave.stem[:2])
        self.assertEqual(rows["1"]["track_key"], "artist|||album|||1")
        self.assertEqual(wf.parse_wave(wave.read_bytes())["bars"],
                         list(wf.make_waveform(loud)))
        self.assertEqual(asyncio.run(wf.get_waveform("artist|||album|||1")), wave.read_bytes())

        # Second run: ok row untouched, missing row retried
        fake.calls = 0
        st = self._build()
        self.assertEqual((st["ok"], st["unchanged"], st["missing"]), (1, 1, 1))
        self.assertEqual(fake.calls, 2)

        # Analysis finished for track 2 meanwhile → picked up
        fake.levels["s2"] = loud
        st = self._build()
        self.assertEqual((st["ok"], st["missing"]), (2, 0))

        # Params change → re-reduce from .levels.gz, no Plex calls
        fake.calls = 0
        wf.WAVE_BARS = 40
        st = self._build()
        self.assertEqual((st["ok"], st["unchanged"]), (2, 0))
        self.assertEqual(fake.calls, 0)
        self.assertEqual(len(wf.parse_wave(wave.read_bytes())["bars"]), 40)

        # Plex updatedAt change → refetch
        fake.tracks[0]["updated_at"] = 200
        fake.calls = 0
        self._build()
        self.assertEqual(fake.calls, 2)

        # Track removed from Plex → row and files gone
        levels_path = Path(self._rows()["2"]["levels_path"])
        wave2 = Path(self._rows()["2"]["wave_path"])
        fake.tracks = fake.tracks[:1]
        st = self._build()
        self.assertEqual(st["removed"], 1)
        self.assertNotIn("2", self._rows())
        self.assertFalse(wave2.exists() or levels_path.exists())
        self.assertTrue(wave.exists())

    def test_params_json_is_stable(self):
        self.assertEqual(json.loads(wf.current_params())["bars"], wf.WAVE_BARS)


if __name__ == "__main__":
    unittest.main()


class GpodSupportTests(unittest.TestCase):
    """Detection must key on --waveforms-generate: the removed -W option's
    "--waveforms" is a prefix of it, and passing -W to a -G build fails the sync."""

    def _fake_tool(self, help_text: str) -> str:
        d = tempfile.mkdtemp(dir=_TMP.name)
        tool = Path(d) / "gpod-fake"
        tool.write_text(f"#!/bin/sh\necho '{help_text}'\n")
        tool.chmod(0o755)
        return str(tool)

    def test_detection(self):
        for help_text, want in (
            ("  -G  --waveforms-generate   make a seek bar waveform", True),
            ("  -W  --waveforms <manifest>  copy seek bar waveforms", False),   # old manifest build
            ("  -c  --disable-tracks-checksum-validate", False),               # 1.6.5
        ):
            self.assertEqual(asyncio.run(wf.gpod_supports_waveforms(self._fake_tool(help_text))), want, help_text)
        self.assertFalse(asyncio.run(wf.gpod_supports_waveforms("/nonexistent/gpod-cp")))

    def test_summary_and_progress_lines(self):
        from app.services.operations import _WAVE_GEN_RE
        self.assertEqual(wf.parse_summary("waveforms: 3 written, 1 unchanged, 2 skipped, 0 deleted"),
                         {"written": 3, "unchanged": 1, "skipped": 2, "deleted": 0})
        self.assertIsNone(wf.parse_summary("waveform: skipped /x: cannot generate: Invalid data"))
        self.assertEqual(_WAVE_GEN_RE.match("waveforms: generating 812").groups(), (None, "812"))
        self.assertEqual(_WAVE_GEN_RE.match("waveforms: generated 100 / 812").groups(), ("100", "812"))
        self.assertIsNone(_WAVE_GEN_RE.match("waveforms: 3 written, 0 unchanged, 0 skipped, 0 deleted"))
        # gpod-utils 1.7.2 suffixes
        self.assertEqual(_WAVE_GEN_RE.match("waveforms: generating 4235 over 4 threads").groups(), (None, "4235"))
        self.assertEqual(_WAVE_GEN_RE.match("waveforms: generated 2700 / 4235, ETA 31m12s, saved").groups(), ("2700", "4235"))
