import os
from pathlib import Path

FS_LABELS: dict[str, str] = {
    "vfat": "FAT32",
    "msdos": "FAT16",
    "exfat": "exFAT",
    "hfsplus": "HFS+",
    "hfs": "HFS",
    "ntfs": "NTFS",
    "ext4": "ext4",
    "ext3": "ext3",
}


def fs_usage(mount: Path) -> tuple[int, int]:
    """Returns (total_bytes, used_bytes) from the actual filesystem."""
    if not mount.parts:
        return 0, 0
    try:
        st = os.statvfs(mount)
        total = st.f_frsize * st.f_blocks
        free = st.f_frsize * st.f_bavail
        return total, total - free
    except OSError:
        return 0, 0


def fs_type(mount: Path) -> str:
    """Reads /proc/mounts to find the filesystem type for the given mount point."""
    if not mount.parts:
        return ""
    mount_str = str(mount).rstrip("/")
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[1].rstrip("/") == mount_str:
                    raw = parts[2].lower()
                    return FS_LABELS.get(raw, raw.upper())
    except OSError:
        pass
    return ""


def _unescape_mount_path(p: str) -> str:
    # /proc/mounts escapes space, tab, newline and backslash as \040 \011 \012 \134
    return p.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def mount_read_only(mount: Path) -> bool:
    """True when the filesystem holding `mount` is mounted read-only.

    Typical cause on iPods: an HFS+ volume that wasn't cleanly unmounted
    (unplugged mid-operation) — Linux then mounts it read-only until
    fsck.hfsplus has run ("Filesystem was not cleanly unmounted … mounting
    read-only"). Longest-prefix match on /proc/mounts, so a pre-mounted
    directory inside a mount (IPOD_MOUNT_POINT) works too.
    """
    if not mount.parts:
        return False
    target = str(mount).rstrip("/") or "/"
    best, best_opts = "", ""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 4:
                    continue
                mp = _unescape_mount_path(parts[1]).rstrip("/") or "/"
                if (target == mp or target.startswith(mp + "/") or mp == "/") and len(mp) >= len(best):
                    best, best_opts = mp, parts[3]
    except OSError:
        best = ""
    if best:
        return "ro" in best_opts.split(",")
    return mount.exists() and not os.access(mount, os.W_OK)
