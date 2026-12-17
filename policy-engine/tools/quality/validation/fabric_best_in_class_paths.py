"""Paths responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

from pathlib import Path

from tools.quality.validation.fabric_best_in_class_common import _existing_paths
from tools.quality.validation.fabric_best_in_class_source_analysis import _module_source_locator


def _paths(repo_root: Path) -> dict[str, Path]:
    return {
        "pyproject": repo_root / "pyproject.toml",
        "fabric_contract_snapshot": repo_root
        / "schemas"
        / "snapshots"
        / "fabric"
        / "connector_contract_registry.json",
        "legacy_contract_snapshot": repo_root
        / "schemas"
        / "snapshots"
        / "connectors"
        / "contracts.json",
        "source_contract_v2": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "connectors"
        / "contracts"
        / "source_contract.py",
        "source_contract_schema": repo_root / "schemas" / "fabric" / "source_contract.schema.json",
        "processing_guarantees": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "quality"
        / "processing_guarantees.py",
        "processing_guarantee_schema": repo_root
        / "schemas"
        / "fabric"
        / "processing_guarantee.schema.json",
        "processing_guarantees_validator": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_processing_guarantees.py",
        "processing_guarantees_doc": repo_root
        / "docs"
        / "reference"
        / "fabric"
        / "processing-guarantees.md",
        "catalog_discovery": repo_root / "src" / "polisyos" / "fabric" / "catalog" / "discovery.py",
        "entity_resolution_models": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "entity_resolution"
        / "models.py",
        "entity_resolution_store": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "entity_resolution"
        / "store.py",
        "discovery_intelligence_validator": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_discovery_intelligence.py",
        "discovery_eval_fixture": repo_root / "tests" / "_data" / "fabric" / "discovery_eval.json",
        "discovery_intelligence_doc": repo_root
        / "docs"
        / "reference"
        / "fabric"
        / "discovery-intelligence.md",
        "source_scorecard_schema": repo_root
        / "schemas"
        / "fabric"
        / "source_scorecard.schema.json",
        "source_contract_snapshot_v2": repo_root
        / "schemas"
        / "snapshots"
        / "fabric"
        / "source_contracts_v2.json",
        "source_scorecard_snapshot": repo_root
        / "schemas"
        / "snapshots"
        / "fabric"
        / "source_scorecards.json",
        "source_contracts_validator": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_source_contracts.py",
        "wave2_strict_validator": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_wave2_strict_closure.py",
        "connector_sdk": repo_root / "src" / "polisyos" / "fabric" / "connectors" / "sdk",
        "conformance_v2": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "connectors"
        / "testing"
        / "conformance.py",
        "scorecard": repo_root / "src" / "polisyos" / "fabric" / "connectors" / "scorecard.py",
        "decision_data": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "evidence"
        / "decision_data.py",
        "trust_envelope_schema": repo_root / "schemas" / "fabric" / "trust_envelope.schema.json",
        "decision_data_coverage": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_decision_data_coverage.py",
        "decision_data_coverage_report": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_decision_data_coverage.json",
        "product_integration": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "product_integration"
        / "__init__.py",
        "compatibility": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "_internal"
        / "compatibility.py",
        "product_integration_validator": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_product_integration.py",
        "product_integration_doc": repo_root
        / "docs"
        / "reference"
        / "fabric"
        / "product-api-integration.md",
        "runtime_openapi": repo_root / "schemas" / "runtime_api_v1.openapi.json",
        "runtime_client_ts": repo_root
        / "packages"
        / "runtime-api-client"
        / "canonicalRuntimeApiClient.ts",
        "dashboard_fixture_registry": repo_root
        / "apps"
        / "runtime-dashboard"
        / "src"
        / "test"
        / "contracts"
        / "runtimeContractFixtures.ts",
        "dashboard_validators": repo_root
        / "apps"
        / "runtime-dashboard"
        / "src"
        / "api"
        / "validators.ts",
        "dashboard_fabric_decision_adapter": repo_root
        / "apps"
        / "runtime-dashboard"
        / "src"
        / "shared"
        / "ui"
        / "quantity"
        / "fabric-decision-data.ts",
        "dashboard_fabric_decision_hook": repo_root
        / "apps"
        / "runtime-dashboard"
        / "src"
        / "api"
        / "hooks"
        / "useRunFabricDecisionData.ts",
        "dashboard_fixture_dir": repo_root
        / "apps"
        / "runtime-dashboard"
        / "src"
        / "test"
        / "contracts"
        / "fixtures",
        "source_platform_doc": repo_root / "docs" / "reference" / "fabric" / "source-platform.md",
        "source_init": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "connectors"
        / "sources"
        / "__init__.py",
        "builtin_profiles": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "connectors"
        / "profiles"
        / "builtin_profiles.py",
        "quality": repo_root / "src" / "polisyos" / "fabric" / "quality" / "__init__.py",
        "fitness_report": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "fitness_report"
        / "__init__.py",
        "observability": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "_adapters"
        / "observability.py",
        "core_metrics_base": repo_root
        / "src"
        / "polisyos"
        / "core"
        / "observability"
        / "_metrics_registry_base.py",
        "core_metrics_parts": repo_root
        / "src"
        / "polisyos"
        / "core"
        / "observability"
        / "metrics_parts.py",
        "connector_governance_metadata": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "connectors"
        / "governance_metadata.py",
        "connector_quality": repo_root / "src" / "polisyos" / "fabric" / "connectors" / "quality",
        "quality_evidence": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "connectors"
        / "quality"
        / "evidence.py",
        "scientist_quality_gate": repo_root
        / "src"
        / "polisyos"
        / "scientist"
        / "governance"
        / "passes"
        / "quality_gate_pass.py",
        "schema_governance": repo_root
        / "tools"
        / "quality"
        / "validation"
        / "fabric_schema_governance.py",
        "streaming": repo_root / "src" / "polisyos" / "fabric" / "data_plane" / "streaming.py",
        "benchmarks": repo_root / "src" / "polisyos" / "fabric" / "data_plane" / "benchmarks.py",
        "orchestrator": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "data_plane"
        / "orchestrator.py",
        "replay_store": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "data_plane"
        / "replay_store.py",
        "quarantine": repo_root / "src" / "polisyos" / "fabric" / "data_plane" / "quarantine.py",
        "evidence": repo_root / "src" / "polisyos" / "fabric" / "evidence" / "__init__.py",
        "lineage": repo_root / "src" / "polisyos" / "fabric" / "provenance" / "lineage.py",
        "provo": repo_root / "src" / "polisyos" / "fabric" / "provenance" / "export_provo.py",
        "world_query": repo_root / "src" / "polisyos" / "fabric" / "world" / "query.py",
        "snapshots": repo_root / "src" / "polisyos" / "fabric" / "world" / "store" / "snapshots.py",
        "world_segments": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "world"
        / "store"
        / "segments.py",
        "world_emit": repo_root / "src" / "polisyos" / "fabric" / "world" / "store" / "emit.py",
        "world_kuzu": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "world"
        / "materialize"
        / "kuzu.py",
        "retention": repo_root / "src" / "polisyos" / "fabric" / "security" / "retention.py",
        "world_branch_schema": repo_root / "schemas" / "fabric" / "world_branch.schema.json",
        "scenario_branch_schema": repo_root / "schemas" / "fabric" / "scenario_branch.schema.json",
        "world_duckdb_ddl": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "world"
        / "ddl"
        / "duckdb_world.sql",
        "temporal_route": repo_root
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "routes"
        / "temporal.py",
        "temporal_service": repo_root
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "services"
        / "temporal.py",
        "runs_route": repo_root / "src" / "polisyos" / "runtime" / "http" / "routes" / "runs.py",
        "lineage_route": repo_root
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "routes"
        / "lineage.py",
        "lineage_service": repo_root
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "services"
        / "lineage.py",
        "fabric_route": repo_root
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "routes"
        / "fabric.py",
        "fabric_service": repo_root
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "services"
        / "fabric.py",
        "scientist_fabric_trust_gate": repo_root
        / "src"
        / "polisyos"
        / "scientist"
        / "governance"
        / "passes"
        / "fabric_trust_gate_pass.py",
        "scientist_readiness": repo_root
        / "src"
        / "polisyos"
        / "scientist"
        / "methods"
        / "search"
        / "readiness.py",
        "scholar_provenance": repo_root
        / "src"
        / "polisyos"
        / "scholar"
        / "orchestrator"
        / "provenance.py",
        "lex_provenance_facade": _module_source_locator(repo_root, "polisyos.lex.provenance"),
        "lex_provenance": _module_source_locator(repo_root, "polisyos.lex.provenance.adapter"),
        "foundry_calibration_fabric": repo_root
        / "src"
        / "polisyos"
        / "foundry"
        / "calibration"
        / "fabric_quality.py",
        "foundry_uncertainty_fabric": repo_root
        / "src"
        / "polisyos"
        / "foundry"
        / "uncertainty"
        / "fabric_quality.py",
        "access_control": repo_root
        / "src"
        / "polisyos"
        / "fabric"
        / "security"
        / "access_control.py",
        "column_mask": repo_root / "src" / "polisyos" / "fabric" / "security" / "column_mask.py",
        "pii_stage": repo_root / "src" / "polisyos" / "fabric" / "pii" / "stage.py",
        "fabric_facade": repo_root / "src" / "polisyos" / "fabric" / "__init__.py",
    }


def _tests_by_plane(repo_root: Path) -> dict[str, list[str]]:
    raw = {
        "source": [
            "tests/unit/fabric/connectors/test_contract_system.py",
            "tests/unit/fabric/connectors/test_protocol_compliance.py",
            "tests/unit/fabric/connectors/test_registry.py",
            "tests/unit/fabric/connectors/test_source_contract_v2.py",
            "tests/unit/fabric/connectors/profiles/test_source_profiles.py",
            "tests/unit/fabric/data_plane/test_processing_guarantees.py",
            "tests/repo_quality/tools/test_fabric_schema_governance.py",
            "tests/repo_quality/tools/test_fabric_source_contracts.py",
            "tests/repo_quality/tools/test_fabric_processing_guarantees.py",
        ],
        "evidence": [
            "tests/unit/fabric/data_plane/test_record_replay.py",
            "tests/unit/fabric/data_plane/test_quarantine.py",
            "tests/unit/fabric/data_plane/test_streaming_runtime.py",
            "tests/unit/fabric/data_plane/test_processing_guarantees.py",
            "tests/unit/fabric/data_plane/test_benchmarks.py",
            "tests/unit/fabric/data_plane/test_orchestrator.py",
            "tests/unit/fabric/test_ingestion_quarantine.py",
            "tests/unit/fabric/test_provenance.py",
            "tests/unit/fabric/connectors/test_source_contract_v2.py",
            "tests/repo_quality/tools/test_fabric_source_contracts.py",
            "tests/repo_quality/tools/test_fabric_processing_guarantees.py",
        ],
        "semantics": [
            "tests/unit/fabric/test_quality_indicators.py",
            "tests/unit/fabric/connectors/test_quality_system.py",
            "tests/unit/fabric/connectors/test_quality_statistics.py",
            "tests/unit/fabric/connectors/test_schema_system.py",
            "tests/unit/fabric/connectors/test_source_contract_v2.py",
            "tests/unit/fabric/test_discovery_intelligence.py",
            "tests/unit/fabric/test_entity_resolution.py",
            "tests/repo_quality/tools/test_fabric_schema_governance.py",
            "tests/repo_quality/tools/test_fabric_source_contracts.py",
            "tests/repo_quality/tools/test_fabric_discovery_intelligence.py",
        ],
        "world": [
            "tests/unit/fabric/test_world_time_travel.py",
            "tests/unit/fabric/test_world_materialization.py",
            "tests/unit/fabric/test_world_branch_governance.py",
            "tests/unit/fabric/test_world_temporal_capabilities.py",
            "tests/unit/fabric/test_entity_resolution.py",
            "tests/unit/fabric/test_world_query_multibackend.py",
            "tests/unit/runtime/http/test_temporal_api.py",
            "tests/unit/runtime/http/test_temporal_routes.py",
        ],
        "trust": [
            "tests/unit/fabric/test_lineage.py",
            "tests/unit/fabric/test_decision_data_envelope.py",
            "tests/unit/fabric/test_fabric_observability.py",
            "tests/unit/fabric/test_observability_governance_quality_phase4.py",
            "tests/unit/fabric/test_provenance.py",
            "tests/unit/fabric/test_discovery_intelligence.py",
            "tests/unit/fabric/test_entity_resolution.py",
            "tests/unit/fabric/test_access_control.py",
            "tests/unit/fabric/test_duckdb_storage_access_control.py",
            "tests/unit/fabric/test_world_query_column_masking.py",
            "tests/unit/fabric/connectors/test_source_contract_v2.py",
            "tests/unit/runtime/http/test_lineage_api.py",
            "tests/unit/runtime/http/test_lineage_routes.py",
            "tests/repo_quality/tools/test_fabric_source_contracts.py",
            "tests/repo_quality/tools/test_fabric_decision_data_coverage.py",
            "tests/repo_quality/tools/test_fabric_discovery_intelligence.py",
            "tests/repo_quality/tools/test_fabric_product_integration.py",
            "tests/unit/fabric/test_product_integration.py",
            "tests/unit/runtime/http/test_fabric_integration_routes.py",
            "tests/unit/scientist/governance/test_fabric_trust_gate_pass.py",
            "tests/unit/scholar/test_fabric_provenance.py",
            "tests/unit/lex/provenance/test_adapter.py",
            "tests/unit/foundry/calibration/test_fabric_quality.py",
            "tests/unit/foundry/uncertainty/test_fabric_quality.py",
        ],
    }
    return {plane: _existing_paths(repo_root, paths) for plane, paths in raw.items()}
