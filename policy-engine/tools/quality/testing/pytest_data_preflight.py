"""Bounded preflight for one explicitly selected local dataset catalog."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import duckdb

from polisyos.data_forge.domains.catalog.knowledge.derivation_catalog_selection import (
    CatalogReadSourceError,
)
from polisyos.data_forge.domains.catalog.knowledge.store import DatasetCatalogStore
from polisyos.runtime.quality.production_data_paths import (
    bundle_checksum_path,
    contained_path,
    file_identity,
    normalized_sha256,
    relative_input_path,
)

_SCHEMA = "policyos.tools.data_preflight.v1"
_MAX_FILE = 4 * 1024 * 1024
_MAX_TOTAL = 32 * 1024 * 1024
_MAX_REQUIRED = 128
DataPreflightStatus = Literal[
    "root_unavailable",
    "profile_invalid",
    "manifest_missing",
    "manifest_unavailable",
    "manifest_invalid_json",
    "manifest_invalid_schema",
    "dataset_bundle_missing",
    "dataset_bundle_invalid",
    "bundle_version_mismatch",
    "required_file_missing",
    "required_file_unavailable",
    "profile_too_large",
    "bundle_integrity_mismatch",
    "catalog_schema_invalid",
    "catalog_read_failed",
    "dataset_not_found",
    "input_changed",
    "ready",
]
InputStatus = Literal["read", "present", "missing", "unavailable", "too_large", "changed"]
ReadbackStatus = Literal["not_attempted", "not_found", "found"]


@dataclass(frozen=True, slots=True)
class DataPreflightInput:
    """One selected file and its observed content identity."""

    path: Path
    relative_path: str
    status: InputStatus
    size_bytes: int | None = None
    sha256: str | None = None
    declared_sha256: str | None = None

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-safe relative source proof without file contents."""
        return {
            "path": self.relative_path,
            "status": self.status,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "declared_sha256": self.declared_sha256,
        }


@dataclass(frozen=True, slots=True)
class DataPreflight:
    """Outcome for one named dataset in one explicitly selected root."""

    status: DataPreflightStatus
    root: Path
    dataset_id: str
    expected_version: str
    bundle_version: str | None
    paths: tuple[Path, ...]
    inputs: tuple[DataPreflightInput, ...]
    manifest_schema_version: str | None = None
    manifest_kind: str | None = None
    root_layout: str | None = None
    readback_status: ReadbackStatus = "not_attempted"
    readback_count: int | None = None
    readback_sha256: str | None = None
    reason_code: str | None = None

    def as_dict(self) -> dict[str, object]:
        """Return hashes and readback summary; omit raw catalog facts."""
        return {
            "schema_version": _SCHEMA,
            "status": self.status,
            "selected_root": self.root.as_posix(),
            "expected_version": self.expected_version,
            "bundle_version": self.bundle_version,
            "dataset_id": self.dataset_id,
            "manifest": {
                "schema_version": self.manifest_schema_version,
                "kind": self.manifest_kind,
                "root_layout": self.root_layout,
            },
            "inputs": [item.as_dict() for item in self.inputs],
            "readback": {
                "status": self.readback_status,
                "count": self.readback_count,
                "dataset_id": self.dataset_id,
                "sha256": self.readback_sha256,
            },
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True, slots=True)
class _Observed:
    proof: DataPreflightInput
    identity: tuple[int, ...] | None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise ValueError(f"invalid_json_constant:{value}")


