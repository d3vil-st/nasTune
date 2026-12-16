"""End-to-end: "Copy FLAC, Ogg Vorbis and Opus as-is" (gpod-cp --native-formats, gpod-utils ≥ 1.7.0).

With the setting on, .ogg / .opus / .flac land on a fake iPod in their own
format; with it off, Ogg/Opus are transcoded to AAC (.m4a). Skipped unless the
gpod-cp on PATH lists --native-formats and ffmpeg can encode Vorbis, Opus, FLAC.
    PATH=/path/to/gpod-utils/bin:$PATH python -m unittest tests.test_e2e_gpod_native
"""
import asyncio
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


def _have_tools() -> bool:
    if not (shutil.which("gpod-cp") and shutil.which("ffmpeg")):
        return False
    helptext = subprocess.run(["gpod-cp", "--help"], capture_output=True, text=True)
    enc = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return ("--native-formats" in helptext.stdout + helptext.stderr
            and all(e in enc for e in ("libvorbis", "libopus", " flac ")))


@unittest.skipUnless(_have_tools(), "needs gpod-utils ≥ 1.7.0 (--native-formats) and ffmpeg with vorbis/opus/flac")
class NativeFormatsE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.ipod = self.tmp / "ipod"
        self.ipod.mkdir()
        subprocess.run(["gpod-cp", "-I", "-M", str(self.ipod)], check=True, capture_output=True)
        asyncio.run(db_mod.init_db())
        src = self.tmp / "tone.wav"
        with wave.open(str(src), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
            w.writeframes(b"".join(struct.pack("<hh", s, s) for s in
                                   (int(9000 * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(48000 * 4))))
        self.files = {}
        for ext, codec in (("ogg", "libvorbis"), ("opus", "libopus"), ("flac", "flac")):
            f = self.tmp / "music" / f"Native {ext}.{ext}"
            f.parent.mkdir(exist_ok=True)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c:a", codec,
                            "-metadata", "artist=Native", "-metadata", "album=Formats",
                            "-metadata", f"title={ext}", str(f)], check=True)
            self.files[ext] = str(f)

    def _set_global_native(self, on: bool):
        c = sqlite3.connect(db_mod.DB_PATH)
        with c:
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('native_flac', ?)", ("true" if on else "false",))
        c.close()

    def _sync(self):
        async def run():
            svc = OperationService()
            await svc.run_sync(list(self.files.values()), [], str(self.ipod), device_id="e2e-native")
            while svc._op.status == "running":
                await asyncio.sleep(0.1)
            return svc._op
        op = asyncio.run(run())
        self.assertEqual(op.status, "done", f"{op.error}\n" + "\n".join(op.log))
        return op

    def _on_ipod(self):
        return sorted(p.suffix for p in (self.ipod / "iPod_Control" / "Music").rglob("*") if p.is_file())

    def test_native_on_copies_as_is(self):
        self._set_global_native(True)
        op = self._sync()
        self.assertEqual(self._on_ipod(), [".flac", ".ogg", ".opus"], "\n".join(op.log))
        self.assertTrue(all("--native-formats" in l for l in op.log if l.startswith("$ gpod-cp")))

    def test_native_off_transcodes_ogg_opus_to_aac(self):
        self._set_global_native(False)
        op = self._sync()
        self.assertEqual(self._on_ipod(), [".m4a", ".m4a", ".m4a"], "\n".join(op.log))   # FLAC → ALAC, Ogg/Opus → AAC
        self.assertFalse(any("--native-formats" in l for l in op.log))


if __name__ == "__main__":
    unittest.main()
