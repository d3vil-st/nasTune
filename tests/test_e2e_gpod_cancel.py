"""End-to-end: cancelling a sync / waveform generation with gpod-utils' graceful stop (≥ 1.7.2).

Skipped unless the gpod-cp on PATH documents the graceful stop ("stopped: interrupted by
signal") and ffmpeg can encode MP3.
    PATH=/path/to/gpod-utils/bin:$PATH python -m unittest tests.test_e2e_gpod_cancel
"""
import asyncio
import json
import math
import os
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_TMP.name) / "nastune.db"))

from app.services import db as db_mod                    # noqa: E402
from app.services.operations import OperationService     # noqa: E402

N = 40
UUID = "000A27001E2EC4CE"


def _have_tools() -> bool:
    if not (shutil.which("gpod-cp") and shutil.which("gpod-ls") and shutil.which("ffmpeg")):
        return False
    h = subprocess.run(["gpod-cp", "--help"], capture_output=True, text=True)
    enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return "stopped: interrupted by signal" in h.stdout + h.stderr and "libmp3lame" in enc


@unittest.skipUnless(_have_tools(), "needs gpod-utils ≥ 1.7.2 (graceful stop) and ffmpeg with libmp3lame")
class CancelE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(dir=_TMP.name))
        src = cls.tmp / "tone.wav"
        with wave.open(str(src), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
            w.writeframes(b"".join(struct.pack("<hh", v, v) for v in
                                   (int(9000 * math.sin(2 * math.pi * 440 * i / 44100)) for i in range(44100 * 20))))
        cls.album = cls.tmp / "music" / "Cancel Artist" / "Cancel Album"
        cls.album.mkdir(parents=True)
        for n in range(1, N + 1):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c:a", "libmp3lame", "-b:a", "192k",
                            "-metadata", "artist=Cancel Artist", "-metadata", "album=Cancel Album",
                            "-metadata", f"title=Song {n}", "-metadata", f"track={n}",
                            str(cls.album / f"{n:02d} - Song {n}.mp3")], check=True)

    def setUp(self):
        self.ipod = Path(tempfile.mkdtemp(dir=_TMP.name)) / "ipod"
        self.ipod.mkdir()
        subprocess.run(["gpod-cp", "-I", "-M", str(self.ipod)], check=True, capture_output=True)
        asyncio.run(db_mod.init_db())
        c = sqlite3.connect(db_mod.DB_PATH)
        with c:
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('max_threads', '1')")
        c.close()

    def _ipod_tracks(self) -> int:
        env = {**os.environ, "IPOD_MOUNT_POINT": str(self.ipod)}
        out = subprocess.run(["gpod-ls"], capture_output=True, text=True, env=env, check=True).stdout
        pl = json.loads(out)["ipod_data"]["playlists"]["items"]
        return len(next(p for p in pl if p["type"] == "master")["tracks"])

    def _files(self) -> int:
        return sum(1 for p in (self.ipod / "iPod_Control" / "Music").rglob("*.mp3"))

    def _run_and_cancel(self, start, when):
        async def run():
            svc = OperationService()
            await start(svc)
            sent = False
            while svc._op.status == "running":
                if not sent and when(svc._op):
                    self.assertIsNone(svc.cancel())
                    sent = True
                await asyncio.sleep(0.01)
            return svc._op, sent
        op, sent = asyncio.run(run())
        self.assertTrue(sent, "op finished before it could be cancelled:\n" + "\n".join(op.log))
        return op

    def test_cancel_sync_keeps_what_was_copied(self):
        op = self._run_and_cancel(
            lambda svc: svc.run_sync([str(self.album) + "/"], [], str(self.ipod), device_id=UUID),
            lambda op: op.processed >= 3)
        log = "\n".join(op.log)
        self.assertEqual(op.to_dict()["status"], "cancelled", log)
        self.assertIn("stopped: interrupted by signal", log)
        tracks, files = self._ipod_tracks(), self._files()
        self.assertTrue(3 <= tracks < N, f"{tracks} tracks\n{log}")
        self.assertEqual(tracks, files, "iTunesDB and the files on the iPod disagree")
        self.assertFalse(any(l.startswith("$ gpod-playlist") for l in op.log))   # post-copy steps skipped

    def test_cancel_waveform_generation_saves(self):
        subprocess.run(["gpod-cp", "-M", str(self.ipod), str(self.album) + "/"], check=True, capture_output=True)
        op = self._run_and_cancel(
            lambda svc: svc.run_verify("waveforms", str(self.ipod), UUID),
            lambda op: op.total > 0)                      # "waveforms: generating N" seen
        log = "\n".join(op.log)
        self.assertEqual(op.to_dict()["status"], "cancelled", log)
        self.assertIn("stopped: interrupted by signal", log)
        lst = subprocess.run(["gpod-verify", "-M", str(self.ipod), "-w"], capture_output=True, text=True).stdout
        self.assertRegex(lst, r"waveforms: \d+ entries, \d+ ok, 0 invalid", lst)


if __name__ == "__main__":
    unittest.main()
