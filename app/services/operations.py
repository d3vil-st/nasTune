import asyncio
import gzip
import json
import logging
import os
import re
import shutil
import signal
import time
from pathlib import Path

log = logging.getLogger(__name__)
BATCH_SIZE = 50
GPOD_DRY_RUN = os.environ.get("GPOD_DRY_RUN", "").lower() in ("1", "true", "yes")

_DB_PATH = Path(os.environ.get("DB_PATH", "/data/nastune.db"))
_OP_HISTORY_DIR = _DB_PATH.parent / "op_history"
_ITDB_BACKUP_DIR = _DB_PATH.parent / "itunesdb_backups"
ITDB_BACKUP_KEEP = 10
_ITDB_BACKUP_NAME_RE = re.compile(r"^\d{8}T\d{6}\.iTunesDB\.gz$")


def _safe_device_dir(device_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "_", device_id or "unknown")


def _backup_itunesdb_sync(mount: str, device_id: str) -> str | None:
    src = Path(mount) / "iPod_Control" / "iTunes" / "iTunesDB"
    if not src.is_file():
        return None
    dir_path = _ITDB_BACKUP_DIR / _safe_device_dir(device_id)
    dir_path.mkdir(parents=True, exist_ok=True)
    name = time.strftime("%Y%m%dT%H%M%S") + ".iTunesDB.gz"
    with src.open("rb") as f_in, gzip.open(dir_path / name, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    for old in sorted(dir_path.glob("*.iTunesDB.gz"))[:-ITDB_BACKUP_KEEP]:
        old.unlink(missing_ok=True)
    return name


async def _backup_itunesdb(mount: str, device_id: str, op: "_Op") -> None:
    """Snapshot iTunesDB before the first write of an op. Non-fatal."""
    if GPOD_DRY_RUN:
        return
    try:
        name = await asyncio.to_thread(_backup_itunesdb_sync, mount, device_id)
        if name:
            op.log.append(f"  iTunesDB backed up: {name}")
    except Exception as exc:
        log.warning("iTunesDB backup failed: %s", exc)
        op.log.append(f"  WARN: iTunesDB backup failed ({exc})")


def list_itdb_backups(device_id: str) -> list[dict]:
    dir_path = _ITDB_BACKUP_DIR / _safe_device_dir(device_id)
    out = []
    for p in sorted(dir_path.glob("*.iTunesDB.gz"), reverse=True):
        st = p.stat()
        out.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime})
    return out