def _read_manifest(
    root: Path,
) -> tuple[DataPreflightInput, bytes | None, DataPreflightStatus | None]:
    path = root / "manifest.json"
    try:
        if contained_path(root, path) is None:
            return (
                DataPreflightInput(path, "manifest.json", "unavailable"),
                None,
                "manifest_unavailable",
            )
        initial = path.lstat()
        regular = stat.S_ISREG(initial.st_mode) and path.resolve(strict=True) == path.absolute()
    except FileNotFoundError:
        return DataPreflightInput(path, "manifest.json", "missing"), None, "manifest_missing"
    except (OSError, RuntimeError, ValueError):
        return (
            DataPreflightInput(path, "manifest.json", "unavailable"),
            None,
            "manifest_unavailable",
        )
    if not regular:
        return (
            DataPreflightInput(path, "manifest.json", "unavailable", initial.st_size),
            None,
            "manifest_unavailable",
        )
    if initial.st_size > _MAX_FILE:
        return (
            DataPreflightInput(path, "manifest.json", "too_large", initial.st_size),
            None,
            "profile_too_large",
        )
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if file_identity(before) != file_identity(initial):
                return (
                    DataPreflightInput(path, "manifest.json", "changed", initial.st_size),
                    None,
                    "input_changed",
                )
            raw = stream.read(_MAX_FILE + 1)
            after = os.fstat(stream.fileno())
        current = path.stat()
    except (OSError, RuntimeError, ValueError):
        return (
            DataPreflightInput(path, "manifest.json", "unavailable"),
            None,
            "manifest_unavailable",
        )
    if len(raw) > _MAX_FILE:
        return (
            DataPreflightInput(path, "manifest.json", "too_large", len(raw)),
            None,
            "profile_too_large",
        )
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if file_identity(before) != file_identity(after) or file_identity(after) != file_identity(
        current
    ):
        return (
            DataPreflightInput(path, "manifest.json", "changed", len(raw), digest),
            None,
            "input_changed",
        )
    return DataPreflightInput(path, "manifest.json", "read", len(raw), digest), raw, None


def _inspect(root: Path, path: Path, relative: str) -> _Observed:
    try:
        if contained_path(root, path) is None or path.resolve(strict=False) != path.absolute():
            return _Observed(DataPreflightInput(path, relative, "unavailable"), None)
        info = path.lstat()
    except FileNotFoundError:
        return _Observed(DataPreflightInput(path, relative, "missing"), None)
    except (OSError, RuntimeError, ValueError):
        return _Observed(DataPreflightInput(path, relative, "unavailable"), None)
    if not stat.S_ISREG(info.st_mode):
        return _Observed(DataPreflightInput(path, relative, "unavailable", info.st_size), None)
    if info.st_size > _MAX_FILE:
        return _Observed(DataPreflightInput(path, relative, "too_large", info.st_size), None)
    return _Observed(
        DataPreflightInput(path, relative, "present", info.st_size), file_identity(info)
    )


def _hash_file(
    item: _Observed, limit: int
) -> tuple[DataPreflightInput, DataPreflightStatus | None]:
    proof = item.proof
    if item.identity is None:
        return proof, "required_file_unavailable"
    try:
        with proof.path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if file_identity(before) != item.identity:
                return replace(proof, status="changed"), "input_changed"
            digest, size = hashlib.sha256(), 0
            while True:
                chunk = stream.read(min(1024 * 1024, limit + 1 - size))
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    return replace(proof, status="too_large", size_bytes=size), "profile_too_large"
                digest.update(chunk)
            after = os.fstat(stream.fileno())
        current = proof.path.stat()
    except FileNotFoundError:
        return replace(proof, status="changed"), "input_changed"
    except (OSError, RuntimeError, ValueError):
        return replace(proof, status="unavailable"), "required_file_unavailable"
    if file_identity(before) != file_identity(after) or file_identity(after) != file_identity(
        current
    ):
        return replace(proof, status="changed", size_bytes=size), "input_changed"
    return replace(
        proof, status="read", size_bytes=size, sha256="sha256:" + digest.hexdigest()
    ), None


def _result(
    status: DataPreflightStatus,
    root: Path,
    dataset_id: str,
    expected_version: str,
    inputs: list[DataPreflightInput],
    **values: object,
) -> DataPreflight:
    return DataPreflight(
        status,
        root,
        dataset_id,
        expected_version,
        values.pop("bundle_version", None),
        tuple(item.path for item in inputs),
        tuple(inputs),
        **values,
    )


