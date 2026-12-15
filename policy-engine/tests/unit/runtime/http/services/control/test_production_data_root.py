from __future__ import annotations

import json
from pathlib import Path

import pytest

from polisyos.runtime.http.services.control.artifacts import _resolve_curated_dir
from polisyos.runtime.http.services.control.production_data import (
    PRODUCTION_DATA_ROOT_ENV,
    apply_production_data_defaults,
    load_production_data_manifest,
    production_data_bundle_path,
    resolve_production_data_root,
)


def _write_manifest(root: Path, bundles: dict[str, object] | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    manifest_bundles = {"datasets": {"version_id": "v1"}} if bundles is None else bundles
    (root / "manifest.json").write_text(
        json.dumps({"schema_version": "1.0", "bundles": manifest_bundles}),
        encoding="utf-8",
    )


def _write_curated_catalog(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "data_contracts.json").write_text('{"contracts": []}', encoding="utf-8")


def test_missing_explicit_root_does_not_fall_back_to_checkout_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    checkout_root = tmp_path / "policy-engine" / "production_data"
    _write_manifest(checkout_root)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(PRODUCTION_DATA_ROOT_ENV, raising=False)

    resolved = resolve_production_data_root(
        {"production_data_root": str(tmp_path / "missing-production-data")},
        allow_default=True,
    )

    assert resolved is None


def test_missing_environment_root_does_not_fall_back_to_checkout_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    checkout_root = tmp_path / "policy-engine" / "production_data"
    _write_manifest(checkout_root)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(tmp_path / "missing-production-data"))

    assert resolve_production_data_root(None, allow_default=True) is None


def test_empty_environment_root_does_not_fall_back_to_checkout_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_manifest(tmp_path / "policy-engine" / "production_data")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, "")

    assert resolve_production_data_root(None, allow_default=True) is None


def test_invalid_explicit_root_does_not_fall_back_to_checkout_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    checkout_root = tmp_path / "policy-engine" / "production_data"
    _write_manifest(checkout_root)
    invalid_root = tmp_path / "not-a-directory"
    invalid_root.write_text("not a directory", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(PRODUCTION_DATA_ROOT_ENV, raising=False)

    assert (
        resolve_production_data_root(
            {"production_data_root": str(invalid_root)},
            allow_default=True,
        )
        is None
    )


def test_empty_explicit_root_does_not_fall_back_to_environment_or_checkout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_manifest(tmp_path / "policy-engine" / "production_data")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(tmp_path / "valid-environment-root"))
    _write_manifest(tmp_path / "valid-environment-root")

    assert (
        resolve_production_data_root(
            {"production_data_root": ""},
            allow_default=True,
        )
        is None
    )


