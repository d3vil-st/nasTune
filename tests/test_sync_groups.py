"""gpod-cp batch grouping: which files get which encoder / native-formats args.

Run: python -m unittest discover -s tests
"""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_TMP.name) / "nastune.db"))

from app.services.operations import OperationService, _classify_audio_path, _Op   # noqa: E402

NATIVE = ['--native-formats']


class SyncGroupTests(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.f = {}
        for name in ("a.flac", "b.wav", "c.mp3", "d.ogg", "e.opus", "f.oga", "g.wma"):
            (d / name).write_bytes(b"x")
            self.f[name.split(".")[1]] = str(d / name)
        self.svc = OperationService()
        self.calls = []

        async def fake_exec(paths, args, mount, op, proc_offset=0, **kw):
            self.calls.append((sorted(Path(p).suffix for p in paths), list(args)))
            return None, len(paths)
        self.svc._gpod_cp_exec = fake_exec

    def _groups(self, **kw):
        self.calls.clear()
        asyncio.run(self.svc._gpod_cp_batch(list(self.f.values()), "/m", _Op("sync", 0), **kw))
        return {tuple(exts): args for exts, args in self.calls}

    def test_classify(self):
        self.assertEqual({k: _classify_audio_path(v) for k, v in self.f.items()},
                         {"flac": "flac", "wav": "lossless", "mp3": "passthrough",
                          "ogg": "ogg", "opus": "ogg", "oga": "ogg", "wma": "lossy"})

    def test_default_transcodes_ogg_and_opus_to_aac(self):
        g = self._groups()
        S = OperationService
        self.assertEqual(g[(".flac", ".wav")], S._LOSSLESS_ARGS)
        self.assertEqual(g[(".mp3",)], S._PASSTHROUGH_ARGS)
        self.assertEqual(g[(".oga", ".ogg", ".opus", ".wma")], S._LOSSY_ARGS)
        self.assertFalse(any("--native-formats" in a or "--native-flac" in a for a in g.values()))

    def test_native_formats_copy_flac_ogg_opus_as_is(self):
        g = self._groups(native_flac=True)
        S = OperationService
        self.assertEqual(g[(".flac",)], S._LOSSLESS_ARGS + NATIVE)          # out-of-spec FLAC → ALAC
        self.assertEqual(g[(".oga", ".ogg", ".opus")], S._LOSSY_ARGS + NATIVE)  # lossy fallback is AAC, never ALAC
        self.assertEqual(g[(".wav",)], S._LOSSLESS_ARGS)
        self.assertEqual(g[(".wma",)], S._LOSSY_ARGS)

    def test_native_formats_win_over_force_aac(self):
        g = self._groups(native_flac=True, force_aac=True)
        S = OperationService
        self.assertEqual(g[(".flac",)], S._LOSSY_ARGS + NATIVE)              # no --transcode-lossless
        self.assertEqual(g[(".oga", ".ogg", ".opus")], S._LOSSY_ARGS + NATIVE)
        self.assertEqual(g[(".wav",)], S._FORCE_AAC_LOSSLESS_ARGS)


if __name__ == "__main__":
    unittest.main()


class ReadOnlyGuardTests(unittest.TestCase):
    """Write ops must refuse up front on a read-only mount instead of failing hours later."""

    def test_mount_read_only_parses_proc_mounts(self):
        from unittest import mock
        from app.services import fs_utils
        fake = ("/dev/sdf2 /mnt/ipods/sdf2 hfsplus ro,sync,relatime,umask=22 0 0\n"
                "/dev/sdg1 /mnt/ipods/sdg1 vfat rw,sync,relatime 0 0\n"
                "/dev/sdh1 /mnt/my\\040ipod vfat ro,relatime 0 0\n"
                "overlay / overlay rw,relatime 0 0\n")
        with mock.patch("builtins.open", mock.mock_open(read_data=fake)):
            self.assertTrue(fs_utils.mount_read_only(Path("/mnt/ipods/sdf2")))
            self.assertTrue(fs_utils.mount_read_only(Path("/mnt/ipods/sdf2/iPod_Control")))   # inside the mount
            self.assertFalse(fs_utils.mount_read_only(Path("/mnt/ipods/sdg1")))
            self.assertTrue(fs_utils.mount_read_only(Path("/mnt/my ipod")))                  # escaped space
            self.assertFalse(fs_utils.mount_read_only(Path("/data")))                        # falls to "/" (rw)

    def test_sync_and_verify_refuse_immediately(self):
        from unittest import mock
        from app.services import operations as ops
        svc = OperationService()
        calls = []

        async def no_exec(*a, **kw):
            calls.append(a)
            return None, 0
        svc._gpod_cp_exec = no_exec

        async def run(start):
            await start
            while svc._op.status == "running":
                await asyncio.sleep(0.01)
            return svc._op

        with mock.patch("app.services.fs_utils.mount_read_only", return_value=True):
            op = asyncio.run(run(svc.run_sync(["/m/a.mp3"], [], "/mnt/ipods/sdf2")))
            self.assertEqual((op.status, op.error), ("error", ops.READ_ONLY_MSG))
            self.assertEqual(calls, [])
            op = asyncio.run(run(svc.run_verify("waveforms", "/mnt/ipods/sdf2")))
            self.assertEqual((op.status, op.error), ("error", ops.READ_ONLY_MSG))
            self.assertFalse(any(l.startswith("$ gpod-verify") for l in op.log))
