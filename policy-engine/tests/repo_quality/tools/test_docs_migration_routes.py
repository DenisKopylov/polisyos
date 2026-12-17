"""Generated migration docs follow the registered owners and inactive CLI."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from tools.ops_runners.migrations import contracts
from tools.quality.validation.docs_semantic_contracts import (
    MIGRATION_BLOCK,
    RUNBOOK_PAGE,
    build_generated_contract_blocks,
)

PRODUCT_ROOT = Path(__file__).resolve().parents[3]


def test_migration_block_reports_current_owner_routes_and_inactive_generation() -> None:
    blocks, receipt = build_generated_contract_blocks(PRODUCT_ROOT)
    block = blocks[RUNBOOK_PAGE]
    routes = receipt["migration_owner_routes"]
    by_artifact = {route["artifact"]: route for route in routes}

    assert set(by_artifact) == {"record_session", "data_forge_schema_graph"}
    assert "No helper_binding row names family `record_session`" not in block
    assert (
        "polisyos.fabric.data_plane.record_session_migration.migrate_record_session_1_to_2" in block
    )
    assert "selected_manifest.artifact_schema.version" in block
    assert "polisyos.data_forge.kernel.schemas.migrations.SchemaMigrationRegistry" in block
    assert "per_call_graph" in block
    assert by_artifact["data_forge_schema_graph"]["default_registered_edges"] == []
    assert "no production migration edge" in block

    assert "--check-environment" in block
    assert "--generation" in block
    assert "--dry-run" in block
    assert "--expected-plan" in block
    assert "--source-cas" in block
    assert "tools/ops_runners/migrations/selected_session.py" in block
    assert "not_requested" in block
    assert "reconciled_inactive" in block
    assert "documentation generator does not execute the environment check" in block
    assert "Promotion readiness is separately `blocked`" in block

    source_hashes = {item["path"]: item["sha256"] for item in receipt["source_manifest"]}
    for route in routes:
        assert route["implementation_source"] in source_hashes
        assert source_hashes[route["implementation_source"]] == route["implementation_sha256"]
    assert receipt["migration_helper_bindings"] == 4
    assert receipt["migration_environment_schema_sha256"]
    environment_inputs = {item["path"]: item["sha256"] for item in receipt["environment_inputs"]}
    for relative in ("pyproject.toml", "uv.lock"):
        assert (
            environment_inputs[relative]
            == hashlib.sha256((PRODUCT_ROOT / relative).read_bytes()).hexdigest()
        )
    assert MIGRATION_BLOCK in block
    assert any(
        "no --check-environment run occurs" in item
        for item in receipt["unresolved_by_construction"]
    )
    assert any(
        "per-call registry instances" in item for item in receipt["unresolved_by_construction"]
    )


def test_absent_version_pairs_do_not_hide_a_fabricated_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject an extra runtime edge even for an unversioned document owner."""
    validate = contracts.validate_helper_binding

    def changed(artifact: str, root: Path) -> contracts.HelperBinding:
        helper = validate(artifact, root)
        return (
            replace(helper, version_pairs=(("1.0", "2.0"),))
            if artifact == "run_manifest"
            else helper
        )

    monkeypatch.setattr(contracts, "validate_helper_binding", changed)
    with pytest.raises(ValueError, match="helper binding changed while selected: run_manifest"):
        build_generated_contract_blocks(PRODUCT_ROOT)
