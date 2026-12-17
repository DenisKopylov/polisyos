"""Resolve locally readable references in registered migration artifacts."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any


def _same_tree(left: object, right: object) -> bool:
    """Compare migration payloads without Python's bool/int equality shortcut."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        other = right
        return left.keys() == other.keys() and all(
            _same_tree(left[key], other[key]) for key in left
        )
    if isinstance(left, list):
        other = right
        return len(left) == len(other) and all(
            _same_tree(a, b) for a, b in zip(left, other, strict=True)
        )
    if isinstance(left, tuple):
        other = right
        return len(left) == len(other) and all(
            _same_tree(a, b) for a, b in zip(left, other, strict=True)
        )
    return left == right


def _hash_regular_file(path: Path) -> str:
    """Hash one opened regular file without following a changed final symlink."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"referenced run artifact is not readable: {path}") from exc

    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"referenced run artifact is not a regular file: {path}")
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()
    except OSError as exc:
        raise ValueError(f"referenced run artifact could not be read: {path}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _run_manifest_references(
    source: dict[str, Any],
    target: dict[str, Any],
    *,
    source_path: Path,
) -> dict[str, str]:
    """Resolve payloads through the Runtime migration and artifact reader."""
    from polisyos.runtime.api import resolve_artifact_path
    from polisyos.runtime.manifest import RunManifest
    from polisyos.runtime.manifest_migrations import migrate_run_manifest_paths

    current_version = RunManifest.model_fields["schema_version"].default
    if source.get("schema_version") != current_version:
        raise ValueError("run_manifest reference resolution requires explicit version 1.0")
    if target.get("schema_version") != current_version:
        raise ValueError("run_manifest target must preserve schema version 1.0")

    expected = migrate_run_manifest_paths(source, manifest_path=source_path)
    if not _same_tree(expected, target):
        raise ValueError("run_manifest target differs from the registered Runtime conversion")

    manifest = RunManifest.model_validate(target)
    if manifest.run_root is None:
        raise ValueError("run_manifest conversion did not resolve a run_root")

    references: dict[str, str] = {}
    for artifact_ref in manifest.artifacts:
        resolved = resolve_artifact_path(artifact_ref, run_root=Path(manifest.run_root))
        if not resolved.is_absolute():
            raise ValueError("Runtime artifact resolver returned a non-absolute path")
        identity = str(resolved)
        content_hash = _hash_regular_file(resolved)
        previous_hash = references.get(identity)
        if previous_hash is not None and previous_hash != content_hash:
            raise ValueError(
                "duplicate run_manifest reference resolved to conflicting content hashes: "
                f"{identity}"
            )
        references[identity] = content_hash
    return references


def document_references(
    artifact: str,
    source: dict[str, Any],
    target: dict[str, Any],
    *,
    source_path: Path,
) -> dict[str, str]:
    """Return content hashes for registered, locally readable target references.

    RunManifest is the only supported migration artifact whose owner exposes
    local payload paths. Its references are resolved by Runtime after confirming
    the exact registered path-only conversion. DatasetManifest and TrinityBundle
    are validated by their current owners, but their hashes or identifiers do not
    locate local files. Other routes have no registered readable references here.

    Args:
        artifact: Registered migration artifact name.
        source: Decoded source mapping passed to the registered converter.
        target: Converter output mapping to validate and inspect.
        source_path: Source manifest path used by Runtime's root fallback.

    Returns:
        Absolute resolved local paths mapped to ``sha256:<hex>`` content hashes.
    """
    if artifact == "run_manifest":
        return _run_manifest_references(source, target, source_path=source_path)

    if artifact == "dataset_manifest":
        from polisyos.fabric.identity.manifest import DatasetManifest
        from polisyos.fabric.identity.migrations import MANIFEST_CURRENT_VERSION

        manifest = DatasetManifest.model_validate(target)
        if manifest.schema_version != MANIFEST_CURRENT_VERSION:
            raise ValueError("dataset_manifest target is not at its owner's current version")
        return {}

    if artifact == "policy_ir":
        from polisyos.ir.migrations import IR_CURRENT_VERSION
        from polisyos.ir.trinity import TrinityBundle

        bundle = TrinityBundle.model_validate(target)
        if bundle.schema_version != IR_CURRENT_VERSION:
            raise ValueError("policy_ir target is not at its owner's current version")
        return {}

    return {}


__all__ = ["document_references"]
