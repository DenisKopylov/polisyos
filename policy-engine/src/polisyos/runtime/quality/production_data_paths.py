"""Shared path and file checks for explicitly selected production data."""

from __future__ import annotations

import hashlib
import json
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


L6_RELEASE_MANIFEST = "FINAL_ARTIFACTS_MANIFEST.json"
L6_CONTROL_PATHS = {
    name: f"production_bundle/bundles/intervention_bundle_v1/{name}.json"
    for name in ("intervention_knob_dictionary", "lex_intervention_map")
}
L6_MAX_BYTES = 1024 * 1024


def l6_control_declarations(bundle_root: Path) -> dict[str, tuple[int, str]]:
    """Return the release's size and SHA-256 for each intervention input.

    Args:
        bundle_root: Explicitly selected simulation release directory.

    Returns:
        Bundle-relative selectors with byte sizes and normalized digests.

    Raises:
        ValueError: The manifest or a mandatory declaration is invalid.
        OSError: The selected release manifest cannot be read.
    """
    path = bundle_root / L6_RELEASE_MANIFEST
    if contained_path(bundle_root, path) is None or not path.is_file():
        raise ValueError("missing or unconfined L6 release manifest")
    with path.open("rb") as stream:
        raw = stream.read(L6_MAX_BYTES + 1)
    if len(raw) > L6_MAX_BYTES:
        raise ValueError("oversized L6 release manifest")

    def unique(items: list[tuple[str, object]]) -> dict[str, object]:
        if len(items) != len(dict(items)):
            raise ValueError("duplicate release manifest key")
        return dict(items)

    document = json.loads(raw, object_pairs_hook=unique)
    files = document.get("files") if isinstance(document, dict) else None
    if not isinstance(files, list):
        raise ValueError("invalid L6 release file inventory")
    declarations: dict[str, tuple[int, str]] = {}
    for key in L6_CONTROL_PATHS.values():
        matches = [row for row in files if isinstance(row, dict) and row.get("path") == key]
        if len(matches) != 1:
            raise ValueError(f"expected exactly one release declaration for {key}")
        size = matches[0].get("size_bytes")
        digest = normalized_sha256(matches[0].get("sha256"))
        if type(size) is not int or not 0 <= size <= L6_MAX_BYTES or not digest:
            raise ValueError(f"invalid release declaration for {key}")
        declarations[key] = size, digest
    return declarations
