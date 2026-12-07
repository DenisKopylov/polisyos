"""Versioned output selection for repeatable N13b metadata attempts."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path


class MetadataLineageError(ValueError):
    """A versioned metadata journal is not bound to its exact predecessor."""


def metadata_lineage_path(path: Path, ordinal: int) -> Path:
    """Return the immutable output path for one metadata lineage ordinal.

    Ordinal one preserves the historical path. Later ordinals use a distinct
    sibling path so a new attempt cannot overwrite a prior route or receipt.
    """

    if isinstance(ordinal, bool) or not isinstance(ordinal, int) or not 1 <= ordinal <= 999:
        raise ValueError("metadata lineage ordinal must be between 1 and 999")
    if ordinal == 1:
        return Path(path)
    path = Path(path)
    return path.with_name(f"{path.stem}.attempt-{ordinal:03d}{path.suffix}")


def validate_metadata_lineage_journal(
    source_path: Path,
    selected_path: Path,
    ordinal: int,
    *,
    expected_source_sha256: str,
) -> tuple[bytes, bytes]:
    """Verify the immutable source digest and selected journal's exact prefix."""

    source = Path(source_path)
    selected = Path(selected_path)
    expected_path = metadata_lineage_path(source, ordinal)
    if selected.resolve(strict=False) != expected_path.resolve(strict=False):
        raise MetadataLineageError("metadata_lineage_journal_path_mismatch")
    source_stat = source.lstat()
    if not stat.S_ISREG(source_stat.st_mode):
        raise MetadataLineageError("metadata_lineage_source_not_regular")
    source_bytes = source.read_bytes()
    actual_source_sha256 = f"sha256:{hashlib.sha256(source_bytes).hexdigest()}"
    if actual_source_sha256 != expected_source_sha256:
        raise MetadataLineageError("metadata_lineage_source_sha256_drift")
    if ordinal == 1:
        return source_bytes, source_bytes

    if selected.parent.resolve() != selected.parent:
        raise MetadataLineageError("metadata_lineage_journal_parent_alias")
    try:
        selected_stat = selected.lstat()
    except FileNotFoundError as exc:
        raise MetadataLineageError("metadata_lineage_journal_missing") from exc
    if (
        not stat.S_ISREG(selected_stat.st_mode)
        or selected_stat.st_nlink != 1
        or os.path.samefile(selected, source)
    ):
        raise MetadataLineageError("metadata_lineage_journal_target_alias")
    selected_bytes = selected.read_bytes()
    if not selected_bytes.startswith(source_bytes):
        raise MetadataLineageError("metadata_lineage_journal_prefix_drift")
    return source_bytes, selected_bytes


__all__ = [
    "MetadataLineageError",
    "metadata_lineage_path",
    "validate_metadata_lineage_journal",
]
