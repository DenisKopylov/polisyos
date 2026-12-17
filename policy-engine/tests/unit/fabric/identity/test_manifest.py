"""Current-only admission for Fabric dataset manifests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from polisyos.fabric._internal.registry import ManifestRegistry
from polisyos.fabric.identity.manifest import DatasetManifest


def _manifest_payload(schema_version: str) -> dict[str, object]:
    return {
        "dataset_name": "demo",
        "source": "local-fixture",
        "license": "CC-BY-4.0",
        "raw_hash": "sha256:" + "a" * 64,
        "schema_version": schema_version,
        "row_count": 2,
        "pii_flags": {"direct": False},
        "quality": {
            "missing_rate": 0.0,
            "duplicate_rate": 0.0,
            "outlier_rate": 0.0,
            "coverage": {"region_coverage": "global"},
        },
        "created_at": "2026-12-01T00:00:00+00:00",
    }


def test_manifest_registry_reads_current_schema() -> None:
    manifest = DatasetManifest.model_validate(_manifest_payload("1.0"))
    assert manifest.schema_version == "1.0"


@pytest.mark.parametrize("schema_version", ["0.9", "2.0"])
def test_manifest_registry_rejects_old_and_future_schema(
    tmp_path: Path, schema_version: str
) -> None:
    path = tmp_path / "demo_manifest.json"
    path.write_text(json.dumps(_manifest_payload(schema_version)), encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid manifest"):
        ManifestRegistry(tmp_path)


def test_manifest_registry_serves_current_manifest(tmp_path: Path) -> None:
    path = tmp_path / "demo_manifest.json"
    path.write_text(json.dumps(_manifest_payload("1.0")), encoding="utf-8")

    registry = ManifestRegistry(tmp_path)

    assert registry.require("demo").schema_version == "1.0"
