"""Cancelling a running op: no further batches, gpod tool signalled, ends as 'cancelled'.

Run: python -m unittest discover -s tests
"""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ.setdefault("DB_PATH", str(Path(_TMP.name) / "nastune.db"))

from app.services import db as db_mod                                     # noqa: E402
from app.services.operations import BATCH_SIZE, OperationService, _Op    # noqa: E402


class CancelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(db_mod.init_db())

    def test_nothing_running(self):
        self.assertEqual(OperationService().cancel(), "No operation is running")

    def test_fsck_not_cancellable(self):
        svc = OperationService()
        svc._op = _Op("check_fs", 0)
        self.assertIn("can't be cancelled", svc.cancel())
        self.assertFalse(svc._op.cancel_requested)

    def test_sync_cancel_stops_after_current_batch(self):
        svc = OperationService()
        batches = []

        async def slow_batch(paths, mount, op, proc_offset=0, **kw):
            batches.append(len(paths))
            if len(batches) == 1:
                self.assertIsNone(svc.cancel())          # cancel while batch 1 runs
                self.assertIn("Cancelling", op.current)
            return None, len(paths)
        svc._gpod_cp_batch = slow_batch

        async def run():
            paths = [f"/m/{i}.mp3" for i in range(BATCH_SIZE * 3)]
            await svc.run_sync(paths, [], str(Path(_TMP.name)), device_id="cancel-test")
            while svc._op.status == "running":
                await asyncio.sleep(0.01)
            return svc._op
        op = asyncio.run(run())
        self.assertEqual(batches, [BATCH_SIZE])          # batches 2 and 3 never started
        d = op.to_dict()
        self.assertEqual(d["status"], "cancelled")
        self.assertEqual(d["error"], f"Cancelled — {BATCH_SIZE} of {BATCH_SIZE * 3} done")
        self.assertTrue(any("steps skipped" in l for l in op.log))

    def test_cancel_signals_running_tool(self):
        """A real child process gets SIGINT; the op records it as cancelled, not as an error."""
        svc = OperationService()
        op = _Op("verify", 0)
        svc._op = op

        async def run():
            from app.services.operations import _spawn
            proc = await _spawn(op, "sleep", "30")
            await asyncio.sleep(0.05)
            self.assertIsNone(svc.cancel())
            rc = await asyncio.wait_for(proc.wait(), 5)
            return rc
        rc = asyncio.run(run())
        self.assertNotEqual(rc, 0)                        # sleep died of SIGINT
        op.status = "error"                               # what _do_verify would set on rc != 0
        op.apply_cancel()
        self.assertEqual(op.status, "cancelled")


if __name__ == "__main__":
    unittest.main()
