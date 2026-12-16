"""End-to-end: per-iPod "Seek bar waveforms" → gpod-utils fills the iPod's WaveformDB.

Since gpod-utils 1.7.0 waveforms live in one database on the iPod
(iPod_Control/Waveforms/WaveformDB + Wn.wvd, keyed by track dbid), not in
per-track files; `gpod-verify -M <mount> -w` lists it read-only.

Skipped unless the gpod-cp / gpod-verify on PATH support --waveforms-generate
and --waveforms-list, and ffmpeg can encode MP3. Run against a local build with:
    PATH=/path/to/gpod-utils/bin:$PATH python -m unittest tests.test_e2e_gpod_waveforms
"""
import asyncio
import math
import os
import re
import struct
import wave
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_TMP.name) / "nastune.db"))

from app.services import db as db_mod                    # noqa: E402
from app.services import waveforms as wf                 # noqa: E402
from app.services.operations import OperationService     # noqa: E402

UUID = "000A27001E2E0001"
_LIST_SUMMARY = re.compile(r"^waveforms: (\d+) entries, (\d+) ok, (\d+) invalid, (\d+) orphaned; (\d+) of (\d+) tracks without one")


def _have_tools() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libmp3lame" not in enc:
        return False
    if not all(asyncio.run(wf.gpod_supports_waveforms(t)) for t in ("gpod-cp", "gpod-verify")):
        return False
    out = subprocess.run(["gpod-verify", "--help"], capture_output=True, text=True)
    return "--waveforms-list" in out.stdout + out.stderr


@unittest.skipUnless(_have_tools(), "needs gpod-utils ≥ 1.7.0 (--waveforms-generate/-list) and ffmpeg on PATH")
class GpodWaveformE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.ipod = self.tmp / "ipod"
        self.album = self.tmp / "music" / "Test Artist" / "Wave Album"
        self.ipod.mkdir()
        self.album.mkdir(parents=True)
        subprocess.run(["gpod-cp", "-I", "-M", str(self.ipod)], check=True, capture_output=True)
        asyncio.run(db_mod.init_db())
        self.db = sqlite3.connect(db_mod.DB_PATH)
        self.db.execute("DELETE FROM ipod_devices WHERE uuid=?", (UUID,))
        self.ipod_db_id = self.db.execute("INSERT INTO ipod_devices(uuid) VALUES(?)", (UUID,)).lastrowid
        self.db.commit()
        self.files = [self._mp3(n, secs) for n, secs in ((1, 9), (2, 12), (3, 7), (4, 5))]

    def tearDown(self):
        self.db.close()

    def _mp3(self, n, secs, folder=None):
        f = (folder or self.album) / f"0{n} - Song {n}.mp3"
        f.parent.mkdir(parents=True, exist_ok=True)
        # Sine tone written with the stdlib: minimal ffmpeg builds (the image's) have no lavfi source
        src = self.tmp / f"tone{n}.wav"
        rate, freq = 44100, 330 + 110 * n
        with wave.open(str(src), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
            w.writeframes(b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
                                   for i in range(rate * secs)))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src),
                        "-c:a", "libmp3lame", "-b:a", "128k", "-metadata", "artist=Test Artist",
                        "-metadata", "album=Wave Album", "-metadata", f"title=Song {n}",
                        "-metadata", f"track={n}", str(f)], check=True)
        return str(f)

    def _set_waveforms(self, on: bool):
        self.db.execute("INSERT INTO ipod_device_settings(device_id, waveforms) VALUES(?,?) "
                        "ON CONFLICT(device_id) DO UPDATE SET waveforms=excluded.waveforms",
                        (self.ipod_db_id, int(on)))
        self.db.commit()

    def _run(self, start):
        async def run():
            svc = OperationService()
            await start(svc)
            while svc._op.status == "running":
                await asyncio.sleep(0.1)
            return svc._op
        op = asyncio.run(run())
        self.assertEqual(op.status, "done", f"{op.error}\n" + "\n".join(op.log))
        return op

    def _sync(self, paths):
        return self._run(lambda svc: svc.run_sync(paths, [], str(self.ipod), device_id=UUID,
                                                  ipod_db_id=self.ipod_db_id))

    def _listing(self) -> dict:
        """`gpod-verify -w` summary: entries/ok/invalid/orphaned/without/tracks (zeros if no WaveformDB yet)."""
        out = subprocess.run(["gpod-verify", "-M", str(self.ipod), "-w"], capture_output=True, text=True).stdout
        m = next((_LIST_SUMMARY.match(l) for l in out.splitlines() if _LIST_SUMMARY.match(l)), None)
        self.assertIsNotNone(m, out)
        return dict(zip(("entries", "ok", "invalid", "orphaned", "without", "tracks"), map(int, m.groups())))

    def test_opt_in_sync_then_verify_backfill(self):
        # Off: no -G, no entries
        self._set_waveforms(False)
        op = self._sync([self.files[3]])
        self.assertFalse(any(l.startswith("$ gpod-cp") and " -G " in l for l in op.log))
        self.assertEqual(self._listing()["entries"], 0)

        # On: folder copy → an entry per copied track + the DUPL that had none
        self._set_waveforms(True)
        op = self._sync([str(self.album) + "/"])
        self.assertTrue(any(l.startswith("$ gpod-cp") and " -G " in l for l in op.log))
        self.assertIn("Waveforms: 4 made while copying", "\n".join(op.log))
        self.assertEqual(self._listing(), {"entries": 4, "ok": 4, "invalid": 0, "orphaned": 0, "without": 0, "tracks": 4})
        self.assertTrue((self.ipod / "iPod_Control" / "Waveforms" / "WaveformDB").is_file())
        self.assertEqual(list(self.ipod.rglob("*.wave")), [], "1.7.0 keeps waveforms in the WaveformDB only")

        # Off again: a 5th track arrives without one; verify -G backfills it, no iTunesDB backup
        self._set_waveforms(False)
        self._sync([self._mp3(5, 6, folder=self.tmp / "music" / "Test Artist" / "Later")])
        self.assertEqual(self._listing()["without"], 1)
        op = self._run(lambda svc: svc.run_verify("waveforms", str(self.ipod), UUID))
        self.assertEqual(self._listing(), {"entries": 5, "ok": 5, "invalid": 0, "orphaned": 0, "without": 0, "tracks": 5})
        self.assertFalse(any("backup" in l.lower() for l in op.log), "\n".join(op.log))
        self.assertTrue(any(wf.parse_summary(l) == {"written": 1, "unchanged": 4, "skipped": 0, "deleted": 0}
                            for l in op.log), "\n".join(op.log))


if __name__ == "__main__":
    unittest.main()
