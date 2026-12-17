"""Surface Trust responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tools.quality.validation.fabric_best_in_class_common import (
    _existing_paths,
    _has_token,
    _path_exists,
    _rel,
    _status_if,
    _surface,
)


def build_trust_surfaces(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    access_tests = facts["access_tests"]
    compatibility_status = facts["compatibility_status"]
    decision_data_report = facts["decision_data_report"]
    decision_data_status = facts["decision_data_status"]
    decision_data_tests = facts["decision_data_tests"]
    discovery_tests = facts["discovery_tests"]
    facade_tests = facts["facade_tests"]
    frontend_product_status = facts["frontend_product_status"]
    ir_connectors = facts["ir_connectors"]
    lex_adapter_status = facts["lex_adapter_status"]
    lineage_tests = facts["lineage_tests"]
    paths = facts["paths"]
    phase4_tests = facts["phase4_tests"]
    product_adapter_status = facts["product_adapter_status"]
    product_fixture_count = facts["product_fixture_count"]
    product_fixture_names = facts["product_fixture_names"]
    product_integration_tests = facts["product_integration_tests"]
    product_runtime_operation_ids = facts["product_runtime_operation_ids"]
    public_exports = facts["public_exports"]
    repo_root = facts["repo_root"]
    runtime_product_status = facts["runtime_product_status"]
    scientist_product_status = facts["scientist_product_status"]
    source_contract_v2_ids = facts["source_contract_v2_ids"]
    source_platform_tests = facts["source_platform_tests"]
    source_v2_classification_count = facts["source_v2_classification_count"]
    source_v2_field_policy_contract_count = facts["source_v2_field_policy_contract_count"]
    source_v2_field_policy_count = facts["source_v2_field_policy_count"]
    source_v2_field_policy_coverage_count = facts["source_v2_field_policy_coverage_count"]
    source_v2_owner_reviewer_count = facts["source_v2_owner_reviewer_count"]
    tests_by_plane = facts["tests_by_plane"]
    return [
        _surface(
            surface_id="trust.fabric_slo_error_budget_gate",
            plane="trust",
            status=_status_if(
                _path_exists(paths["observability"])
                and _path_exists(paths["core_metrics_base"])
                and _path_exists(paths["core_metrics_parts"])
                and bool(phase4_tests)
            ),
            priority="P1",
            title="Fabric SLI/SLO and error-budget gate",
            description=(
                "Fabric defines the release-blocking SLI set, evaluates SLO burn, "
                "records SLI/burn metrics, and blocks P0/P1 feature expansion."
            ),
            source_files=[
                _rel(paths["observability"], repo_root),
                _rel(paths["core_metrics_base"], repo_root),
                _rel(paths["core_metrics_parts"], repo_root),
            ],
            tests=phase4_tests
            + _existing_paths(repo_root, ["tests/unit/fabric/test_fabric_observability.py"]),
            docs=["docs/reference/fabric/observability-governance.md"],
            evidence={
                "sli_enum": _has_token(paths["observability"], "class FabricSLIName"),
                "slo_targets": _has_token(paths["observability"], "DEFAULT_FABRIC_SLO_TARGETS"),
                "error_budget_gate": _has_token(
                    paths["observability"],
                    "assert_fabric_feature_expansion_allowed",
                ),
                "sli_metric": _has_token(paths["core_metrics_base"], "polisyos_fabric_sli_value"),
                "burn_metric": _has_token(
                    paths["core_metrics_base"],
                    "polisyos_fabric_error_budget_burn_ratio",
                ),
            },
        ),
        _surface(
            surface_id="trust.connector_governance_metadata",
            plane="trust",
            status=_status_if(
                _path_exists(paths["connector_governance_metadata"])
                and ir_connectors is not None
                and bool(phase4_tests)
            ),
            priority="P1",
            title="Production connector governance metadata",
            description=(
                "Production connectors expose schema, quality, SLA, access classification, "
                "and owner metadata with a validator-backed inventory check."
            ),
            source_files=[_rel(paths["connector_governance_metadata"], repo_root)]
            + ([_rel(ir_connectors, repo_root)] if ir_connectors is not None else []),
            tests=phase4_tests
            + _existing_paths(
                repo_root,
                ["tests/unit/fabric/connectors/test_protocol_compliance.py"],
            ),
            docs=[
                "docs/reference/fabric/connectors.md",
                "docs/reference/fabric/observability-governance.md",
            ],
            evidence={
                "metadata_validator": _has_token(
                    paths["connector_governance_metadata"],
                    "validate_connector_governance_metadata",
                ),
                "schema_governance": ir_connectors is not None
                and _has_token(ir_connectors, "schema_governance"),
                "quality_governance": ir_connectors is not None
                and _has_token(ir_connectors, "quality_governance"),
                "sla": ir_connectors is not None and _has_token(ir_connectors, "ConnectorSLASpec"),
            },
        ),
        _surface(
            surface_id="trust.source_contract_access_retention_slo",
            plane="trust",
            status=_status_if(
                bool(source_contract_v2_ids)
                and source_v2_classification_count == len(source_contract_v2_ids)
                and source_v2_owner_reviewer_count == len(source_contract_v2_ids)
                and bool(source_platform_tests)
            ),
            priority="P1",
            title="SourceContract access, retention, owner, reviewer, and SLO metadata",
            description=(
                "Production SourceContract v2 records carry classification, retention, "
                "owner/reviewer, and source SLO metadata before production visibility."
            ),
            source_files=[
                _rel(paths["source_contract_v2"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
                _rel(paths["source_contracts_validator"], repo_root),
            ],
            tests=source_platform_tests + phase4_tests,
            docs=[
                "docs/reference/fabric/source-platform.md",
                "docs/reference/fabric/observability-governance.md",
            ],
            evidence={
                "source_contract_v2_count": len(source_contract_v2_ids),
                "classification_count": source_v2_classification_count,
                "owner_reviewer_count": source_v2_owner_reviewer_count,
            },
        ),
        _surface(
            surface_id="trust.source_deprecation_sunset_policy",
            plane="trust",
            status=_status_if(
                _has_token(paths["source_contract_v2"], "SourceDeprecationPolicy")
                and _has_token(paths["source_platform_doc"], "Deprecation And Sunset Policy")
                and bool(source_platform_tests)
            ),
            priority="P2",
            title="Source deprecation and sunset policy",
            description=(
                "SourceContract v2 models deprecated/sunset status with owner-reviewed "
                "reason, migration note, replacement, and retained historical replay."
            ),
            source_files=[
                _rel(paths["source_contract_v2"], repo_root),
                _rel(paths["source_platform_doc"], repo_root),
            ],
            tests=source_platform_tests,
            docs=["docs/reference/fabric/source-platform.md"],
            evidence={
                "deprecation_model": _has_token(
                    paths["source_contract_v2"], "SourceDeprecationPolicy"
                ),
                "sunset_doc": _has_token(
                    paths["source_platform_doc"], "Deprecation And Sunset Policy"
                ),
            },
        ),
        _surface(
            surface_id="trust.lineage_nodes_edges",
            plane="trust",
            status=_status_if(_path_exists(paths["lineage"]) and bool(lineage_tests)),
            priority="P1",
            title="Lineage graph nodes, edges, trace, and impact APIs",
            description="FabricLineageTracker records source, schema, dataset, transform, query, and claim lineage.",
            source_files=[_rel(paths["lineage"], repo_root)],
            tests=lineage_tests,
            docs=["docs/reference/fabric/lineage.md"],
            evidence={
                "trace_value_origin": _has_token(paths["lineage"], "trace_value_origin"),
                "trace_column_lineage": _has_token(paths["lineage"], "trace_column_lineage"),
                "impact_analysis": _has_token(paths["lineage"], "impact_analysis"),
            },
        ),
        _surface(
            surface_id="trust.openlineage_export",
            plane="trust",
            status=_status_if(
                _path_exists(paths["lineage"])
                and _has_token(paths["lineage"], "export_openlineage_json")
                and "tests/unit/fabric/test_lineage.py" in lineage_tests
            ),
            priority="P2",
            title="OpenLineage export",
            description="OpenLineage-shaped export for Fabric provenance graphs.",
            source_files=[_rel(paths["lineage"], repo_root)],
            tests=_existing_paths(repo_root, ["tests/unit/fabric/test_lineage.py"]),
            docs=["docs/reference/fabric/lineage.md"],
            evidence={
                "export_openlineage_json": _has_token(paths["lineage"], "export_openlineage_json")
            },
        ),
        _surface(
            surface_id="trust.prov_export",
            plane="trust",
            status=_status_if(
                _path_exists(paths["provo"])
                and "tests/unit/fabric/test_provenance.py" in tests_by_plane["trust"]
            ),
            priority="P2",
            title="W3C PROV export",
            description="PROV-O JSON-LD and PROV-JSON export surface for governed provenance.",
            source_files=[_rel(paths["provo"], repo_root)],
            tests=_existing_paths(repo_root, ["tests/unit/fabric/test_provenance.py"]),
            docs=["docs/reference/fabric/lineage.md"],
            evidence={
                "prov_o_export": _has_token(paths["provo"], "PROV-O"),
                "prov_json_export": _has_token(paths["provo"], "PROV-JSON"),
            },
        ),
        _surface(
            surface_id="trust.runtime_lineage_adapter",
            plane="trust",
            status=_status_if(
                _path_exists(paths["lineage_route"])
                and _path_exists(paths["lineage_service"])
                and "tests/unit/runtime/http/test_lineage_api.py" in tests_by_plane["trust"]
            ),
            priority="P1",
            title="Runtime lineage API adapter",
            description="HTTP route/service adapter for trace and impact lookup over Fabric lineage.",
            source_files=[
                _rel(paths["lineage_route"], repo_root),
                _rel(paths["lineage_service"], repo_root),
            ],
            tests=_existing_paths(repo_root, ["tests/unit/runtime/http/test_lineage_api.py"]),
            docs=["docs/reference/fabric/lineage.md", "docs/reference/api/index.md"],
            evidence={
                "route": _path_exists(paths["lineage_route"]),
                "service": _path_exists(paths["lineage_service"]),
            },
        ),
        _surface(
            surface_id="trust.entity_resolution_override_governance",
            plane="trust",
            status=_status_if(
                _path_exists(paths["entity_resolution_models"])
                and _path_exists(paths["entity_resolution_store"])
                and _has_token(paths["entity_resolution_models"], "EntityOverrideAuditRecord")
                and _has_token(paths["entity_resolution_models"], "EntityOverrideEnvelope")
                and _has_token(paths["entity_resolution_store"], "merge_governance_ref")
                and _has_token(paths["entity_resolution_store"], "list_override_audit")
                and bool(discovery_tests)
            ),
            priority="P1",
            title="Entity override provenance and merge governance",
            description=(
                "Entity matches remain candidates until an accepted/rejected override is "
                "persisted with actor, reason, provenance, append-only audit evidence, "
                "and merge-governance reference for accepted canonical writes."
            ),
            source_files=[
                _rel(paths["entity_resolution_models"], repo_root),
                _rel(paths["entity_resolution_store"], repo_root),
            ],
            tests=discovery_tests,
            docs=["docs/reference/fabric/discovery-intelligence.md"],
            evidence={
                "override_audit_model": _has_token(
                    paths["entity_resolution_models"], "EntityOverrideAuditRecord"
                ),
                "override_envelope": _has_token(
                    paths["entity_resolution_models"], "EntityOverrideEnvelope"
                ),
                "merge_governance_required": _has_token(
                    paths["entity_resolution_store"], "merge_governance_ref"
                ),
                "append_only_index": _has_token(
                    paths["entity_resolution_store"], "entity_resolution_overrides.jsonl"
                ),
            },
        ),
        _surface(
            surface_id="trust.access_classification",
            plane="trust",
            status=_status_if(
                _path_exists(paths["access_control"])
                and _path_exists(paths["column_mask"])
                and _path_exists(paths["pii_stage"])
                and bool(source_contract_v2_ids)
                and source_v2_field_policy_coverage_count == len(source_contract_v2_ids)
                and bool(access_tests)
            ),
            priority="P1",
            title="Field-level access classification and masking inventory",
            description=(
                "Access policies, column masking, PII staging, and SourceContract v2 "
                "field policies prove classification coverage for every production "
                "schema field or a wildcard template surface."
            ),
            source_files=[
                _rel(paths["access_control"], repo_root),
                _rel(paths["column_mask"], repo_root),
                _rel(paths["pii_stage"], repo_root),
                _rel(paths["source_contract_v2"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
            ],
            tests=access_tests,
            docs=["docs/reference/fabric/time-travel.md", "docs/reference/fabric/quality.md"],
            evidence={
                "access_control_module": _path_exists(paths["access_control"]),
                "column_mask_module": _path_exists(paths["column_mask"]),
                "pii_stage_module": _path_exists(paths["pii_stage"]),
                "source_contract_v2_count": len(source_contract_v2_ids),
                "field_access_policy_contract_count": source_v2_field_policy_contract_count,
                "field_access_policy_count": source_v2_field_policy_count,
                "field_policy_coverage_count": source_v2_field_policy_coverage_count,
                "access_tests": access_tests,
            },
        ),
        _surface(
            surface_id="trust.fabric_decision_envelope",
            plane="trust",
            status=decision_data_status,
            priority="P1",
            title="Fabric decision envelope",
            description=(
                "Fabric-level envelope binding source, quality, lineage, replay, temporal, "
                "and access state into a single decision-bearing contract."
            ),
            source_files=[
                _rel(paths["decision_data"], repo_root),
                _rel(paths["trust_envelope_schema"], repo_root),
                _rel(paths["runs_route"], repo_root),
                _rel(paths["lineage_service"], repo_root),
            ],
            tests=decision_data_tests,
            docs=[
                "docs/plans/active/FABRIC_BEST_IN_CLASS_PLAN.md",
                "docs/reference/fabric/best-in-class-inventory.md",
            ],
            evidence={
                "coverage_report": _rel(paths["decision_data_coverage_report"], repo_root),
                "required_contracts": decision_data_report.get("required_contracts", {}),
            },
            follow_up=(
                None
                if decision_data_status == "implemented"
                else "Phase 6: define and gate Fabric decision-envelope contract."
            ),
        ),
        _surface(
            surface_id="trust.fabric_decision_reason_codes",
            plane="trust",
            status=decision_data_status,
            priority="P2",
            title="Reason codes for decision-bearing unknown states",
            description=(
                "Decision-bearing untraced, unknown_quality, restricted, non_replayable, "
                "and unsupported_temporal_scope states carry required reason metadata."
            ),
            source_files=[
                _rel(paths["decision_data"], repo_root),
                _rel(paths["decision_data_coverage"], repo_root),
            ],
            tests=decision_data_tests,
            docs=["docs/plans/active/FABRIC_BEST_IN_CLASS_PLAN.md"],
            evidence={
                "typed_gap_states": decision_data_report.get("typed_gap_states", []),
                "naked_decision_values": decision_data_report.get("naked_decision_values", []),
            },
            follow_up=(
                None
                if decision_data_status == "implemented"
                else "Phase 6 ratchet: add reason-code taxonomy and CI check."
            ),
        ),
        _surface(
            surface_id="trust.runtime_fabric_product_api",
            plane="trust",
            status=runtime_product_status,
            priority="P1",
            title="Runtime Fabric product API endpoints",
            description=(
                "Runtime exposes source scorecards, quality/trust batch lookup, replay, "
                "and impact analysis through additive Fabric endpoints published in "
                "OpenAPI and the generated client."
            ),
            source_files=[
                _rel(paths["fabric_route"], repo_root),
                _rel(paths["fabric_service"], repo_root),
                _rel(paths["runtime_openapi"], repo_root),
                _rel(paths["runtime_client_ts"], repo_root),
            ],
            tests=product_integration_tests,
            docs=["docs/reference/fabric/product-api-integration.md"],
            evidence={
                "operation_ids": product_runtime_operation_ids,
                "route": _path_exists(paths["fabric_route"]),
                "service": _path_exists(paths["fabric_service"]),
                "openapi": _path_exists(paths["runtime_openapi"]),
                "client": _path_exists(paths["runtime_client_ts"]),
            },
        ),
        _surface(
            surface_id="trust.frontend_fabric_contract_fixtures",
            plane="trust",
            status=frontend_product_status,
            priority="P1",
            title="Frontend Fabric product contract fixtures",
            description=(
                "Dashboard contract fixtures cover Quantity, provenance hover, Trust "
                "View, temporal scrubber, policy diff, counterfactual layer, scorecards, "
                "replay, and impact analysis payloads."
            ),
            source_files=[
                _rel(paths["dashboard_fixture_registry"], repo_root),
                _rel(paths["dashboard_validators"], repo_root),
                _rel(paths["dashboard_fabric_decision_adapter"], repo_root),
                _rel(paths["dashboard_fabric_decision_hook"], repo_root),
            ],
            tests=_existing_paths(
                repo_root,
                [
                    "apps/runtime-dashboard/src/test/contracts/contractFixtures.test.ts",
                    "apps/runtime-dashboard/src/shared/ui/quantity/fabric-decision-data.test.tsx",
                    "apps/runtime-dashboard/src/api/hooks/useRunFabricDecisionData.test.tsx",
                ],
            ),
            docs=["docs/reference/fabric/product-api-integration.md"],
            evidence={
                "fixture_count": product_fixture_count,
                "required_fixture_count": len(product_fixture_names),
                "fixtures": product_fixture_names,
                "fabric_decision_data_adapter": _has_token(
                    paths["dashboard_fabric_decision_adapter"],
                    "fabricDecisionDataToQuantityValue",
                ),
                "fabric_decision_data_hook": _has_token(
                    paths["dashboard_fabric_decision_hook"], "useRunFabricDecisionData"
                ),
            },
        ),
        _surface(
            surface_id="trust.scientist_fabric_trust_governance",
            plane="trust",
            status=scientist_product_status,
            priority="P1",
            title="Scientist readiness cap from Fabric trust metadata",
            description=(
                "Scientist governance consumes Fabric quality, lineage, freshness, "
                "access, and source-trust metadata to cap decision readiness."
            ),
            source_files=[
                _rel(paths["scientist_fabric_trust_gate"], repo_root),
                _rel(paths["scientist_readiness"], repo_root),
            ],
            tests=product_integration_tests,
            docs=["docs/reference/fabric/product-api-integration.md"],
            evidence={
                "pass": _path_exists(paths["scientist_fabric_trust_gate"]),
                "readiness_cap": _has_token(paths["scientist_readiness"], "fabric_readiness_cap"),
            },
        ),
        _surface(
            surface_id="trust.product_evidence_adapters",
            plane="trust",
            status=product_adapter_status,
            priority="P2",
            title="Scholar, Lex, and Foundry Fabric evidence adapters",
            description=(
                "Shared Fabric evidence paths feed Scholar citations, Lex evidence, "
                "Foundry calibration weights, and uncertainty inflation."
            ),
            source_files=[
                _rel(paths["product_integration"], repo_root),
                _rel(paths["scholar_provenance"], repo_root),
                _rel(paths["lex_provenance_facade"], repo_root),
                _rel(paths["lex_provenance"], repo_root),
                _rel(paths["foundry_calibration_fabric"], repo_root),
                _rel(paths["foundry_uncertainty_fabric"], repo_root),
            ],
            tests=product_integration_tests,
            docs=["docs/reference/fabric/product-api-integration.md"],
            evidence={
                "fabric_evidence_path": _has_token(
                    paths["product_integration"], "FabricProductEvidencePath"
                ),
                "scholar": _has_token(paths["scholar_provenance"], "ScholarFabricCitation"),
                "lex": lex_adapter_status,
                "foundry_calibration": _has_token(
                    paths["foundry_calibration_fabric"], "FabricCalibrationContext"
                ),
                "foundry_uncertainty": _has_token(
                    paths["foundry_uncertainty_fabric"], "FabricUncertaintyContext"
                ),
            },
        ),
        _surface(
            surface_id="trust.fabric_compatibility_bridges",
            plane="trust",
            status=compatibility_status,
            priority="P2",
            title="Fabric compatibility bridge governance",
            description=(
                "Temporary product/API bridges carry owner, reason, sunset date, and "
                "migration issue metadata while root Fabric facade exports stay stable."
            ),
            source_files=[
                _rel(paths["compatibility"], repo_root),
                _rel(paths["product_integration_validator"], repo_root),
                _rel(paths["product_integration_doc"], repo_root),
            ],
            tests=product_integration_tests,
            docs=["docs/reference/fabric/product-api-integration.md"],
            evidence={
                "bridge_registry": _has_token(
                    paths["compatibility"], "FABRIC_COMPATIBILITY_BRIDGES"
                ),
                "sunset_dates": _has_token(paths["compatibility"], "sunset_date"),
                "migration_issues": _has_token(paths["compatibility"], "migration_issue"),
                "root_facade_unchanged": not _has_token(
                    paths["fabric_facade"], "FabricProductEvidencePath"
                ),
            },
        ),
        _surface(
            surface_id="trust.public_facade_exports",
            plane="trust",
            status=_status_if(
                {
                    "WorldQueryError",
                    "WorldQueryRequest",
                    "execute_world_query",
                    "fabric_get_data",
                    "query_claims",
                    "query_events",
                    "query_world_table",
                    "run_connectors_ingestion",
                    "world",
                }.issubset(public_exports)
            ),
            priority="P2",
            title="Stable public facade exports",
            description="Root Fabric package exports the supported ingestion and world-query facade.",
            source_files=[_rel(paths["fabric_facade"], repo_root)],
            tests=facade_tests,
            docs=["docs/reference/fabric/index.md"],
            evidence={
                "export_count": len(public_exports),
                "exports": public_exports,
            },
        ),
    ]