def _restore_itunesdb_sync(mount: str, device_id: str, name: str) -> None:
    if not _ITDB_BACKUP_NAME_RE.match(name):
        raise ValueError("invalid backup name")
    src = _ITDB_BACKUP_DIR / _safe_device_dir(device_id) / name
    if not src.is_file():
        raise FileNotFoundError(name)
    dest = Path(mount) / "iPod_Control" / "iTunes" / "iTunesDB"
    tmp = dest.with_suffix(".nastune-restore")
    with gzip.open(src, "rb") as f_in, tmp.open("wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.replace(tmp, dest)


def _save_op_history(op: "_Op", device_id: str) -> None:
    # device_id is the iPod UUID (preferred) or sanitized devnode as fallback
    op.apply_cancel()
    safe = re.sub(r"[^a-zA-Z0-9_\-]", "_", device_id)
    dir_path = _OP_HISTORY_DIR / safe
    dir_path.mkdir(parents=True, exist_ok=True)
    finished_at = time.time()
    ts = time.strftime("%Y%m%dT%H%M%S", time.localtime(op.started_at))
    record = {
        "id": ts,
        "device_id": device_id,
        "kind": op.kind,
        "status": op.status,
        "total": op.total,
        "processed": op.processed,
        "started_at": op.started_at,
        "finished_at": finished_at,
        "duration_s": round(finished_at - op.started_at, 1),
        "error": op.error,
        "failed_count": len(op.failed),
        "failed": op.failed,
        "log": op.log,
    }
    (dir_path / f"{ts}.json").write_text(json.dumps(record, ensure_ascii=False))
    for old in sorted(dir_path.glob("*.json"))[:-10]:
        old.unlink(missing_ok=True)

_PROGRESS_RE = re.compile(r'^\[\s*\d+/\d+\]')
_PROGRESS_NM_RE = re.compile(r'^\[\s*(\d+)/(\d+)\]')
_TITLE_ARTIST_RE = re.compile(r"title='(.*?)'\s+artist='(.*?)'")
# gpod-cp per-track line: "[  N/M]  /source/path -> { ... }"
_CP_TRACK_RE = re.compile(r'^\[\s*\d+/\d+\]\s+(.*?) -> (\{.*)$')
# Lines meaning every remaining track would fail too — stop gpod-cp and abort the sync
_CP_FATAL_MARKERS = ("failed write iPod database", "transcoding NOT available", "No space left on device")
# gpod-verify -G progress: "waveforms: generating N" / "waveforms: generated i / N"
# (gpod-utils 1.7.2 appends " over T threads" / ", ETA …, saved")
_WAVE_GEN_RE = re.compile(r'^waveforms: (?:generated (\d+) / |generating )(\d+)\b')
# ", ETA 1m05s" that gpod-utils ≥ 1.7.2 appends to progress lines — not part of a failure reason
_ETA_SUFFIX_RE = re.compile(r',\s*ETA\s+\S+$')
# Consecutive failed tracks (no success/duplicate in between) treated as systemic
CP_FAIL_STREAK_LIMIT = 25

_LOSSLESS_EXTS    = frozenset({'.flac', '.wav', '.aiff', '.aif', '.ape', '.wv'})
_PASSTHROUGH_EXTS = frozenset({'.mp3'})


async def _load_sync_settings(ipod_db_id: int | None = None) -> tuple[bool, int, bool]:
    """Returns (force_aac, max_threads, native_flac). Per-device overrides win over global when set."""
    try:
        import aiosqlite
        async with aiosqlite.connect(_DB_PATH) as db:
            async with db.execute("SELECT key, value FROM settings") as cur:
                stored = {k: v for k, v in await cur.fetchall()}
        force_aac = stored.get("force_aac", "false") == "true"
        native_flac = stored.get("native_flac", "false") == "true"
        max_threads = int(stored.get("max_threads", "0") or "0")
        if ipod_db_id is not None:
            from app.services.ipod_db import get_effective_force_aac, get_effective_native_flac
            override = await get_effective_force_aac(ipod_db_id, "ipod")
            force_aac = force_aac if override is None else override
            override = await get_effective_native_flac(ipod_db_id)
            native_flac = native_flac if override is None else override
        return force_aac, max_threads, native_flac
    except Exception:
        return False, 0, False


READ_ONLY_MSG = ("The device's filesystem is mounted read-only — it wasn't cleanly unmounted "
                 "(e.g. unplugged during an operation). Run Device settings → Check filesystem, then try again.")


def _fail_if_read_only(op: "_Op", mount: str, device_id: str = "") -> bool:
    """Fail a write op up front when the device is mounted read-only.

    Without this a long op (gpod-verify -G reading a whole library back, a big
    sync) runs for hours and only fails at its final write.
    """
    from app.services.fs_utils import mount_read_only
    if not mount or not mount_read_only(Path(mount)):
        return False
    log.error("%s: %s is mounted read-only — refusing %s", op.kind, mount, op.kind)
    op.status = "error"
    op.error = READ_ONLY_MSG
    op.log.append(f"ERROR: {READ_ONLY_MSG}")
    if device_id:
        _save_op_history(op, device_id)
    return True


_OGG_EXTS = frozenset({'.ogg', '.oga', '.opus'})


def _classify_audio_path(path: str) -> str:
    """Return 'lossless', 'flac', 'passthrough', 'ogg' or 'lossy' for a file or directory path.

    'flac' is lossless and 'ogg' (Vorbis/Opus) lossy; both are split out so the
    native-formats setting can route them to a copy-as-is group."""
    p = Path(path.rstrip('/'))
    if p.is_dir():
        for f in sorted(p.rglob('*')):
            if f.is_file() and f.suffix.lower() in _LOSSLESS_EXTS | _PASSTHROUGH_EXTS | _OGG_EXTS | {'.m4a', '.aac', '.wma'}:
                return _classify_audio_path(str(f))
        return 'lossy'
    ext = p.suffix.lower()
    if ext == '.flac':
        return 'flac'
    if ext in _LOSSLESS_EXTS:
        return 'lossless'
    if ext in _PASSTHROUGH_EXTS:
        return 'passthrough'
    if ext in _OGG_EXTS:
        return 'ogg'
    if ext == '.m4a':
        try:
            from mutagen.mp4 import MP4
            codec = (MP4(str(p)).info.codec or '').lower()
            if 'alac' in codec:
                return 'lossless'
            if 'aac' in codec or 'mp4a' in codec:
                return 'passthrough'
        except Exception:
            pass
    return 'lossy'


_NOT_CANCELLABLE = frozenset({"check_fs", "init_ipod", "restore_db", "rename_device"})


async def _spawn(op: "_Op", *cmd, **kw) -> asyncio.subprocess.Process:
    """create_subprocess_exec that registers the process on the op, so cancel() can signal it."""
    proc = await asyncio.create_subprocess_exec(*cmd, **kw)
    op._proc = proc
    if op.cancel_requested and op.cancellable and proc.returncode is None:
        proc.send_signal(signal.SIGINT)   # cancel arrived between two steps
    return proc


class _Op:
    def __init__(self, kind: str, total: int):
        self.kind = kind
        self.status = "running"
        self.total = total
        self.processed = 0
        self.current = ""
        self.error: str | None = None
        self.log: list[str] = []
        self.started_at = time.time()
        # Tracks gpod-cp skipped; the sync carries on past them
        self.failed: list[dict] = []
        self._fail_streak = 0
        self._bad_files: list[tuple[str, str]] = []  # unreadable/untranscodable → sync_failures
        self._copied: list[str] = []                 # copied or duplicate → clears sync_failures
        # "waveforms: …" summaries from gpod-utils -W, per step ('copy' summed over gpod-cp runs, 'verify')
        self._waves: dict[str, dict[str, int]] = {}
        # Cancel: the running gpod tool gets SIGINT (gpod-utils ≥ 1.7.2 finishes the items in
        # hand, writes the iTunesDB/WaveformDB, prints "stopped: …" and exits 130); loops
        # stop starting new batches/steps. fsck, init, restore and rename can't be cancelled.
        self.cancellable = kind not in _NOT_CANCELLABLE
        self.cancel_requested = False
        self._proc: asyncio.subprocess.Process | None = None

    def add_wave_summary(self, step: str, counts: dict[str, int]) -> None:
        acc = self._waves.setdefault(step, dict.fromkeys(counts, 0))
        for k, v in counts.items():
            acc[k] = acc.get(k, 0) + v

    def wave_summary_line(self) -> str | None:
        """One line for the end of the sync log; None when gpod-cp didn't run with -G."""
        cp = self._waves.get("copy")
        if not cp:
            return None
        return (f"Waveforms: {cp['written']} made while copying, {cp['unchanged']} already there, "
                f"{cp['skipped']} skipped")

    def apply_cancel(self) -> None:
        """A finished op whose cancel was requested ends as 'cancelled', not done/error."""
        if self.cancel_requested and self.status in ("done", "error"):
            self.status = "cancelled"
            self.error = (f"Cancelled — {self.processed} of {self.total} done" if self.total
                          else "Cancelled")

    def to_dict(self) -> dict:
        self.apply_cancel()
        return {
            "kind": self.kind,
            "status": self.status,
            "cancellable": self.cancellable,
            "cancel_requested": self.cancel_requested,
            "total": self.total,
            "processed": self.processed,
            "current": self.current,
            "error": self.error,
            "failed_count": len(self.failed),
            "failed": self.failed,
            "log": self.log,
            "started_at": self.started_at,
        }


async def _finish_device_op(devnode: str) -> None:
    """Release the op's mount ref and drop the cached library.

    Every op here mutates the device library, so the pre-op cache is stale.
    The frontend refreshes after ops it can see, but backend-initiated ops
    (auto-sync on connect) would otherwise leave /library serving old data —
    freshly synced tracks then don't show as 'on device'.
    """
    from app.services.devices import device_service
    device_service._cache.pop(devnode, None)
    await device_service.release_mount(devnode)


async def _update_sync_failures(op: _Op, *, record: bool) -> None:
    """Clear sync_failures for files that copied; record unreadable/untranscodable
    ones (only when the sync wasn't aborted, so a systemic failure such as a missing
    encoder doesn't blacklist healthy files). Non-fatal."""
    from app.services import sync_failures
    try:
        await sync_failures.clear(op._copied)
        if record:
            await sync_failures.record(op._bad_files)
    except Exception as exc:
        log.warning("sync_failures update failed: %s", exc)


class OperationService:
    def __init__(self) -> None:
        self._op: _Op | None = None
        self._lock = asyncio.Lock()

    def current(self) -> dict | None:
        return self._op.to_dict() if self._op else None

    def current_status(self) -> dict | None:
        """Like current() but omits the log array — used for the SSE stream."""
        if not self._op:
            return None
        d = self._op.to_dict()
        del d["log"]
        del d["failed"]
        return d

    def current_log(self, from_line: int = 0) -> dict:
        """Return log lines from `from_line` onwards for the active (or last) op."""
        if not self._op:
            return {"lines": [], "total": 0}
        lines = self._op.log
        return {"lines": lines[from_line:], "total": len(lines)}

    def cancel(self) -> str | None:
        """Request cancel of the running op. Returns an error message, or None on success.

        First call: SIGINT to the running gpod tool (graceful: it finishes the items in
        hand and saves) and no further batches/steps start. A second call sends SIGINT
        again, which gpod-utils treats as "quit now".
        """
        op = self._op
        if op is None or op.status != "running":
            return "No operation is running"
        if not op.cancellable:
            return f"This operation ({op.kind}) can't be cancelled safely — wait for it to finish"
        if not op.cancel_requested:
            op.cancel_requested = True
            op.current = "Cancelling…"
            op.log.append("Cancel requested — finishing the item(s) in progress, saving, then stopping")
            log.info("op %s: cancel requested", op.kind)
        proc = op._proc
        if proc is not None and proc.returncode is None:
            proc.send_signal(signal.SIGINT)
        return None

    def is_busy(self) -> bool:
        return self._op is not None and self._op.status == "running"

    async def run_delete(self, track_ids: list, mount: str, device_id: str = "", devnode: str = "") -> None:
        op = _Op("delete", len(track_ids))
        self._op = op
        asyncio.create_task(self._do_delete(op, track_ids, mount, device_id, devnode))

    async def run_sync(self, copy_paths: list[str], delete_ids: list, mount: str, device_id: str = "", copy_track_count: int | None = None, media_type: str = "music", ipod_db_id: int | None = None, devnode: str = "", playlist: dict | None = None, copy_groups: dict[str, list[str]] | None = None, skipped_known_bad: list[tuple[str, str]] | None = None) -> None:
        """copy_groups ({media_type: [paths]}) overrides copy_paths/media_type — used by
        auto-sync where one run mixes music/podcast/audiobook rules.
        skipped_known_bad: (path, reason) auto-sync left out via sync_failures — logged only."""
        if copy_groups:
            copy_paths = [p for paths in copy_groups.values() for p in paths]
        total = (copy_track_count if copy_track_count is not None else len(copy_paths)) + len(delete_ids)
        op = _Op("sync", total)
        self._op = op
        if skipped_known_bad:
            op.log.append(f"Skipping {len(skipped_known_bad)} file(s) that failed in an earlier sync and haven't changed since:")
            op.log.extend(f"  {p} — {reason}" for p, reason in skipped_known_bad)
        asyncio.create_task(self._do_sync(op, copy_paths, delete_ids, mount, device_id, media_type, ipod_db_id, devnode, playlist, copy_groups))

    async def _gpod_rm_batch(self, track_ids: list, mount: str, op: _Op) -> str | None:
        ids_str = list(dict.fromkeys(str(t) for t in track_ids))
        log.info("exec: IPOD_MOUNT_POINT=%s gpod-rm %s", mount, " ".join(ids_str))
        op.log.append(f"$ gpod-rm {' '.join(ids_str)}")
        if GPOD_DRY_RUN:
            log.info("[dry-run] skipping gpod-rm (%d tracks)", len(ids_str))
            op.log.append("[dry-run] skipped")
            return None
        env = {**os.environ, "IPOD_MOUNT_POINT": mount}
        proc = await _spawn(op, 
            "gpod-rm", *ids_str,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        batch_lines = []
        async for raw in proc.stdout:
            line = raw.decode().rstrip()
            batch_lines.append(line)
            op.log.append(line)
            if _PROGRESS_RE.match(line):
                m = _TITLE_ARTIST_RE.search(line)
                op.current = f"{m.group(2)} – {m.group(1)}" if m else line.split("->")[0].strip()
        await proc.wait()
        output = "\n".join(batch_lines)
        if output:
            log.debug("gpod-rm output:\n%s", output)
        if op.cancel_requested:
            return None   # stopped on request; the removals it committed stay
        if proc.returncode != 0:
            return output or f"gpod-rm exited {proc.returncode}"
        m = re.search(r'removed\s+(\d+)/(\d+)\s+items', output)
        if m:
            removed, total = int(m.group(1)), int(m.group(2))
            if removed != total:
                msg = f"gpod-rm partial: removed {removed}/{total} items"
                log.warning("%s\n%s", msg, output)
                return msg
        return None

    _LOSSLESS_ARGS    = ['--encoder', 'alac', '--disable-encoder-fallback']
    _PASSTHROUGH_ARGS: list[str] = []
    # ffmpeg 9.1 native aac (NMR coder), bundled statically in gpod-utils >= 1.6.0
    _LOSSY_ARGS       = ['--encoder', 'aac-ffmpeg', '--encoder-quality', 'cbr256', '--disable-encoder-fallback']
    # gpod-cp copies iPod-playable ALAC as-is; --transcode-lossless (gpod-utils >= 1.6.1) re-encodes it
    _FORCE_AAC_LOSSLESS_ARGS = _LOSSY_ARGS + ['--transcode-lossless']
    _NATIVE_ARGS      = ['--native-formats']   # gpod-utils ≥ 1.7.0: FLAC + Ogg Vorbis + Ogg Opus as-is

    async def _gpod_cp_batch(self, paths: list[str], mount: str, op: _Op, proc_offset: int = 0,
                              *, force_aac: bool = False, native_flac: bool = False, threads: int = 0,
                              media_type_args: list[str] = (), gen_waves: bool = False) -> tuple[str | None, int]:
        """Split paths by format and dispatch with the appropriate encoder.

        lossless (FLAC/WAV/…) → ALAC
        passthrough (MP3)      → copied as-is (no encoder args)
        lossy (AAC/OGG/…)     → AAC 256k (ffmpeg native encoder)
        force_aac=True         → lossless goes to AAC 256k too; MP3/AAC still copied as-is
        native_flac=True       → "native formats" (gpod-cp -L/--native-formats, gpod-utils ≥ 1.7.0;
                                 --native-flac is its alias): FLAC, Ogg Vorbis and Ogg Opus copied
                                 as-is, for firmware that plays them. Wins over force_aac. FLAC
                                 keeps ALAC (or AAC under force_aac) args for out-of-spec files
                                 gpod-cp still transcodes (>48 kHz, surround); Ogg/Opus get the
                                 AAC args, so a lossy source is never re-encoded to ALAC
        media_type_args        → e.g. ['--tracks-media-type', 'audiobook']
        gen_waves=True         → gpod-cp -G: seek-bar waveform per copied track (iPod WaveformDB)

        Returns (fatal_error, track_count). Individual failed tracks are not fatal —
        they land in op.failed and the remaining groups still run.
        """
        paths = list(dict.fromkeys(paths))
        lossless, flac, passthrough, ogg, lossy = [], [], [], [], []
        for p in paths:
            cls = _classify_audio_path(p)
            if cls == 'flac' and native_flac:
                flac.append(p)
            elif cls in ('lossless', 'flac'):
                lossless.append(p)
            elif cls == 'passthrough':
                passthrough.append(p)
            elif cls == 'ogg' and native_flac:
                ogg.append(p)
            else:
                lossy.append(p)
        lossless_args = self._FORCE_AAC_LOSSLESS_ARGS if force_aac else self._LOSSLESS_ARGS
        flac_args = (self._LOSSY_ARGS if force_aac else self._LOSSLESS_ARGS) + self._NATIVE_ARGS
        ogg_args = self._LOSSY_ARGS + self._NATIVE_ARGS

        total = 0
        for group, extra_args in (
            (lossless,    lossless_args),
            (flac,        flac_args),
            (passthrough, self._PASSTHROUGH_ARGS),
            (ogg,         ogg_args),
            (lossy,       self._LOSSY_ARGS),
        ):
            if not group or op.cancel_requested:
                continue
            fatal, n = await self._gpod_cp_exec(
                group, extra_args, mount, op, proc_offset + total,
                threads=threads, media_type_args=media_type_args, gen_waves=gen_waves,
            )
            total += n
            if fatal:
                return fatal, total
        return None, total

    async def _gpod_cp_exec(self, paths: list[str], extra_args: list[str], mount: str, op: _Op,
                             proc_offset: int = 0, *, threads: int = 0,
                             media_type_args: list[str] = (), gen_waves: bool = False) -> tuple[str | None, int]:
        """Execute gpod-cp with given extra args. Returns (fatal_error, track_count).

        gpod-cp skips a track it can't read, transcode or copy, keeps going and
        commits the rest — exit status only reflects the final iTunesDB write.
        Per-track failures are recorded in op.failed and are not fatal. Fatal:
        non-zero exit, a _CP_FATAL_MARKERS line, CP_FAIL_STREAK_LIMIT failures in
        a row, or tracks missing from the summary without a failure line. On a
        mid-run fatal gpod-cp gets SIGINT: it stops picking up new tracks and
        still writes the iTunesDB for what it already copied.
        """
        thread_args = ['--threads', str(threads)] if threads > 0 else []
        wave_args = ['-G'] if gen_waves else []
        all_flags = extra_args + thread_args + media_type_args + wave_args
        cmd_str = f"gpod-cp {' '.join(all_flags)} {' '.join(paths)}"
        log.info("exec: IPOD_MOUNT_POINT=%s %s", mount, cmd_str)
        op.log.append(f"$ {cmd_str}")
        if GPOD_DRY_RUN:
            log.info("[dry-run] skipping gpod-cp (%d path(s))", len(paths))
            op.log.append("[dry-run] skipped")
            return None, 0
        return await self._gpod_cp_run(paths, extra_args + thread_args + media_type_args + wave_args,
                                       mount, op, proc_offset)

    async def _gpod_cp_run(self, paths: list[str], args: list[str], mount: str, op: _Op,
                           proc_offset: int) -> tuple[str | None, int]:
        from app.services.waveforms import parse_summary
        env = {**os.environ, "IPOD_MOUNT_POINT": mount}
        proc = await _spawn(op, 
            "gpod-cp", *args, *paths,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )
        batch_lines = []
        batch_total = 0
        run_failed = 0
        fatal: str | None = None

        def stop(reason: str) -> None:
            nonlocal fatal
            if fatal is None:
                fatal = reason
                op.log.append(f"  ERROR: {reason} — stopping gpod-cp")
                if proc.returncode is None:
                    proc.send_signal(signal.SIGINT)

        async for raw in proc.stdout:
            line = raw.decode(errors="replace").rstrip()
            batch_lines.append(line)
            op.log.append(line)
            wave_counts = parse_summary(line)
            if wave_counts:
                op.add_wave_summary("copy", wave_counts)
            nm = _PROGRESS_NM_RE.match(line)
            if nm:
                n, batch_total = int(nm.group(1)), int(nm.group(2))
                op.processed = proc_offset + n
                m = _TITLE_ARTIST_RE.search(line)
                if m:
                    op.current = f"{m.group(2)} – {m.group(1)}"
                else:
                    path_part = line.split("->")[0].strip().split()[-1] if "->" in line else ""
                    op.current = os.path.basename(path_part) if path_part else line
            reason = None
            tm = _CP_TRACK_RE.match(line)
            if tm:
                src, rest = tm.group(1), _ETA_SUFFIX_RE.sub("", tm.group(2))
                if rest.startswith("{ } "):
                    # "{ } track err - …" (unreadable / transcode failed) or "{ } No such file or directory"
                    reason = rest[4:].strip()
                    if reason.startswith("track err"):
                        op._bad_files.append((src, reason))
                elif "ipod_path=N/A }" in rest:
                    # file copy to the iPod failed
                    reason = rest.split("ipod_path=N/A }", 1)[1].strip() or "copy failed"
                else:
                    reason = None  # copied, or "*** DUPL ***" (already on the iPod)
                if reason is None:
                    op._fail_streak = 0
                    op._copied.append(src)
                else:
                    run_failed += 1
                    op._fail_streak += 1
                    op.failed.append({"path": src, "reason": reason})
                    if op._fail_streak >= CP_FAIL_STREAK_LIMIT:
                        stop(f"{op._fail_streak} tracks failed in a row")
            for marker in _CP_FATAL_MARKERS:
                if marker in line:
                    stop(f"{reason} ({os.path.basename(tm.group(1))})" if reason else line.strip())
                    break
        await proc.wait()
        output = "\n".join(batch_lines)
        if output:
            log.debug("gpod-cp output:\n%s", output)
        if op.cancel_requested:
            return None, batch_total      # stopped on request; what it copied is committed
        if fatal:
            log.error("gpod-cp aborted: %s", fatal)
            return fatal, batch_total
        if proc.returncode != 0:
            tail = "\n".join(batch_lines[-5:])
            return tail or f"gpod-cp exited {proc.returncode}", batch_total
        # "N/M items (size)  dupl=D" — duplicates count as success; failed tracks
        # were reported per line above. Anything else unaccounted is unexplained.
        m = re.search(r'(\d+)/(\d+)\s+items.*?dupl=(\d+)', output)
        if m:
            added, total, dupl = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if batch_total == 0:
                batch_total = total
            if added + dupl + run_failed < total:
                msg = f"gpod-cp partial: copied {added + dupl}/{total} items ({dupl} duplicate(s), {run_failed} failed)"
                log.warning("%s\n%s", msg, output)
                return msg, batch_total
            if run_failed:
                log.warning("gpod-cp: %d/%d track(s) failed, continuing", run_failed, total)
        return None, batch_total

    async def _do_delete(self, op: _Op, track_ids: list, mount: str, device_id: str = "", devnode: str = "") -> None:
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                await _backup_itunesdb(mount, device_id, op)
                track_ids = sorted(track_ids, key=lambda x: int(x), reverse=True)
                i = 0
                while i < len(track_ids) and not op.cancel_requested:
                    batch = track_ids[i:i + BATCH_SIZE]
                    err = await self._gpod_rm_batch(batch, mount, op)
                    op.processed += len(batch)
                    if err:
                        op.status = "error"
                        op.error = err
                        log.error("gpod-rm batch failed: %s", err)
                        if device_id:
                            _save_op_history(op, device_id)
                        return
                    i += BATCH_SIZE
                op.status = "done"
                op.current = ""
                log.info("Delete done: %d tracks", op.total)
                if device_id:
                    _save_op_history(op, device_id)
        finally:
            if devnode:
                await _finish_device_op(devnode)

    async def _gpod_rating_sync(self, mount: str, op: _Op, lib: dict | None = None) -> dict | None:
        """Run gpod-ls then apply stored DB ratings to iPod tracks that need updating.

        Returns the library it used (fetched or passed in) so later post-sync
        steps (played sync) can reuse it instead of running gpod-ls again.
        """
        import aiosqlite
        from app.services.db import DB_PATH
        from app.services.gpod import fetch_library
        from app.services.ratings import ipod_rating_to_stars
        from app.services.track_key import lib_track_key as _ltk

        # Skip the expensive gpod-ls entirely when no ratings are stored
        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute('SELECT COUNT(*) FROM ipod_track_ratings') as cur:
                if (await cur.fetchone())[0] == 0:
                    return lib

        if lib is None:
            op.current = "Rating sync: reading library…"
            op.log.append("$ gpod-ls  # rating sync")
            try:
                lib = await fetch_library(mount)
            except Exception as exc:
                log.warning("rating sync: gpod-ls failed, skipping: %s", exc)
                op.log.append(f"  WARN: rating sync skipped ({exc})")
                return None

        # Build {track_key -> (id, current_stars)} from fresh library
        track_map: dict[str, tuple[int, int]] = {}
        for artist in lib.get('artists', []):
            artist_name = artist['name']
            for album in artist.get('albums', []):
                album_name = album['name']
                for track in album.get('tracks', []):
                    key = _ltk(track, artist_name, album_name)
                    track_map[key] = (track['id'], ipod_rating_to_stars(track.get('rating') or 0))

        if not track_map:
            return lib

        keys = list(track_map.keys())
        async with aiosqlite.connect(DB_PATH) as db:
            placeholders = ','.join('?' * len(keys))
            async with db.execute(
                f'SELECT track_key, rating FROM ipod_track_ratings WHERE track_key IN ({placeholders})',
                keys,
            ) as cur:
                stored = {row[0]: row[1] for row in await cur.fetchall()}

        # Group by rating value; only update tracks where stored rating > current iPod rating
        by_rating: dict[int, list[int]] = {}
        for key, stored_stars in stored.items():
            if key not in track_map:
                continue
            track_id, current_stars = track_map[key]
            if stored_stars > 0 and stored_stars > current_stars:
                by_rating.setdefault(stored_stars, []).append(track_id)

        if not by_rating:
            log.info("rating sync: no tracks need rating update")
            op.log.append("  rating sync: nothing to update")
            return lib

        total = sum(len(ids) for ids in by_rating.values())
        log.info("rating sync: applying ratings to %d track(s)", total)

        for stars, track_ids in sorted(by_rating.items()):
            ids_str = [str(i) for i in track_ids]
            op.current = f"Rating sync: {stars}★ × {len(track_ids)}"
            op.log.append(f"$ gpod-tag --rating {stars} {' '.join(ids_str)}")
            if GPOD_DRY_RUN:
                op.log.append("[dry-run] skipped")
                continue
            env = {**os.environ, "IPOD_MOUNT_POINT": mount}
            proc = await _spawn(op, 
                "gpod-tag", "--rating", str(stars), *ids_str,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            async for raw in proc.stdout:
                op.log.append(raw.decode().rstrip())
            await proc.wait()
            if proc.returncode != 0:
                log.warning("gpod-tag --rating %d exited %d", stars, proc.returncode)
            else:
                log.info("gpod-tag --rating %d applied to %d track(s)", stars, len(track_ids))
        return lib

    async def _sync_gen_waves(self, op: _Op, ipod_db_id: int | None, device_id: str) -> bool:
        """Pass gpod-cp -G? Only when this iPod opted in (device settings) and the
        installed gpod-utils can generate waveforms. Never fails the sync."""
        from app.services.ipod_db import get_ipod_waveforms
        from app.services.waveforms import gpod_supports_waveforms
        try:
            if not await get_ipod_waveforms(ipod_db_id, uuid=device_id or None):
                return False
            if not await gpod_supports_waveforms("gpod-cp"):
                op.log.append("Seek bar waveforms are on for this iPod, but the installed gpod-cp "
                              "can't make them (needs gpod-utils with --waveforms-generate) — copying without")
                return False
            return True
        except Exception as exc:
            log.warning("waveform setting lookup failed, copying without -G: %s", exc)
            return False

    async def _gpod_played_sync(self, mount: str, op: _Op, lib: dict | None = None) -> None:
        """Mark podcasts played elsewhere as played on the iPod (gpod-tag --playcount).

        Device podcast episodes with a local playcount of 0 whose track key has a
        positive playcount in ipod_track_playcounts (fed by other devices and the
        Plex import) get the stored count — which also clears the iPod's unplayed
        bullet. Requires gpod-utils with `gpod-tag -p`; non-fatal on failure.
        """
        import aiosqlite
        from app.services.db import DB_PATH
        from app.services.gpod import fetch_library
        from app.services.track_key import lib_track_key as _ltk

        async with aiosqlite.connect(DB_PATH) as db:
            async with db.execute('SELECT COUNT(*) FROM ipod_track_playcounts WHERE playcount > 0') as cur:
                if (await cur.fetchone())[0] == 0:
                    return

        if lib is None:
            op.current = "Played sync: reading library…"
            op.log.append("$ gpod-ls  # played sync")
            try:
                lib = await fetch_library(mount)
            except Exception as exc:
                log.warning("played sync: gpod-ls failed, skipping: %s", exc)
                op.log.append(f"  WARN: played sync skipped ({exc})")
                return

        # Unplayed podcast episodes on the device, keyed like everything else
        unplayed: dict[str, int] = {}
        for artist in lib.get('artists', []):
            for album in artist.get('albums', []):
                for track in album.get('tracks', []):
                    if track.get('mediatype') != 'podcast' or (track.get('playcount') or 0) > 0:
                        continue
                    unplayed[_ltk(track, artist['name'], album['name'])] = track['id']

        if not unplayed:
            return

        keys = list(unplayed.keys())
        by_count: dict[int, list[int]] = {}
        async with aiosqlite.connect(DB_PATH) as db:
            placeholders = ','.join('?' * len(keys))
            async with db.execute(
                f'SELECT track_key, playcount FROM ipod_track_playcounts '
                f'WHERE playcount > 0 AND track_key IN ({placeholders})',
                keys,
            ) as cur:
                for key, count in await cur.fetchall():
                    by_count.setdefault(int(count), []).append(unplayed[key])

        if not by_count:
            return

        total = sum(len(ids) for ids in by_count.values())
        log.info("played sync: marking %d podcast episode(s) as played", total)

        for count, track_ids in sorted(by_count.items()):
            ids_str = [str(i) for i in track_ids]
            op.current = f"Played sync: {len(track_ids)} episode(s)"
            op.log.append(f"$ gpod-tag --playcount {count} {' '.join(ids_str)}")
            if GPOD_DRY_RUN:
                op.log.append("[dry-run] skipped")
                continue
            env = {**os.environ, "IPOD_MOUNT_POINT": mount}
            proc = await _spawn(op, 
                "gpod-tag", "--playcount", str(count), *ids_str,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            async for raw in proc.stdout:
                op.log.append(raw.decode().rstrip())
            await proc.wait()
            if proc.returncode != 0:
                log.warning("gpod-tag --playcount %d exited %d (gpod-utils with -p support required)", count, proc.returncode)
                op.log.append("  WARN: gpod-tag --playcount failed — gpod-utils with -p support required")
            else:
                log.info("gpod-tag --playcount %d applied to %d episode(s)", count, len(track_ids))

    async def _run_gpod_playlist(self, mount: str, op: _Op, args: list[str]) -> str | None:
        """Run gpod-playlist -M <mount> <args>. Returns error string or None."""
        cmd_str = f"gpod-playlist -M {mount} {' '.join(args)}"
        log.info("exec: %s", cmd_str)
        op.log.append(f"$ {cmd_str}")
        if GPOD_DRY_RUN:
            log.info("[dry-run] skipping gpod-playlist")
            op.log.append("[dry-run] skipped")
            return None
        try:
            proc = await _spawn(op, 
                "gpod-playlist", "-M", mount, *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError:
            return "gpod-playlist not found — gpod-utils >= 1.5.0 required"
        async for raw in proc.stdout:
            op.log.append(raw.decode().rstrip())
        await proc.wait()
        if proc.returncode != 0:
            return f"gpod-playlist exited {proc.returncode}"
        return None

    async def _gpod_playlist_sync(self, mount: str, op: _Op, playlist: dict, lib: dict) -> None:
        """Create/replace an iPod playlist from track keys resolved against a fresh library.

        playlist = {"name": str, "track_keys": [[candidate_key, ...], ...]} — one candidate
        list per member, in playlist order; the first key that resolves wins. Non-fatal:
        failures are logged as warnings and the sync op still completes.
        """
        from app.services.track_key import track_key as _tk

        name = (playlist.get("name") or "").strip()
        track_keys = playlist.get("track_keys") or []
        if not name or not track_keys:
            return

        for pl in lib.get("playlists", []):
            if pl["name"] == name and pl["smartpl"]:
                log.warning("playlist sync: '%s' is a smart playlist on the iPod — skipped", name)
                op.log.append(f"  WARN: '{name}' is a smart playlist on the iPod — playlist sync skipped")
                return
        exists = any(pl["name"] == name for pl in lib.get("playlists", []))

        # key → fs-form ipod path (gpod-playlist expects /iPod_Control/... not :iPod_Control:...)
        path_map: dict[str, str] = {}
        for artist in lib.get('artists', []):
            artist_name = artist['name']
            for album in artist.get('albums', []):
                album_name = album['name']
                for track in album.get('tracks', []):
                    fs_path = (track.get('ipod_path') or '').replace(':', '/')
                    if not fs_path:
                        continue
                    artist_tag = track.get('artist') or artist_name
                    nr, dnr, title = track.get('track_nr'), track.get('disc_nr'), track.get('title', '')
                    path_map.setdefault(_tk(artist_tag, album_name, nr, dnr, title), fs_path)
                    if artist_tag != artist_name:
                        path_map.setdefault(_tk(artist_name, album_name, nr, dnr, title), fs_path)

        paths: list[str] = []
        seen: set[str] = set()
        missing = 0
        for candidates in track_keys:
            fs_path = next((path_map[k] for k in candidates if k in path_map), None)
            if fs_path is None:
                missing += 1
            elif fs_path not in seen:
                seen.add(fs_path)
                paths.append(fs_path)

        op.current = f"Playlist: updating '{name}'…"
        err = await self._run_gpod_playlist(mount, op, ["-p", name, "-C"] if exists else ["-c", name])
        if err:
            log.warning("playlist sync '%s' failed: %s", name, err)
            op.log.append(f"  WARN: playlist sync failed ({err})")
            return
        i = 0
        while i < len(paths):
            batch = paths[i:i + 200]
            err = await self._run_gpod_playlist(mount, op, ["-p", name, "-a", *batch])
            if err:
                log.warning("playlist sync '%s' failed: %s", name, err)
                op.log.append(f"  WARN: playlist sync failed ({err})")
                return
            i += 200
        summary = f"playlist '{name}': {len(paths)} track(s)" + (f", {missing} unresolved" if missing else "")
        log.info("playlist sync: %s", summary)
        op.log.append(f"  {summary}")

    async def _smart_playlist_refresh(self, mount: str, op: _Op) -> None:
        """Refresh all smart playlists on the device (gpod-playlist -U).

        The iPod displays the member list stored in iTunesDB rather than
        evaluating rules itself, so members must be recomputed after any
        library change. Non-fatal.
        """
        op.current = "Refreshing smart playlists…"
        err = await self._run_gpod_playlist(mount, op, ["-U"])
        if err:
            log.warning("smart playlist refresh failed: %s", err)
            op.log.append(f"  WARN: smart playlist refresh failed ({err})")

    async def run_playlist_delete(self, mount: str, name: str, device_id: str = "", devnode: str = "") -> None:
        op = _Op("playlist_delete", 0)
        self._op = op
        asyncio.create_task(self._do_playlist_delete(op, mount, name, device_id, devnode))

    async def _do_playlist_delete(self, op: _Op, mount: str, name: str, device_id: str = "", devnode: str = "") -> None:
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                await _backup_itunesdb(mount, device_id, op)
                op.current = f"Deleting playlist '{name}'"
                err = await self._run_gpod_playlist(mount, op, ["-d", name])
                if err:
                    op.status = "error"
                    op.error = err
                    log.error("playlist delete '%s' failed: %s", name, err)
                    return
                op.status = "done"
                op.current = ""
                log.info("playlist '%s' deleted from device", name)
        finally:
            if device_id:
                _save_op_history(op, device_id)
            if devnode:
                await _finish_device_op(devnode)

    async def run_playlist_edit(self, mount: str, name: str, add_paths: list[str] = (), remove_paths: list[str] = (),
                                create: bool = False, device_id: str = "", devnode: str = "") -> None:
        op = _Op("playlist_edit", 0)
        self._op = op
        asyncio.create_task(self._do_playlist_edit(op, mount, name, list(add_paths), list(remove_paths), create, device_id, devnode))

    async def _do_playlist_edit(self, op: _Op, mount: str, name: str, add_paths: list[str], remove_paths: list[str],
                                create: bool, device_id: str = "", devnode: str = "") -> None:
        """Add/remove tracks on a regular device playlist (gpod-playlist -a / -r)."""
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                await _backup_itunesdb(mount, device_id, op)
                op.current = f"Updating playlist '{name}'"
                if create:
                    err = await self._run_gpod_playlist(mount, op, ["-c", name])
                    if err:
                        op.status = "error"
                        op.error = err
                        return
                for flag, raw_paths in (("-r", remove_paths), ("-a", add_paths)):
                    # gpod-playlist expects fs-form paths; gpod-ls emits colon form
                    paths = [p.replace(":", "/") for p in raw_paths if p]
                    i = 0
                    while i < len(paths):
                        err = await self._run_gpod_playlist(mount, op, ["-p", name, flag, *paths[i:i + 200]])
                        if err:
                            op.status = "error"
                            op.error = err
                            log.error("playlist edit '%s' failed: %s", name, err)
                            return
                        i += 200
                op.status = "done"
                op.current = ""
                log.info("playlist '%s' updated: +%d / -%d track(s)", name, len(add_paths), len(remove_paths))
        finally:
            if device_id:
                _save_op_history(op, device_id)
            if devnode:
                await _finish_device_op(devnode)

    async def run_smart_playlist_apply(self, mount: str, spec: dict, device_id: str = "", devnode: str = "") -> None:
        op = _Op("smart_playlist", 0)
        self._op = op
        asyncio.create_task(self._do_smart_playlist_apply(op, mount, spec, device_id, devnode))

    async def _do_smart_playlist_apply(self, op: _Op, mount: str, spec: dict, device_id: str = "", devnode: str = "") -> None:
        """Write a smart playlist to the iPod: delete any same-name playlist,
        then create it with real SPL rules (gpod-playlist -c <name> -S)."""
        from app.services import smart_playlists as spl
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                await _backup_itunesdb(mount, device_id, op)
                name = spec["name"]
                op.current = f"Smart playlist: '{name}'"
                args, dropped = spl.to_gpod_args(spec)
                for rule in dropped:
                    msg = f"rule not representable on iPod, skipped: {rule.get('field')} {rule.get('op')} {rule.get('value')}"
                    log.warning("smart playlist '%s': %s", name, msg)
                    op.log.append(f"  WARN: {msg}")

                # Delete an existing playlist with this name (smart or regular);
                # failure just means it didn't exist.
                await self._run_gpod_playlist(mount, op, ["-d", name])

                err = await self._run_gpod_playlist(mount, op, args)
                if err:
                    op.status = "error"
                    op.error = err
                    log.error("smart playlist apply '%s' failed: %s", name, err)
                    return

                op.status = "done"
                op.current = ""
                log.info("smart playlist '%s' written to device", name)
        finally:
            if device_id:
                _save_op_history(op, device_id)
            if devnode:
                await _finish_device_op(devnode)

    @staticmethod
    def _log_failed_tracks(op: _Op) -> None:
        if not op.failed:
            return
        op.log.append(f"WARN: {len(op.failed)} track(s) could not be copied and were skipped:")
        op.log.extend(f"  {f['path']} — {f['reason']}" for f in op.failed)

    async def _do_sync(self, op: _Op, copy_paths: list[str], delete_ids: list, mount: str, device_id: str = "", media_type: str = "music", ipod_db_id: int | None = None, devnode: str = "", playlist: dict | None = None, copy_groups: dict[str, list[str]] | None = None) -> None:
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            force_aac, threads, native_flac = await _load_sync_settings(ipod_db_id=ipod_db_id)
            groups = list(copy_groups.items()) if copy_groups else [(media_type, copy_paths)]
            gen_waves = await self._sync_gen_waves(op, ipod_db_id, device_id) if any(p for _, p in groups) else False
            async with self._lock:
                await _backup_itunesdb(mount, device_id, op)
                # Delete highest IDs first so lower IDs don't shift after each batch commit
                delete_ids = sorted(delete_ids, key=lambda x: int(x), reverse=True)
                i = 0
                while i < len(delete_ids) and not op.cancel_requested:
                    batch = delete_ids[i:i + BATCH_SIZE]
                    err = await self._gpod_rm_batch(batch, mount, op)
                    op.processed += len(batch)
                    if err:
                        op.status = "error"
                        op.error = err
                        log.error("gpod-rm batch failed: %s", err)
                        return
                    i += BATCH_SIZE

                copy_offset = 0
                for group_mt, group_paths in groups:
                    media_type_args = ['--tracks-media-type', group_mt] if group_mt in ('audiobook', 'podcast') else []
                    i = 0
                    while i < len(group_paths) and not op.cancel_requested:
                        batch = group_paths[i:i + BATCH_SIZE]
                        err, batch_tracks = await self._gpod_cp_batch(
                            batch, mount, op, proc_offset=len(delete_ids) + copy_offset,
                            force_aac=force_aac, native_flac=native_flac, threads=threads,
                            media_type_args=media_type_args, gen_waves=gen_waves,
                        )
                        copy_offset += batch_tracks
                        op.processed = len(delete_ids) + copy_offset
                        if err:
                            op.status = "error"
                            op.error = err
                            log.error("gpod-cp batch failed: %s", err)
                            self._log_failed_tracks(op)
                            await _update_sync_failures(op, record=False)
                            if device_id:
                                _save_op_history(op, device_id)
                            return
                        i += BATCH_SIZE

                self._log_failed_tracks(op)
                if op.cancel_requested:
                    # Stopped on request: what was copied is committed; skip playlist/rating/
                    # played/smart-playlist steps (each would be another gpod tool run).
                    await _update_sync_failures(op, record=False)
                    op.log.append(f"Sync cancelled — {op.processed} of {op.total} done; "
                                  "playlist, rating and smart playlist steps skipped")
                    op.status = "done"        # reported as 'cancelled' (apply_cancel)
                    op.current = ""
                    if device_id:
                        _save_op_history(op, device_id)
                    return
                await _update_sync_failures(op, record=True)

                lib = None
                if playlist:
                    from app.services.gpod import fetch_library
                    op.current = "Playlist sync: reading library…"
                    op.log.append("$ gpod-ls  # playlist sync")
                    try:
                        lib = await fetch_library(mount)
                    except Exception as exc:
                        log.warning("playlist sync: gpod-ls failed, skipping: %s", exc)
                        op.log.append(f"  WARN: playlist sync skipped ({exc})")
                    if lib is not None:
                        await self._gpod_playlist_sync(mount, op, playlist, lib)

                lib = (await self._gpod_rating_sync(mount, op, lib=lib)) or lib
                await self._gpod_played_sync(mount, op, lib=lib)
                await self._smart_playlist_refresh(mount, op)
                wave_line = op.wave_summary_line()
                if wave_line:
                    op.log.append(wave_line)

                op.status = "done"
                op.current = ""
                log.info("Sync done: deleted %d, copied %d path(s), %d track(s) failed",
                         len(delete_ids), len(copy_paths), len(op.failed))
                if device_id:
                    _save_op_history(op, device_id)
        finally:
            if devnode:
                await _finish_device_op(devnode)


    # ── gpod-verify ──────────────────────────────────────────────────

    async def run_verify(self, mode: str, mount: str, device_id: str = "", devnode: str = "") -> None:
        op = _Op("verify", 0)
        self._op = op
        asyncio.create_task(self._do_verify(op, mode, mount, device_id, devnode))

    async def _do_verify(self, op: _Op, mode: str, mount: str, device_id: str, devnode: str = "") -> None:
        try:
            if mode != "check" and _fail_if_read_only(op, mount, device_id):
                return
            flag = {"add": "--add", "delete": "--delete", "waveforms": "-G"}.get(mode)
            cmd = ["gpod-verify", "-M", mount] + ([flag] if flag else [])
            if mode == "waveforms":
                from app.services.waveforms import gpod_supports_waveforms
                if not await gpod_supports_waveforms("gpod-verify"):
                    op.status = "error"
                    op.error = "Installed gpod-verify can't make waveforms (needs gpod-utils with --waveforms-generate)"
                    op.log.append(op.error)
                    if device_id:
                        _save_op_history(op, device_id)
                    return
            log.info("exec: %s", " ".join(cmd))
            op.log.append(f"$ {' '.join(cmd)}")
            async with self._lock:
                if mode in ("add", "delete"):  # only --add/--delete modify the iTunesDB (-G never does)
                    await _backup_itunesdb(mount, device_id, op)
                if GPOD_DRY_RUN:
                    op.log.append("[dry-run] skipped")
                    op.status = "done"
                    if device_id:
                        _save_op_history(op, device_id)
                    return
                try:
                    proc = await _spawn(op, 
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    async for raw in proc.stdout:
                        line = raw.decode(errors="replace").rstrip()
                        op.log.append(line)
                        op.current = line
                        # -G progress: "waveforms: generating N", then "waveforms: generated i / N" every 100
                        m = _WAVE_GEN_RE.match(line)
                        if m:
                            if m.group(1):
                                op.processed, op.total = int(m.group(1)), int(m.group(2))
                            else:
                                op.total = int(m.group(2))
                            op.current = f"Waveforms {op.processed}/{op.total}"
                    await proc.wait()
                    if op.cancel_requested:
                        op.status = "done"    # reported as 'cancelled'; gpod-verify saved what it finished
                        op.current = ""
                    elif proc.returncode != 0:
                        op.status = "error"
                        op.error = f"gpod-verify exited {proc.returncode}"
                    else:
                        op.status = "done"
                        op.current = ""
                except Exception as exc:
                    op.status = "error"
                    op.error = str(exc)
                finally:
                    if device_id:
                        _save_op_history(op, device_id)
        finally:
            if devnode:
                await _finish_device_op(devnode)

    # ── Initialize blank iPod (gpod-cp -I) ───────────────────────────

    async def run_init_ipod(self, mount: str, device_id: str = "", devnode: str = "") -> None:
        op = _Op("init_ipod", 0)
        self._op = op
        asyncio.create_task(self._do_init_ipod(op, mount, device_id, devnode))

    async def _do_init_ipod(self, op: _Op, mount: str, device_id: str, devnode: str = "") -> None:
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                from app.services.ipod import (SYSINFO_EXTENDED, checksum_ipod_name,
                                               ensure_sysinfo_extended)
                msg = await ensure_sysinfo_extended(devnode, mount)
                if msg:
                    op.log.append(msg)
                # Without SysInfoExtended libgpod writes no iTunesDB checksum,
                # and an iPod classic then shows 0 songs: don't initialize it so.
                if not (Path(mount) / SYSINFO_EXTENDED).exists():
                    model = await checksum_ipod_name(devnode) if devnode else None
                    if model:
                        op.status = "error"
                        op.error = (f"Couldn't read this {model}'s SysInfoExtended, which its "
                                    "music database checksum needs (without it the iPod shows "
                                    "0 songs). Reconnect it and initialize again.")
                        op.log.append(op.error)
                        return
                cmd = ["gpod-cp", "-M", mount, "-I"]
                op.current = "Initializing iPod…"
                log.info("exec: %s", " ".join(cmd))
                op.log.append(f"$ {' '.join(cmd)}")
                if GPOD_DRY_RUN:
                    op.log.append("[dry-run] skipped")
                    op.status = "done"
                    return
                try:
                    proc = await _spawn(op, 
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    out, _ = await proc.communicate()
                    for line in out.decode(errors="replace").splitlines():
                        op.log.append(line)
                    if proc.returncode != 0:
                        op.status = "error"
                        op.error = f"gpod-cp -I exited {proc.returncode}"
                        return
                except FileNotFoundError:
                    op.status = "error"
                    op.error = "gpod-cp not found"
                    return
                # Flip DeviceInfo to a real iPod while the mount ref is still held
                from app.services.devices import device_service
                await device_service.mark_ipod_initialized(devnode)
                op.status = "done"
                op.current = ""
                log.info("iPod initialized at %s", mount)
        finally:
            if device_id:
                _save_op_history(op, device_id)
            if devnode:
                await _finish_device_op(devnode)

    # ── Rename device (master playlist name = iPod name) ────────────

    async def run_rename_device(self, mount: str, old_name: str, new_name: str,
                                device_id: str = "", devnode: str = "") -> None:
        op = _Op("rename_device", 0)
        self._op = op
        asyncio.create_task(self._do_rename_device(op, mount, old_name, new_name, device_id, devnode))

    async def _do_rename_device(self, op: _Op, mount: str, old_name: str, new_name: str,
                                device_id: str, devnode: str = "") -> None:
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                await _backup_itunesdb(mount, device_id, op)
                op.current = f"Renaming iPod to '{new_name}'"
                err = await self._run_gpod_playlist(mount, op, ["-p", old_name, "-R", new_name])
                if err:
                    op.status = "error"
                    op.error = err
                    log.error("rename device '%s' -> '%s' failed: %s", old_name, new_name, err)
                    return
                op.status = "done"
                op.current = ""
                log.info("iPod renamed: '%s' -> '%s'", old_name, new_name)
        finally:
            if device_id:
                _save_op_history(op, device_id)
            if devnode:
                await _finish_device_op(devnode)

    # ── iTunesDB restore ─────────────────────────────────────────────

    async def run_restore_itunesdb(self, mount: str, name: str, device_id: str = "", devnode: str = "") -> None:
        op = _Op("restore_db", 0)
        self._op = op
        asyncio.create_task(self._do_restore_itunesdb(op, mount, name, device_id, devnode))

    async def _do_restore_itunesdb(self, op: _Op, mount: str, name: str, device_id: str, devnode: str = "") -> None:
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                op.current = f"Restoring iTunesDB from {name}"
                op.log.append(f"restore iTunesDB <- {name}")
                # Snapshot the current DB so the restore itself is undoable
                await _backup_itunesdb(mount, device_id, op)
                if GPOD_DRY_RUN:
                    op.log.append("[dry-run] skipped")
                    op.status = "done"
                    return
                try:
                    await asyncio.to_thread(_restore_itunesdb_sync, mount, device_id, name)
                    op.status = "done"
                    op.current = ""
                    op.log.append("  iTunesDB restored")
                    log.info("iTunesDB restored from %s", name)
                except Exception as exc:
                    op.status = "error"
                    op.error = f"restore failed: {exc}"
                    log.error("iTunesDB restore from %s failed: %s", name, exc)
        finally:
            if device_id:
                _save_op_history(op, device_id)
            if devnode:
                await _finish_device_op(devnode)

    # ── Filesystem check (fsck) ──────────────────────────────────────

    async def run_check_fs(self, devnode: str, fstype_raw: str, device_id: str = "") -> None:
        op = _Op("check_fs", 0)
        self._op = op
        asyncio.create_task(self._do_check_fs(op, devnode, fstype_raw, device_id))

    async def _do_check_fs(self, op: _Op, devnode: str, fstype_raw: str, device_id: str) -> None:
        from app.services.devices import device_service
        # Device is unmounted on entry (on-demand mount model).
        # Detach from tracking so the poll loop cannot auto-mount during fsck.
        saved: dict | None = None
        async with self._lock:
            try:
                saved = await device_service.detach_for_fsck(devnode)

                if fstype_raw in ("hfsplus", "hfs"):
                    cmd = ["fsck.hfsplus", "-f", devnode]
                elif fstype_raw in ("vfat", "msdos"):
                    cmd = ["fsck.vfat", "-a", devnode]
                else:
                    op.status = "error"
                    op.error = f"No fsck tool for filesystem type: {fstype_raw}"
                    await device_service.reattach_without_mount(devnode, saved)
                    saved = None
                    return

                op.log.append(f"$ {' '.join(cmd)}")
                try:
                    proc = await _spawn(op, 
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                except FileNotFoundError:
                    msg = f"Command not found: {cmd[0]} — install the required package in the container"
                    op.log.append(msg)
                    op.status = "error"
                    op.error = msg
                    await device_service.reattach_without_mount(devnode, saved)
                    saved = None
                    return

                async def _drain(stream):
                    lines = []
                    async for raw in stream:
                        lines.append(raw.decode().rstrip())
                    return lines

                stdout_lines, stderr_lines = await asyncio.gather(
                    _drain(proc.stdout), _drain(proc.stderr)
                )
                await proc.wait()

                for line in stdout_lines:
                    op.log.append(line)
                for line in stderr_lines:
                    if line:
                        op.log.append(line)
                if stderr_lines:
                    op.current = stderr_lines[-1]
                elif stdout_lines:
                    op.current = stdout_lines[-1]

                op.log.append(f"Exit code: {proc.returncode}")
                op.current = ""

                await device_service.reattach_without_mount(devnode, saved)
                saved = None
                op.status = "done"
            except Exception as exc:
                msg = str(exc)
                op.log.append(f"Error: {msg}")
                op.status = "error"
                op.error = msg
                if saved:
                    try:
                        await device_service.reattach_without_mount(devnode, saved)
                    except Exception:
                        pass
            finally:
                if device_id:
                    _save_op_history(op, device_id)

    # ── WALKMAN operations (cp/rm via shutil) ────────────────────────

    async def run_walkman_delete(self, track_db_ids: list[int], mount: str,
                                  walkman_db_id: int, device_id: str = "", devnode: str = "") -> None:
        op = _Op("delete", len(track_db_ids))
        self._op = op
        asyncio.create_task(self._do_walkman_delete(op, track_db_ids, mount, walkman_db_id, device_id, devnode))

    async def run_walkman_sync(self, copy_paths: list[str], delete_db_ids: list[int],
                                mount: str, music_path: str, walkman_db_id: int,
                                device_id: str = "", copy_track_count: int | None = None,
                                devnode: str = "") -> None:
        total = (copy_track_count if copy_track_count is not None else len(copy_paths)) + len(delete_db_ids)
        op = _Op("sync", total)
        self._op = op
        asyncio.create_task(self._do_walkman_sync(
            op, copy_paths, delete_db_ids, mount, music_path, walkman_db_id, device_id, devnode))

    async def _do_walkman_delete(self, op: _Op, track_db_ids: list[int], mount: str,
                                   walkman_db_id: int, device_id: str, devnode: str = "") -> None:
        import aiosqlite
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                mount_path = Path(mount)
                async with aiosqlite.connect(_DB_PATH) as db:
                    placeholders = ','.join('?' * len(track_db_ids))
                    async with db.execute(
                        f'SELECT id, path FROM walkman_tracks WHERE id IN ({placeholders}) AND device_id=?',
                        (*track_db_ids, walkman_db_id),
                    ) as cur:
                        rows = await cur.fetchall()

                for row_id, rel_path in rows:
                    full = mount_path / rel_path
                    op.log.append(f"$ rm {full}")
                    try:
                        await asyncio.to_thread(os.remove, str(full))
                        # Remove empty parent dirs up to music root (best-effort)
                        try:
                            parent = full.parent
                            while parent != mount_path and not any(parent.iterdir()):
                                parent.rmdir()
                                parent = parent.parent
                        except OSError:
                            pass
                    except FileNotFoundError:
                        op.log.append(f"  WARN: already gone: {full}")
                    except Exception as exc:
                        op.status = "error"
                        op.error = str(exc)
                        log.error("rm failed for %s: %s", full, exc)
                        if device_id:
                            _save_op_history(op, device_id)
                        return
                    op.processed += 1
                    op.current = full.name

                async with aiosqlite.connect(_DB_PATH) as db:
                    placeholders = ','.join('?' * len(track_db_ids))
                    await db.execute(
                        f'DELETE FROM walkman_tracks WHERE id IN ({placeholders}) AND device_id=?',
                        (*track_db_ids, walkman_db_id),
                    )
                    async with db.execute(
                        'SELECT COUNT(*) FROM walkman_tracks WHERE device_id=?', (walkman_db_id,)
                    ) as cur:
                        count = (await cur.fetchone())[0]
                    await db.execute(
                        'UPDATE walkman_devices SET track_count=? WHERE id=?', (count, walkman_db_id)
                    )
                    await db.commit()

                from app.services.devices import device_service as _ds
                _ds.invalidate_walkman_cache(walkman_db_id)

                op.status = "done"
                op.current = ""
                log.info("WALKMAN delete done: %d tracks", op.total)
                if device_id:
                    _save_op_history(op, device_id)
        finally:
            if devnode:
                await _finish_device_op(devnode)

    async def _do_walkman_sync(self, op: _Op, copy_paths: list[str], delete_db_ids: list[int],
                                 mount: str, music_path: str, walkman_db_id: int, device_id: str,
                                 devnode: str = "") -> None:
        import aiosqlite
        try:
            if _fail_if_read_only(op, mount, device_id):
                return
            async with self._lock:
                mount_path = Path(mount)
                music_dir = mount_path / music_path

                # Fetch source roots for computing dest paths
                async with aiosqlite.connect(_DB_PATH) as db:
                    async with db.execute('SELECT path FROM sources') as cur:
                        source_roots = [row[0] for row in await cur.fetchall()]

                # 1. Delete
                if delete_db_ids:
                    async with aiosqlite.connect(_DB_PATH) as db:
                        placeholders = ','.join('?' * len(delete_db_ids))
                        async with db.execute(
                            f'SELECT id, path FROM walkman_tracks WHERE id IN ({placeholders}) AND device_id=?',
                            (*delete_db_ids, walkman_db_id),
                        ) as cur:
                            del_rows = await cur.fetchall()

                    for row_id, rel_path in del_rows:
                        if op.cancel_requested:
                            break
                        full = mount_path / rel_path
                        op.log.append(f"$ rm {full}")
                        try:
                            await asyncio.to_thread(os.remove, str(full))
                            try:
                                parent = full.parent
                                while parent != mount_path and not any(parent.iterdir()):
                                    parent.rmdir()
                                    parent = parent.parent
                            except OSError:
                                pass
                        except FileNotFoundError:
                            op.log.append(f"  WARN: already gone: {full}")
                        except Exception as exc:
                            op.status = "error"
                            op.error = str(exc)
                            log.error("rm failed for %s: %s", full, exc)
                            if device_id:
                                _save_op_history(op, device_id)
                            return
                        op.processed += 1
                        op.current = full.name

                    async with aiosqlite.connect(_DB_PATH) as db:
                        placeholders = ','.join('?' * len(delete_db_ids))
                        await db.execute(
                            f'DELETE FROM walkman_tracks WHERE id IN ({placeholders}) AND device_id=?',
                            (*delete_db_ids, walkman_db_id),
                        )
                        await db.commit()

                # 2. Copy — track destination files so we can index them in the DB immediately
                newly_copied: list[Path] = []
                for src_str in copy_paths:
                    if op.cancel_requested:
                        break
                    src = Path(src_str)
                    try:
                        rel = _find_rel(src, source_roots)
                        if rel is None:
                            op.log.append(f"WARN: {src} not under any source root, skipping")
                            continue
                        dest = music_dir / rel
                        if src.is_file():
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            op.log.append(f"$ cp {src} {dest}")
                            await asyncio.to_thread(shutil.copy2, str(src), str(dest))
                            newly_copied.append(dest)
                            op.processed += 1
                            op.current = src.name
                        else:
                            for fpath in sorted(src.rglob('*')):
                                if op.cancel_requested:
                                    break
                                if not fpath.is_file():
                                    continue
                                fdest = dest / fpath.relative_to(src)
                                fdest.parent.mkdir(parents=True, exist_ok=True)
                                op.log.append(f"$ cp {fpath} {fdest}")
                                await asyncio.to_thread(shutil.copy2, str(fpath), str(fdest))
                                newly_copied.append(fdest)
                                op.processed += 1
                                op.current = fpath.name
                    except Exception as exc:
                        op.status = "error"
                        op.error = str(exc)
                        log.error("cp failed for %s: %s", src, exc)
                        if device_id:
                            _save_op_history(op, device_id)
                        return

                # 3. Index newly copied files directly into the DB (no full rescan needed)
                if newly_copied:
                    from app.services.walkman import (
                        _read_track as wm_read,
                        _flush_batch as wm_flush,
                        _apply_podcast_overrides as wm_podcast,
                    )
                    now = int(time.time())
                    batch: list[dict] = []
                    for dest_file in newly_copied:
                        track = await asyncio.to_thread(wm_read, dest_file, mount_path)
                        if track:
                            wm_podcast(track, str(dest_file.relative_to(mount_path)))
                            track['device_id'] = walkman_db_id
                            track['scanned_at'] = now
                            batch.append(track)
                    if batch:
                        await wm_flush(batch)

                # 4. Refresh track_count
                async with aiosqlite.connect(_DB_PATH) as db:
                    async with db.execute(
                        'SELECT COUNT(*) FROM walkman_tracks WHERE device_id=?', (walkman_db_id,)
                    ) as cur:
                        count = (await cur.fetchone())[0]
                    await db.execute(
                        'UPDATE walkman_devices SET track_count=? WHERE id=?', (count, walkman_db_id)
                    )
                    await db.commit()

                from app.services.devices import device_service as _ds
                _ds.invalidate_walkman_cache(walkman_db_id)

                op.status = "done"
                op.current = ""
                log.info("WALKMAN sync done: deleted %d, copied %d files", len(delete_db_ids), len(newly_copied))
                if device_id:
                    _save_op_history(op, device_id)
        finally:
            if devnode:
                await _finish_device_op(devnode)


def _podcast_episode_dest(fpath: Path) -> tuple[str, str]:
    """Return (show_name, dest_filename) for a podcast file.

    Reads title/album tags so that files generically named 'podcast.mp3' get a
    unique, human-readable name on the WALKMAN. Falls back to parent folder name
    when tags are absent.
    """
    show_name = None
    title = None
    try:
        from mutagen import File as MFile
        audio = MFile(str(fpath), easy=True)
        if audio:
            if audio.get('album'):
                show_name = str(audio['album'][0]).strip()
            if audio.get('title'):
                title = str(audio['title'][0]).strip()
    except Exception:
        pass
    if not show_name:
        show_name = fpath.parent.name
    if not title:
        title = fpath.parent.name  # episode folder name as fallback
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title).strip('. ')
    return show_name, (safe or fpath.stem) + fpath.suffix.lower()


def _find_rel(src: Path, source_roots: list[str]):
    """Return src relative to the first matching source root, or None."""
    for root in source_roots:
        root_p = Path(root)
        try:
            return src.relative_to(root_p)
        except ValueError:
            continue
    return None


op_service = OperationService()
