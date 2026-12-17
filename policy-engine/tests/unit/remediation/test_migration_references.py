"""Content-bound references for registered migration outputs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from polisyos.runtime.manifest_migrations import migrate_run_manifest_paths
from tools.ops_runners.migrations.references import document_references

pytestmark = pytest.mark.unit

PRODUCT_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_FIXTURES = PRODUCT_ROOT / "tests/_data/migrations"
MIGRATION_GOLDENS = PRODUCT_ROOT / "tests/_golden/contract/migrations"


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _run_manifest(run_root: Path, artifacts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "run_id": "run-reference-test",
        "run_root": str(run_root),
        "artifacts": artifacts,
    }


def _artifact(**reference: str) -> dict[str, str]:
    return {
        "artifact_type": "payload",
        "media_type": "application/octet-stream",
        **reference,
    }


def _target(source: dict[str, Any], source_path: Path) -> dict[str, Any]:
    return migrate_run_manifest_paths(source, manifest_path=source_path)


def test_run_manifest_hashes_the_absolute_path_selected_by_runtime(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "runs" / "run-1"
    run_root.mkdir(parents=True)
    payload = run_root / "nested" / "payload.bin"
    payload.parent.mkdir()
    payload.write_bytes(b"selected runtime bytes")
    source_path = tmp_path / "input" / "manifest.json"
    source_path.parent.mkdir()
    source = _run_manifest(run_root, [_artifact(path=str(payload))])

    references = document_references(
        "run_manifest",
        source,
        _target(source, source_path),
        source_path=source_path,
    )

    assert references == {str(payload.resolve()): _sha256(payload.read_bytes())}


def test_duplicate_aliases_reconcile_to_one_resolved_identity(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    run_root.mkdir()
    payload = run_root / "payload.bin"
    payload.write_bytes(b"one source, two declarations")
    source_path = tmp_path / "manifest.json"
    source = _run_manifest(
        run_root,
        [
            _artifact(path=str(payload)),
            _artifact(relative_path="payload.bin"),
        ],
    )

    references = document_references(
        "run_manifest",
        source,
        _target(source, source_path),
        source_path=source_path,
    )

    assert references == {str(payload.resolve()): _sha256(payload.read_bytes())}


def test_run_manifest_rejects_nonregular_payloads_and_unregistered_target_edits(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "run"
    run_root.mkdir()
    source_path = tmp_path / "manifest.json"
    source = _run_manifest(run_root, [_artifact(path=".")])

    with pytest.raises(ValueError, match="regular file"):
        document_references(
            "run_manifest",
            source,
            _target(source, source_path),
            source_path=source_path,
        )

    payload = run_root / "payload.bin"
    payload.write_bytes(b"payload")
    source = _run_manifest(run_root, [_artifact(path=str(payload))])
    target = _target(source, source_path)
    target["artifacts"][0]["artifact_type"] = "changed-after-conversion"
    with pytest.raises(ValueError, match="registered Runtime conversion"):
        document_references("run_manifest", source, target, source_path=source_path)


def test_run_manifest_does_not_guess_or_change_its_schema_version(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    run_root.mkdir()
    source_path = tmp_path / "manifest.json"
    source = _run_manifest(run_root, [])
    source["schema_version"] = "1.1"

    with pytest.raises(ValueError, match=r"explicit version 1\.0"):
        document_references(
            "run_manifest",
            source,
            _target(source, source_path),
            source_path=source_path,
        )


def test_dataset_and_policy_owners_validate_targets_without_treating_hashes_as_paths() -> None:
    dataset_source = json.loads(
        (MIGRATION_FIXTURES / "dataset_manifest_0_9.json").read_text(encoding="utf-8")
    )
    dataset_target = json.loads(
        (MIGRATION_GOLDENS / "dataset_manifest_1_0.json").read_text(encoding="utf-8")
    )
    policy_source = json.loads(
        (MIGRATION_FIXTURES / "policy_ir_current_1_0.json").read_text(encoding="utf-8")
    )
    policy_target = json.loads(
        (MIGRATION_GOLDENS / "policy_ir_current_1_0.json").read_text(encoding="utf-8")
    )
    source_path = MIGRATION_FIXTURES / "manifest.json"

    assert (
        document_references(
            "dataset_manifest", dataset_source, dataset_target, source_path=source_path
        )
        == {}
    )
    assert (
        document_references("policy_ir", policy_source, policy_target, source_path=source_path)
        == {}
    )


def test_invalid_known_target_is_refused_and_routes_without_readers_stay_empty() -> None:
    with pytest.raises(ValidationError):
        document_references(
            "dataset_manifest", {}, {"schema_version": "1.0"}, source_path=Path("unused")
        )
    with pytest.raises(ValidationError):
        document_references("policy_ir", {}, {"schema_version": "1.0"}, source_path=Path("unused"))

    for artifact in ("record_session", "data_forge", "duckdb_to_postgresql"):
        assert document_references(artifact, {}, {}, source_path=Path("unused")) == {}
