"""Bounded semantic checks for selected production-data preflight."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from polisyos.data_forge.domains.catalog.knowledge.store import (
    _DATASET_COLUMNS,
    DatasetCatalogStore,
)
from polisyos.runtime.http.services.control.production_data import (
    production_data_bundle_path,
)
from tools.quality.testing.pytest_data_preflight import check_data_profile

_DATASET_ID = "fixture-dataset"
_DATASET_VERSION = "datasets-v1"
_DESCRIPTION = "private fixture detail that must not enter the receipt"


def build_native_data_profile_root(
    root: Path,
    *,
    version_id: str = _DATASET_VERSION,
    dataset_id: str = _DATASET_ID,
    title: str = "Fixture title",
    publisher: str = "Fixture publisher",
    include_row: bool = True,
) -> Path:
    """Build a tiny valid root backed by the native DuckDB catalog reader.

    The root is written only beneath the caller-provided temporary directory.
    Its table follows the native dataset catalog column contract and contains
    two meaningful dataset facts plus a private description for leak checking.
    """
    version_path = Path(version_id)
    if (
        not version_id
        or version_path.is_absolute()
        or len(version_path.parts) != 1
        or version_id in {".", ".."}
        or "\\" in version_id
    ):
        raise ValueError("version_id must be one safe path component")
    root.mkdir(parents=True, exist_ok=True)
    bundle_dir = root / version_id
    bundle_dir.mkdir(parents=True, exist_ok=True)
    catalog_path = bundle_dir / "catalog.duckdb"
    if catalog_path.exists():
        catalog_path.unlink()
    connection = duckdb.connect(str(catalog_path))
    try:
        projection = ", ".join(
            f"{default_sql} AS {column_name}" for column_name, default_sql in _DATASET_COLUMNS
        )
        connection.execute(f"CREATE TABLE ds_datasets AS SELECT {projection} WHERE FALSE")
        if include_row:
            connection.execute(
                "INSERT INTO ds_datasets (id, title, publisher, description) VALUES (?, ?, ?, ?)",
                [dataset_id, title, publisher, _DESCRIPTION],
            )
    finally:
        connection.close()

    catalog_digest = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
    manifest = {
        "schema_version": "1.0",
        "kind": "policyos.production_data_root",
        "root_layout": "relative_to_manifest_directory",
        "bundles": {
            "datasets": {
                "role": "dataset_catalog_snapshot",
                "version_id": version_id,
                "path": version_id,
                "catalog_db_path": f"{version_id}/catalog.duckdb",
                "required_files": ["catalog.duckdb"],
                "artifact_checksums": {
                    "catalog.duckdb": f"sha256:{catalog_digest}",
                },
            }
        },
    }
    _write_manifest(root / "manifest.json", manifest)
    return root


def _write_manifest(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )


def _catalog_path(root: Path) -> Path:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    bundle = manifest["bundles"]["datasets"]
    resolved = production_data_bundle_path(
        "datasets",
        key="catalog_db_path",
        params={"production_data_root": str(root)},
        allow_default=False,
    )
    expected = root / bundle["catalog_db_path"]
    assert resolved == expected
    return expected


def _readback(root: Path, dataset_id: str) -> Any:
    catalog_path = _catalog_path(root)
    store = DatasetCatalogStore(catalog_path, catalog_path.parent)
    try:
        return store.get_dataset(dataset_id)
    finally:
        store.close()


def _refresh_catalog_digest(root: Path) -> None:
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bundle = manifest["bundles"]["datasets"]
    catalog_path = _catalog_path(root)
    digest = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
    checksum_key = Path(bundle["catalog_db_path"]).name
    bundle["artifact_checksums"][checksum_key] = f"sha256:{digest}"
    _write_manifest(manifest_path, manifest)


def _mutate_profile(root: Path, case: str) -> None:
    manifest_path = root / "manifest.json"
    if case == "manifest_missing":
        manifest_path.unlink()
        return
    if case == "manifest_invalid_json":
        manifest_path.write_text("{", encoding="utf-8")
        return
    if case == "catalog_missing":
        _catalog_path(root).unlink()
        return
    if case == "catalog_wrong_schema":
        catalog_path = _catalog_path(root)
        catalog_path.unlink()
        connection = duckdb.connect(str(catalog_path))
        try:
            connection.execute("CREATE TABLE unrelated (id VARCHAR)")
        finally:
            connection.close()
        _refresh_catalog_digest(root)
        return
    if case == "catalog_empty":
        build_native_data_profile_root(root, include_row=False)
        return
    if case == "same_name_wrong_content":
        catalog_path = _catalog_path(root)
        catalog_path.unlink()
        connection = duckdb.connect(str(catalog_path))
        try:
            projection = ", ".join(
                f"{default_sql} AS {column_name}" for column_name, default_sql in _DATASET_COLUMNS
            )
            connection.execute(f"CREATE TABLE ds_datasets AS SELECT {projection} WHERE FALSE")
            connection.execute(
                "INSERT INTO ds_datasets (id, title, publisher, description) VALUES (?, ?, ?, ?)",
                [_DATASET_ID, "Substituted title", "Substituted publisher", _DESCRIPTION],
            )
        finally:
            connection.close()
        return

    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if case == "wrong_schema_version":
        payload["schema_version"] = "2.0"
    elif case == "wrong_kind":
        payload["kind"] = "policyos.other_root"
    elif case == "wrong_root_layout":
        payload["root_layout"] = "implicit_default"
    elif case == "dataset_bundle_missing":
        payload["bundles"].pop("datasets")
    elif case == "wrong_bundle_role":
        payload["bundles"]["datasets"]["role"] = "fabric_curated_catalog"
    elif case == "invalid_required_files":
        payload["bundles"]["datasets"]["required_files"] = ["../catalog.duckdb"]
    elif case == "wrong_bundle_version":
        payload["bundles"]["datasets"]["version_id"] = "datasets-other"
    else:
        raise AssertionError(f"unknown profile mutation: {case}")
    _write_manifest(manifest_path, payload)


@pytest.mark.parametrize(
    ("case", "expected_status"),
    [
        ("manifest_missing", "manifest_missing"),
        ("manifest_invalid_json", "manifest_invalid_json"),
        ("wrong_schema_version", "manifest_invalid_schema"),
        ("wrong_kind", "manifest_invalid_schema"),
        ("wrong_root_layout", "manifest_invalid_schema"),
        ("dataset_bundle_missing", "dataset_bundle_missing"),
        ("wrong_bundle_role", "dataset_bundle_invalid"),
        ("invalid_required_files", "dataset_bundle_invalid"),
        ("wrong_bundle_version", "bundle_version_mismatch"),
        ("catalog_missing", "required_file_missing"),
        ("catalog_wrong_schema", "catalog_schema_invalid"),
        ("catalog_empty", "dataset_not_found"),
        ("same_name_wrong_content", "bundle_integrity_mismatch"),
    ],
)
def test_data_preflight_refuses_bad_or_missing_selected_inputs(
    tmp_path: Path,
    case: str,
    expected_status: str,
) -> None:
    root = build_native_data_profile_root(tmp_path / "profile")
    _mutate_profile(root, case)

    result = check_data_profile(
        root=root,
        expected_version=_DATASET_VERSION,
        dataset_id=_DATASET_ID,
    )

    assert result.status == expected_status
    observation = result.as_dict()
    assert observation["status"] == expected_status
    assert result.dataset_id == _DATASET_ID
    observed_paths = {path.resolve(strict=False) for path in result.paths}
    assert (root / "manifest.json").resolve(strict=False) in observed_paths


def test_data_preflight_binds_changed_native_facts_without_exposing_raw_description(
    tmp_path: Path,
) -> None:
    first_root = build_native_data_profile_root(
        tmp_path / "profile-a",
        title="First title",
        publisher="First publisher",
    )
    second_root = build_native_data_profile_root(
        tmp_path / "profile-b",
        title="Second title",
        publisher="Second publisher",
    )

    first = check_data_profile(
        root=first_root,
        expected_version=_DATASET_VERSION,
        dataset_id=_DATASET_ID,
    )
    second = check_data_profile(
        root=second_root,
        expected_version=_DATASET_VERSION,
        dataset_id=_DATASET_ID,
    )
    first_row = _readback(first_root, _DATASET_ID)
    second_row = _readback(second_root, _DATASET_ID)

    assert first.status == second.status == "ready"
    assert first_row is not None and second_row is not None
    assert (first_row.title, first_row.publisher) == ("First title", "First publisher")
    assert (second_row.title, second_row.publisher) == ("Second title", "Second publisher")
    assert first.readback_count == second.readback_count == 1
    assert first.readback_sha256 != second.readback_sha256
    first_paths = {path.resolve(strict=False) for path in first.paths}
    second_paths = {path.resolve(strict=False) for path in second.paths}
    assert (first_root / "manifest.json").resolve(strict=False) in first_paths
    assert _catalog_path(first_root).resolve(strict=False) in first_paths
    assert (second_root / "manifest.json").resolve(strict=False) in second_paths
    assert _catalog_path(second_root).resolve(strict=False) in second_paths
    assert _DESCRIPTION not in json.dumps(first.as_dict(), sort_keys=True)
    assert _DESCRIPTION not in json.dumps(second.as_dict(), sort_keys=True)
    assert all(path.stat().st_size < 4 * 1024 * 1024 for path in first.paths if path.exists())
    assert all(path.stat().st_size < 4 * 1024 * 1024 for path in second.paths if path.exists())


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("prefixed", "ready"),
        ("stale_prefixed", "bundle_integrity_mismatch"),
        ("aliases", "dataset_bundle_invalid"),
        ("extra_missing", "required_file_missing"),
        ("malformed", "dataset_bundle_invalid"),
        ("bad_key", "dataset_bundle_invalid"),
        ("escape", "dataset_bundle_invalid"),
    ],
)
def test_declared_checksums_bind_the_canonical_file_selection(
    tmp_path: Path, case: str, expected: str
) -> None:
    """A differently spelled declaration must not erase the integrity check."""
    root = build_native_data_profile_root(tmp_path / "profile")
    manifest = root / "manifest.json"
    payload = json.loads(manifest.read_bytes())
    bundle = payload["bundles"]["datasets"]
    checksums = bundle["artifact_checksums"]
    digest = checksums.pop("catalog.duckdb")
    checksums[bundle["catalog_db_path"]] = digest
    if case == "stale_prefixed":
        checksums[bundle["catalog_db_path"]] = "sha256:" + "0" * 64
    elif case == "aliases":
        checksums["catalog.duckdb"] = digest
    elif case == "extra_missing":
        checksums["extra.json"] = digest
    elif case == "malformed":
        bundle["artifact_checksums"] = None
    elif case == "bad_key":
        checksums["../catalog.duckdb"] = digest
    elif case == "escape":
        bundle["catalog_db_path"] = "catalog.duckdb"
    _write_manifest(manifest, payload)
    report = check_data_profile(
        root=root, expected_version=_DATASET_VERSION, dataset_id=_DATASET_ID
    )
    assert report.status == expected
    if expected == "ready":
        assert report.inputs[-1].declared_sha256 == report.inputs[-1].sha256 == digest
    else:
        assert report.readback_status == "not_attempted"
