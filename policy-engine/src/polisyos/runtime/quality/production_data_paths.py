"""Shared path and file checks for explicitly selected production data."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path


def contained_path(root: Path, candidate: Path) -> Path | None:
    """Return an already joined path if its physical target stays inside the selected root.

    Args:
        root: Existing directory selected by the caller.
        candidate: Absolute or working-directory-relative path, including the root.

    Returns:
        The original spelling or None. A missing leaf may still be reported as missing.
        Callers that read data must also require a regular file.
    """
    try:
        directory = root.resolve(strict=True)
        if directory.is_dir() and candidate.resolve(strict=False).is_relative_to(directory):
            return candidate
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def normalized_sha256(raw: object) -> str | None:
    """Return the canonical prefixed SHA-256 for a valid manifest digest."""
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"(?:sha256:)?([0-9a-f]{64})", raw.strip(), re.IGNORECASE)
    return "sha256:" + match.group(1).lower() if match else None


def relative_input_path(raw: object) -> Path | None:
    """Accept a canonical, relative manifest key without home or parent expansion."""
    if not isinstance(raw, str) or not raw.strip() or raw.startswith("~") or "\\" in raw:
        return None
    path = Path(raw)
    if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != raw:
        return None
    return path


def bundle_checksum_path(root: Path, directory: Path, key: object) -> Path | None:
    """Resolve one bundle-relative or root-prefixed checksum key within its bundle.

    Args:
        root: Selected release directory.
        directory: Bundle directory under that release.
        key: One declared checksum key.

    Returns:
        A lexical selector, or None for an invalid key. The reader must verify
        physical confinement and kind before accessing the leaf.
    """
    relative = relative_input_path(key)
    if relative is None:
        return None
    prefixed = root / relative
    return prefixed if prefixed.is_relative_to(directory) else directory / relative


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    """Bind an observed file to its device, inode, byte count and change timestamps."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def hash_regular_file(path: Path) -> tuple[int, str]:
    """Stream a previously confined file, checking its identity through the read.

    Args:
        path: A path the caller has already checked against the selected root.

    Returns:
        Observed size in bytes and a sha256-prefixed digest.

    Raises:
        ValueError: The target is not regular or changed during the read.
        OSError: The target cannot be inspected or read.
    """
    initial = path.stat()
    if not stat.S_ISREG(initial.st_mode):
        raise ValueError("expected regular file")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if file_identity(initial) != file_identity(before):
            raise ValueError("file changed before reading")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
    if file_identity(before) != file_identity(after) or file_identity(after) != file_identity(
        path.stat()
    ):
        raise ValueError("file changed while reading")
    return after.st_size, "sha256:" + digest.hexdigest()
