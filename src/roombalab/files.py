"""Files that must survive a power cut: written fully, flushed to disk, then renamed into place.

Used by: roombalab.snapshot, roombalab.retention, roombalab.anchors, roombalab.integrity.
Uses: standard library only.
"""

import hashlib
import os
from pathlib import Path


def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def flush_folder(folder: Path) -> None:
    """Make a rename in `folder` durable: on Linux the new name itself is lost in a power cut without this."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(tmp: Path, dest: Path) -> None:
    """Flush `tmp`, then rename it to `dest`: a reader, or a restart, sees the old file or the complete new one."""
    with tmp.open("rb") as f:
        os.fsync(f.fileno())
    tmp.replace(dest)
    flush_folder(dest.parent)


def publish_with_sha256(tmp: Path, dest: Path) -> str:
    """publish() plus a `<name>.sha256` sidecar readable by `sha256sum -c`; returns the hash."""
    digest = sha256_file(tmp)
    publish(tmp, dest)
    side = dest.with_name(dest.name + ".sha256")
    side_tmp = side.with_name(side.name + ".tmp")
    side_tmp.write_text(f"{digest}  {dest.name}\n", encoding="utf-8")
    publish(side_tmp, side)
    return digest