def check_data_profile(*, root: Path, expected_version: str, dataset_id: str) -> DataPreflight:
    """Check one explicit root, bundle version and dataset via the native read owner.

    Each selected file is capped at 4 MiB and total proof input at 32 MiB. The
    function reads no fallback source, no unselected bundle and no catalog row
    other than the named ID. This diagnostic precondition grants no authority.

    Args:
        root: Explicit directory containing ``manifest.json``.
        expected_version: Exact required ``datasets`` version ID.
        dataset_id: Exact row ID to read through ``DatasetCatalogStore``.

    Returns:
        Typed status, exact proof paths and a JSON-safe content-bound summary.
    """
    original_root = Path(root)
    try:
        selected_root = original_root.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        selected_root = original_root.absolute()
        proof = DataPreflightInput(selected_root / "manifest.json", "manifest.json", "missing")
        return _result("root_unavailable", selected_root, dataset_id, expected_version, [proof])
    if not selected_root.is_dir() or selected_root != original_root.absolute():
        proof = DataPreflightInput(selected_root / "manifest.json", "manifest.json", "unavailable")
        return _result("root_unavailable", selected_root, dataset_id, expected_version, [proof])
    if (
        not isinstance(expected_version, str)
        or not expected_version.strip()
        or expected_version != expected_version.strip()
        or not isinstance(dataset_id, str)
        or not dataset_id.strip()
        or dataset_id != dataset_id.strip()
    ):
        return _result("profile_invalid", selected_root, str(dataset_id), str(expected_version), [])

    inputs: list[DataPreflightInput] = []
    schema_version = manifest_kind = root_layout = bundle_version = None

    def finish(
        status: DataPreflightStatus,
        *,
        readback_status: ReadbackStatus = "not_attempted",
        readback_count: int | None = None,
        readback_sha256: str | None = None,
        reason_code: str | None = None,
    ) -> DataPreflight:
        return _result(
            status,
            selected_root,
            dataset_id,
            expected_version,
            inputs,
            bundle_version=bundle_version,
            manifest_schema_version=schema_version,
            manifest_kind=manifest_kind,
            root_layout=root_layout,
            readback_status=readback_status,
            readback_count=readback_count,
            readback_sha256=readback_sha256,
            reason_code=reason_code,
        )

    manifest_input, raw, error = _read_manifest(selected_root)
    inputs.append(manifest_input)
    if error or raw is None:
        return finish(error or "manifest_unavailable")
    try:
        manifest = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return finish("manifest_invalid_json")
    if not isinstance(manifest, dict):
        return finish("manifest_invalid_schema")
    markers = (
        manifest.get("schema_version"),
        manifest.get("kind"),
        manifest.get("root_layout"),
    )
    if markers != (
        "1.0",
        "policyos.production_data_root",
        "relative_to_manifest_directory",
    ):
        return finish("manifest_invalid_schema")
    schema_version, manifest_kind, root_layout = markers
    bundles = manifest.get("bundles")
    if not isinstance(bundles, dict) or "datasets" not in bundles:
        return finish("dataset_bundle_missing")
    bundle = bundles["datasets"]
    if not isinstance(bundle, dict) or bundle.get("role") != "dataset_catalog_snapshot":
        return finish("dataset_bundle_invalid")
    version = bundle.get("version_id")
    if not isinstance(version, str) or not version.strip():
        return finish("dataset_bundle_invalid")
    bundle_version = version
    if bundle_version != expected_version:
        return finish("bundle_version_mismatch")
    bundle_rel = relative_input_path(bundle.get("path"))
    catalog_rel = relative_input_path(bundle.get("catalog_db_path"))
    required_raw = bundle.get("required_files")
    if (
        bundle_rel is None
        or catalog_rel is None
        or not isinstance(required_raw, list)
        or not required_raw
    ):
        return finish("dataset_bundle_invalid")
    if len(required_raw) > _MAX_REQUIRED:
        return finish("profile_too_large")
    required = [relative_input_path(value) for value in required_raw]
    if any(path is None for path in required):
        return finish("dataset_bundle_invalid")
    files = [path for path in required if path is not None]
    if len({path.as_posix() for path in files}) != len(files):
        return finish("dataset_bundle_invalid")
    bundle_path, catalog_path = selected_root / bundle_rel, selected_root / catalog_rel
    if (
        contained_path(selected_root, bundle_path) is None
        or contained_path(selected_root, catalog_path) is None
        or not catalog_path.is_relative_to(bundle_path)
    ):
        return finish("dataset_bundle_invalid")
    catalog_bundle_rel = catalog_path.relative_to(bundle_path)
    if catalog_bundle_rel not in files:
        return finish("dataset_bundle_invalid")
    # Hash a single physical selection, including extra declared artifacts.
    # The canonical resolver accepts both bundle and root-prefixed spellings.
    checksums = bundle.get("artifact_checksums", {})
    if not isinstance(checksums, dict):
        return finish("dataset_bundle_invalid")
    if len(checksums) > _MAX_REQUIRED:
        return finish("profile_too_large")
    declared: dict[Path, str] = {}
    for key, value in checksums.items():
        target = bundle_checksum_path(selected_root, bundle_path, key)
        digest = normalized_sha256(value)
        if target is None or digest is None or target in declared:
            return finish("dataset_bundle_invalid")
        declared[target] = digest
        relative = target.relative_to(bundle_path)
        if relative not in files:
            files.append(relative)
    if len(files) > _MAX_REQUIRED:
        return finish("profile_too_large")
    observed = [
        _inspect(
            selected_root,
            bundle_path / path,
            (bundle_path / path).relative_to(selected_root).as_posix(),
        )
        for path in files
    ]
    inputs.extend(
        replace(item.proof, declared_sha256=declared.get(item.proof.path)) for item in observed
    )
    if any(item.proof.status == "missing" for item in observed):
        return finish("required_file_missing")
    if any(item.proof.status == "unavailable" for item in observed):
        return finish("required_file_unavailable")
    if any(item.proof.status == "too_large" for item in observed):
        return finish("profile_too_large")
    if (manifest_input.size_bytes or 0) + sum(
        item.proof.size_bytes or 0 for item in observed
    ) > _MAX_TOTAL:
        return finish("profile_too_large")
    for i, item in enumerate(observed, start=1):
        used = sum(source.size_bytes or 0 for source in inputs[:i])
        hashed, error = _hash_file(item, min(_MAX_FILE, _MAX_TOTAL - used))
        inputs[i] = replace(hashed, declared_sha256=inputs[i].declared_sha256)
        if error:
            return finish(error)
    if any(
        item.declared_sha256 is not None and item.declared_sha256 != item.sha256
        for item in inputs[1:]
    ):
        return finish("bundle_integrity_mismatch")

    catalog_index = next(i for i, item in enumerate(inputs) if item.path == catalog_path)
    catalog_proof = inputs[catalog_index]
    store: DatasetCatalogStore | None = None
    try:
        store = DatasetCatalogStore(catalog_path, bundle_path, overlay_path=None)
        identity = store.database_identity
        if (
            identity.content_sha256 != catalog_proof.sha256
            or identity.byte_size != catalog_proof.size_bytes
        ):
            return finish("input_changed")
        if not {"id", "title"}.issubset(store._table_columns("ds_datasets")):
            return finish("catalog_schema_invalid")
        record = store.get_dataset(dataset_id)
        if record is None:
            return finish("dataset_not_found", readback_status="not_found", readback_count=0)
        if record.id != dataset_id:
            return finish("catalog_read_failed", reason_code="dataset_id_mismatch")
        canonical = json.dumps(
            record.model_dump(mode="json"),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        readback_sha256 = "sha256:" + hashlib.sha256(canonical).hexdigest()
    except CatalogReadSourceError as exc:
        status: DataPreflightStatus = (
            "input_changed"
            if "stale" in exc.code or "changed" in exc.code
            else "catalog_read_failed"
        )
        return finish(status, reason_code=exc.code)
    except (duckdb.Error, OSError, RuntimeError, TypeError, ValueError) as exc:
        return finish("catalog_read_failed", reason_code=type(exc).__name__)
    finally:
        if store is not None:
            store.close()

    final = _inspect(catalog_path.parent, catalog_path, catalog_path.name)
    if final.identity is None:
        return finish(
            "input_changed",
            readback_status="found",
            readback_count=1,
            readback_sha256=readback_sha256,
        )
    final_proof, final_error = _hash_file(final, _MAX_FILE)
    if (
        final_error
        or final_proof.sha256 != catalog_proof.sha256
        or final_proof.size_bytes != catalog_proof.size_bytes
    ):
        inputs[catalog_index] = replace(
            catalog_proof,
            status="changed",
            size_bytes=final_proof.size_bytes,
            sha256=final_proof.sha256,
        )
        return finish(
            "input_changed",
            readback_status="found",
            readback_count=1,
            readback_sha256=readback_sha256,
        )
    return finish(
        "ready", readback_status="found", readback_count=1, readback_sha256=readback_sha256
    )
