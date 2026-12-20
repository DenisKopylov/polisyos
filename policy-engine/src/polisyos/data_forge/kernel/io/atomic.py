"""Atomic file write helpers for Data Forge publication boundaries."""

from __future__ import annotations

import json
import os
from pathlib import Path

from polisyos.common.atomic_files import atomic_write_bytes, sync_published_directory


def atomic_write_text(path: str | Path, payload: str) -> Path:
    """Atomically write UTF-8 text and return the target path."""
    return atomic_write_bytes(path, payload.encode("utf-8"))


def atomic_write_json(path: str | Path, payload: object) -> Path:
    """Atomically write a deterministic UTF-8 JSON document."""
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return atomic_write_text(path, text)


def atomic_commit_path(staging_path: str | Path, final_path: str | Path) -> Path:
    """Atomically replace `final_path` with an already-staged file or directory."""
    staging = Path(staging_path)
    final = Path(final_path)
    final.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staging, final)
    sync_published_directory(final.parent)
    return final


__all__ = [
    "atomic_commit_path",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
]
