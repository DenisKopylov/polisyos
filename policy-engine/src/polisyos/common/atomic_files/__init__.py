"""Publish a local byte payload through a private, same-directory staging file."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

__all__ = ["atomic_write_bytes", "sync_published_directory"]


def atomic_write_bytes(path: str | Path, payload: bytes) -> Path:
    """Write bytes through a temp file in the target directory and atomically replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        sync_published_directory(target.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def sync_published_directory(path: Path) -> None:
    """Sync an openable parent directory, propagating post-replacement sync errors."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