def test_malformed_manifest_does_not_resolve_as_configured_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    checkout_root = tmp_path / "policy-engine" / "production_data"
    _write_manifest(checkout_root)
    invalid_root = tmp_path / "invalid-production-data"
    invalid_root.mkdir()
    (invalid_root / "manifest.json").write_text("{invalid", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(PRODUCTION_DATA_ROOT_ENV, raising=False)

    assert (
        resolve_production_data_root(
            {"production_data_root": str(invalid_root)},
            allow_default=True,
        )
        is None
    )


def test_manifest_symlink_cannot_escape_selected_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    root.mkdir()
    outside_manifest = tmp_path / "manifest.json"
    outside_manifest.write_text(
        json.dumps({"schema_version": "1.0", "bundles": {"datasets": {}}}),
        encoding="utf-8",
    )
    (root / "manifest.json").symlink_to(outside_manifest)

    assert (
        resolve_production_data_root(
            {"production_data_root": str(root)},
            allow_default=False,
        )
        is None
    )
    assert load_production_data_manifest(root) == {}


def test_no_configuration_preserves_manifest_bearing_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    default_root = tmp_path / "production_data"
    _write_manifest(default_root)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(PRODUCTION_DATA_ROOT_ENV, raising=False)

    assert resolve_production_data_root(None, allow_default=True) == Path("production_data")


@pytest.mark.parametrize("bundle_path", ["../outside", "/outside/curated"])
def test_bundle_resolution_rejects_paths_outside_selected_root(
    tmp_path: Path,
    bundle_path: str,
) -> None:
    root = tmp_path / "selected"
    _write_manifest(root, {"curated": {"path": bundle_path}})

    assert (
        production_data_bundle_path(
            "curated",
            params={"production_data_root": str(root)},
            allow_default=False,
        )
        is None
    )


def test_explicit_invalid_dataset_selector_does_not_use_in_root_fallback(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    fallback = root / "datasets_full_phase3full_20260327_183054"
    fallback.mkdir(parents=True)
    (fallback / "dataset_catalog.duckdb").touch()
    _write_manifest(root, {"datasets": {"path": "../outside"}})
    params = {"production_data_root": str(root)}

    apply_production_data_defaults(params, allow_default=False)

    assert "datasets_snapshot_dir" not in params
    assert "datasets_db_path" not in params


def test_invalid_explicit_dataset_selector_does_not_use_default_bundle(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    fallback = root / "datasets_full_phase3full_20260327_183054"
    fallback.mkdir(parents=True)
    (fallback / "dataset_catalog.duckdb").touch()
    _write_manifest(root, {"datasets": {"path": 7}})
    params = {"production_data_root": str(root)}

    apply_production_data_defaults(params, allow_default=False)

    assert "datasets_snapshot_dir" not in params
    assert "datasets_db_path" not in params


def test_invalid_existing_database_override_is_removed_without_replacing_other_input(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    datasets = root / "datasets" / "v1"
    datasets.mkdir(parents=True)
    catalog = datasets / "dataset_catalog.duckdb"
    catalog.touch()
    _write_manifest(
        root,
        {
            "datasets": {
                "path": "datasets/v1",
                "catalog_db_path": "datasets/v1/dataset_catalog.duckdb",
            }
        },
    )
    outside_catalog = tmp_path / "outside.duckdb"
    outside_catalog.touch()
    params = {
        "production_data_root": str(root),
        "datasets_db_path": str(outside_catalog),
    }

    apply_production_data_defaults(params, allow_default=False)

    assert "datasets_db_path" not in params
    assert params["dataset_registry_db_path"] == str(catalog)


def test_invalid_lex_selector_does_not_fall_through_to_in_root_sibling(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    sibling_db = root / "lex" / "sibling" / "finalize" / "lex_knowledge_graph.duckdb"
    sibling_db.parent.mkdir(parents=True)
    sibling_db.touch()
    datasets_dir = root / "datasets" / "selected"
    datasets_dir.mkdir(parents=True)
    dataset_db = datasets_dir / "dataset_catalog.duckdb"
    dataset_db.touch()
    _write_manifest(
        root,
        {
            "lex": {"path": "../outside"},
            "datasets": {
                "path": "datasets/selected",
                "catalog_db_path": "datasets/selected/dataset_catalog.duckdb",
            },
        },
    )
    params = {"production_data_root": str(root)}

    apply_production_data_defaults(params, allow_default=False)

    assert "lex_bundle_dir" not in params
    assert "legal_db_path" not in params
    assert params["datasets_snapshot_dir"] == str(datasets_dir)
    assert params["datasets_db_path"] == str(dataset_db)


def test_legacy_lex_sibling_is_used_when_manifest_has_no_path_selector(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    sibling_db = root / "lex" / "sibling" / "finalize" / "lex_knowledge_graph.duckdb"
    sibling_db.parent.mkdir(parents=True)
    sibling_db.touch()
    _write_manifest(root, {"lex": {"version_id": "legacy-v1"}})
    params = {"production_data_root": str(root)}

    apply_production_data_defaults(params, allow_default=False)

    assert params["lex_bundle_dir"] == str(sibling_db.parents[1])


def test_invalid_explicit_lex_bundle_path_is_removed_without_manifest_fallback(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    _write_manifest(root, {"lex": {"path": "lex/selected"}})
    (root / "lex" / "selected").mkdir(parents=True)
    outside = tmp_path / "outside-lex"
    outside.mkdir()
    params = {
        "production_data_root": str(root),
        "lex_bundle_dir": str(outside),
    }

    apply_production_data_defaults(params, allow_default=False)

    assert "lex_bundle_dir" not in params
    assert "legal_db_path" not in params


def test_bundle_resolution_rejects_symlink_escape(
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    outside = tmp_path / "outside"
    outside.mkdir()
    root.mkdir()
    (root / "curated-link").symlink_to(outside, target_is_directory=True)
    _write_manifest(root, {"curated": {"path": "curated-link"}})

    assert (
        production_data_bundle_path(
            "curated",
            params={"production_data_root": str(root)},
            allow_default=False,
        )
        is None
    )


def test_curated_resolution_does_not_use_legacy_catalog_for_missing_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_curated_catalog(tmp_path / "data" / "curated")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLISYOS_CURATED_DIR", raising=False)
    monkeypatch.delenv("POLISYOS_FABRIC_CURATED_DIR", raising=False)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(tmp_path / "missing-production-data"))

    with pytest.raises(ValueError, match="production_data_bundle_missing"):
        _resolve_curated_dir()


def test_curated_resolution_does_not_use_legacy_catalog_for_incomplete_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    _write_manifest(
        root,
        {
            "curated": {
                "path": "curated",
                "required_files": [
                    "data_contracts.json",
                    "source_bindings.json",
                    "udf_schema.json",
                ],
            }
        },
    )
    curated = root / "curated"
    curated.mkdir()
    _write_curated_catalog(curated)
    (curated / "source_bindings.json").write_text('{"bindings": []}', encoding="utf-8")
    _write_curated_catalog(tmp_path / "data" / "curated")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLISYOS_CURATED_DIR", raising=False)
    monkeypatch.delenv("POLISYOS_FABRIC_CURATED_DIR", raising=False)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(root))

    with pytest.raises(ValueError, match="production_data_bundle_missing"):
        _resolve_curated_dir()


def test_explicit_curated_override_keeps_precedence_over_production_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    curated = tmp_path / "custom-curated"
    monkeypatch.setenv("POLISYOS_CURATED_DIR", str(curated))
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(tmp_path / "missing-production-data"))

    assert _resolve_curated_dir() == curated


def test_curated_bundle_catalog_symlink_cannot_escape_selected_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    curated = root / "curated"
    curated.mkdir(parents=True)
    outside = tmp_path / "outside"
    _write_curated_catalog(outside)
    (curated / "data_contracts.json").symlink_to(outside / "data_contracts.json")
    (curated / "source_bindings.json").write_text('{"bindings": []}', encoding="utf-8")
    (curated / "udf_schema.json").write_text("{}", encoding="utf-8")
    _write_manifest(
        root,
        {
            "curated": {
                "path": "curated",
                "required_files": [
                    "data_contracts.json",
                    "source_bindings.json",
                    "udf_schema.json",
                ],
            }
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLISYOS_CURATED_DIR", raising=False)
    monkeypatch.delenv("POLISYOS_FABRIC_CURATED_DIR", raising=False)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(root))

    with pytest.raises(ValueError, match="production_data_bundle_missing"):
        _resolve_curated_dir()


def test_curated_resolution_rejects_missing_required_file_without_legacy_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    curated = root / "curated"
    _write_curated_catalog(curated)
    (curated / "source_bindings.json").write_text('{"bindings": []}', encoding="utf-8")
    _write_manifest(
        root,
        {
            "curated": {
                "path": "curated",
                "required_files": [
                    "data_contracts.json",
                    "source_bindings.json",
                    "udf_schema.json",
                ],
            }
        },
    )
    _write_curated_catalog(tmp_path / "data" / "curated")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLISYOS_CURATED_DIR", raising=False)
    monkeypatch.delenv("POLISYOS_FABRIC_CURATED_DIR", raising=False)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(root))

    with pytest.raises(ValueError, match="production_data_bundle_missing"):
        _resolve_curated_dir()


def test_curated_resolution_accepts_complete_explicit_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "selected"
    curated = root / "curated"
    _write_curated_catalog(curated)
    (curated / "source_bindings.json").write_text('{"bindings": []}', encoding="utf-8")
    (curated / "udf_schema.json").write_text("{}", encoding="utf-8")
    _write_manifest(
        root,
        {
            "curated": {
                "path": "curated",
                "required_files": [
                    "data_contracts.json",
                    "source_bindings.json",
                    "udf_schema.json",
                ],
            }
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLISYOS_CURATED_DIR", raising=False)
    monkeypatch.delenv("POLISYOS_FABRIC_CURATED_DIR", raising=False)
    monkeypatch.setenv(PRODUCTION_DATA_ROOT_ENV, str(root))

    assert _resolve_curated_dir() == curated
