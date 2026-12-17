"""Coverage responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tools.quality.validation.fabric_best_in_class_common import (
    _existing_paths,
    _has_token,
    _path_exists,
    _rel,
)


def build_coverage(facts: Mapping[str, Any]) -> dict[str, Any]:
    access_tests = facts["access_tests"]
    compatibility_status = facts["compatibility_status"]
    decision_data_report = facts["decision_data_report"]
    decision_data_status = facts["decision_data_status"]
    decision_data_tests = facts["decision_data_tests"]
    discovery_eval_case_count = facts["discovery_eval_case_count"]
    discovery_tests = facts["discovery_tests"]
    entrypoints = facts["entrypoints"]
    fabric_contract_ids = facts["fabric_contract_ids"]
    facade_tests = facts["facade_tests"]
    frontend_product_status = facts["frontend_product_status"]
    legacy_contract_ids = facts["legacy_contract_ids"]
    lineage_tests = facts["lineage_tests"]
    paths = facts["paths"]
    phase4_tests = facts["phase4_tests"]
    processing_tests = facts["processing_tests"]
    product_adapter_status = facts["product_adapter_status"]
    product_fixture_count = facts["product_fixture_count"]
    product_fixture_names = facts["product_fixture_names"]
    product_integration_tests = facts["product_integration_tests"]
    product_runtime_operation_ids = facts["product_runtime_operation_ids"]
    profile_ids = facts["profile_ids"]
    profile_tests = facts["profile_tests"]
    public_exports = facts["public_exports"]
    quality_modules = facts["quality_modules"]
    quality_tests = facts["quality_tests"]
    replay_tests = facts["replay_tests"]
    repo_root = facts["repo_root"]
    runtime_product_status = facts["runtime_product_status"]
    scientist_product_status = facts["scientist_product_status"]
    source_contract_tests = facts["source_contract_tests"]
    source_contract_v2_ids = facts["source_contract_v2_ids"]
    source_platform_tests = facts["source_platform_tests"]
    source_scorecard_records = facts["source_scorecard_records"]
    source_v2_bounded_read_count = facts["source_v2_bounded_read_count"]
    source_v2_classification_count = facts["source_v2_classification_count"]
    source_v2_dedupe_window_count = facts["source_v2_dedupe_window_count"]
    source_v2_field_policy_contract_count = facts["source_v2_field_policy_contract_count"]
    source_v2_field_policy_count = facts["source_v2_field_policy_count"]
    source_v2_field_policy_coverage_count = facts["source_v2_field_policy_coverage_count"]
    source_v2_non_replayable_reason_count = facts["source_v2_non_replayable_reason_count"]
    source_v2_processing_count = facts["source_v2_processing_count"]
    source_v2_replay_fixture_count = facts["source_v2_replay_fixture_count"]
    source_v2_replay_retention_count = facts["source_v2_replay_retention_count"]
    temporal_tests = facts["temporal_tests"]
    tests_by_plane = facts["tests_by_plane"]
    coverage = {
        "source_contracts": {
            "status": "implemented" if fabric_contract_ids and legacy_contract_ids else "missing",
            "fabric_registry_contracts": len(fabric_contract_ids),
            "legacy_connector_contracts": len(legacy_contract_ids),
            "source_contract_v2_contracts": len(source_contract_v2_ids),
            "contract_ids": sorted(set(fabric_contract_ids) | set(legacy_contract_ids)),
            "tests": source_contract_tests,
        },
        "source_platform": {
            "status": "implemented"
            if source_contract_v2_ids
            and len(source_scorecard_records) == len(source_contract_v2_ids)
            and source_v2_bounded_read_count == len(source_contract_v2_ids)
            and source_v2_replay_fixture_count == len(source_contract_v2_ids)
            and source_v2_non_replayable_reason_count == 0
            and source_v2_field_policy_coverage_count == len(source_contract_v2_ids)
            and _path_exists(paths["source_contracts_validator"])
            else "missing",
            "source_contract_v2_count": len(source_contract_v2_ids),
            "source_scorecard_count": len(source_scorecard_records),
            "replay_fixture_count": source_v2_replay_fixture_count,
            "non_replayable_reason_count": source_v2_non_replayable_reason_count,
            "classification_count": source_v2_classification_count,
            "field_access_policy_contract_count": source_v2_field_policy_contract_count,
            "field_access_policy_count": source_v2_field_policy_count,
            "field_policy_coverage_count": source_v2_field_policy_coverage_count,
            "bounded_read_evidence_count": source_v2_bounded_read_count,
            "tests": source_platform_tests,
        },
        "processing_guarantees": {
            "status": "implemented"
            if source_contract_v2_ids
            and source_v2_processing_count == len(source_contract_v2_ids)
            and source_v2_dedupe_window_count == len(source_contract_v2_ids)
            and source_v2_replay_retention_count == len(source_contract_v2_ids)
            and _path_exists(paths["processing_guarantees_validator"])
            else "missing",
            "processing_contract_count": source_v2_processing_count,
            "dedupe_window_count": source_v2_dedupe_window_count,
            "replay_retention_count": source_v2_replay_retention_count,
            "streaming_runtime": _path_exists(paths["streaming"]),
            "distributed_trust_gate": _has_token(
                paths["orchestrator"], "DistributedExecutionTrustContract"
            ),
            "benchmark_suite": _has_token(paths["benchmarks"], "benchmark_query_execution"),
            "tests": processing_tests,
        },
        "source_profiles": {
            "status": "implemented" if profile_ids else "missing",
            "profile_count": len(profile_ids),
            "profile_ids": profile_ids,
            "tests": profile_tests,
        },
        "replay_fixtures": {
            "status": "implemented"
            if source_contract_v2_ids
            and source_v2_replay_fixture_count == len(source_contract_v2_ids)
            and source_v2_non_replayable_reason_count == 0
            else "partial",
            "record_replay_store": _path_exists(paths["replay_store"]),
            "quarantine_module": _path_exists(paths["quarantine"]),
            "production_entrypoint_count": len(entrypoints),
            "contract_snapshot_count": len(fabric_contract_ids),
            "source_contract_v2_count": len(source_contract_v2_ids),
            "replay_fixture_count": source_v2_replay_fixture_count,
            "non_replayable_reason_count": source_v2_non_replayable_reason_count,
            "tests": replay_tests + source_platform_tests,
        },
        "quality_contracts": {
            "status": "implemented" if source_contract_v2_ids else "partial",
            "quality_module": _path_exists(paths["quality"]),
            "connector_quality_module_count": len(quality_modules),
            "profile_count": len(profile_ids),
            "contract_count": len(fabric_contract_ids),
            "source_contract_v2_count": len(source_contract_v2_ids),
            "tests": quality_tests + source_platform_tests,
        },
        "lineage_nodes_edges": {
            "status": "implemented" if _path_exists(paths["lineage"]) else "missing",
            "lineage_module": _path_exists(paths["lineage"]),
            "openlineage_export": _has_token(paths["lineage"], "export_openlineage_json"),
            "prov_export": _path_exists(paths["provo"]),
            "tests": lineage_tests
            + _existing_paths(repo_root, ["tests/unit/fabric/test_provenance.py"]),
        },
        "temporal_support": {
            "status": "implemented"
            if _path_exists(paths["world_query"]) and _path_exists(paths["snapshots"])
            else "missing",
            "world_query": _path_exists(paths["world_query"]),
            "snapshot_store": _path_exists(paths["snapshots"]),
            "runtime_temporal_adapter": _path_exists(paths["temporal_route"])
            and _path_exists(paths["temporal_service"]),
            "tests": temporal_tests,
        },
        "access_classification": {
            "status": "implemented"
            if _path_exists(paths["access_control"])
            and _path_exists(paths["column_mask"])
            and _path_exists(paths["pii_stage"])
            and source_contract_v2_ids
            and source_v2_field_policy_coverage_count == len(source_contract_v2_ids)
            else "partial",
            "access_control_module": _path_exists(paths["access_control"]),
            "column_mask_module": _path_exists(paths["column_mask"]),
            "pii_stage_module": _path_exists(paths["pii_stage"]),
            "source_contract_v2_count": len(source_contract_v2_ids),
            "field_access_policy_contract_count": source_v2_field_policy_contract_count,
            "field_access_policy_count": source_v2_field_policy_count,
            "field_policy_coverage_count": source_v2_field_policy_coverage_count,
            "tests": access_tests,
        },
        "observability_governance": {
            "status": "implemented"
            if _path_exists(paths["observability"])
            and _path_exists(paths["connector_governance_metadata"])
            and _path_exists(paths["quality_evidence"])
            else "missing",
            "slo_contract": _path_exists(paths["observability"]),
            "connector_governance_metadata": _path_exists(paths["connector_governance_metadata"]),
            "quality_evidence": _path_exists(paths["quality_evidence"]),
            "tests": phase4_tests,
        },
        "decision_data_envelope": {
            "status": decision_data_status,
            "decision_data_module": _path_exists(paths["decision_data"]),
            "trust_envelope_schema": _path_exists(paths["trust_envelope_schema"]),
            "coverage_report": _path_exists(paths["decision_data_coverage_report"]),
            "naked_decision_values": decision_data_report.get("summary", {}).get(
                "naked_decision_value_count"
            ),
            "typed_gap_states": [
                row.get("state")
                for row in decision_data_report.get("typed_gap_states", [])
                if isinstance(row, Mapping)
            ],
            "tests": decision_data_tests,
        },
        "discovery_intelligence": {
            "status": "implemented"
            if _path_exists(paths["catalog_discovery"])
            and _path_exists(paths["entity_resolution_models"])
            and _path_exists(paths["entity_resolution_store"])
            and _path_exists(paths["discovery_intelligence_validator"])
            and _path_exists(paths["discovery_eval_fixture"])
            and _path_exists(paths["discovery_intelligence_doc"])
            and bool(discovery_tests)
            else "missing",
            "semantic_catalog": _path_exists(paths["catalog_discovery"]),
            "source_contract_v2_count": len(source_contract_v2_ids),
            "eval_case_count": discovery_eval_case_count,
            "stale_invalidation": _has_token(paths["catalog_discovery"], "stale_filter"),
            "entity_override_audit": _has_token(
                paths["entity_resolution_models"], "EntityOverrideAuditRecord"
            )
            and _has_token(paths["entity_resolution_store"], "list_override_audit"),
            "graph_reasoning": _has_token(paths["world_kuzu"], "query_world_origin_trace")
            and _has_token(paths["world_kuzu"], "query_world_policy_impact"),
            "llm_calls": 0,
            "tests": discovery_tests,
        },
        "product_api_integration": {
            "status": "implemented"
            if all(
                status == "implemented"
                for status in (
                    runtime_product_status,
                    frontend_product_status,
                    scientist_product_status,
                    product_adapter_status,
                    compatibility_status,
                )
            )
            else "missing",
            "runtime_endpoints": product_runtime_operation_ids,
            "frontend_fixture_count": product_fixture_count,
            "required_frontend_fixture_count": len(product_fixture_names),
            "scientist_trust_gate": _path_exists(paths["scientist_fabric_trust_gate"]),
            "product_adapters": product_adapter_status,
            "compatibility_bridges": compatibility_status,
            "validator": _rel(paths["product_integration_validator"], repo_root),
            "tests": product_integration_tests,
        },
        "public_facade_exports": {
            "status": "implemented" if public_exports else "missing",
            "export_count": len(public_exports),
            "exports": public_exports,
            "tests": facade_tests,
        },
        "tests_by_plane": tests_by_plane,
    }
    return coverage
