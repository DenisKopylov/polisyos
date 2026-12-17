"""Surface Semantics responsibilities for the Fabric baseline inventory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tools.quality.validation.fabric_best_in_class_common import (
    _has_token,
    _path_exists,
    _rel,
    _status_if,
    _surface,
)


def build_semantics_surfaces(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    discovery_eval_case_count = facts["discovery_eval_case_count"]
    discovery_eval_payload = facts["discovery_eval_payload"]
    discovery_tests = facts["discovery_tests"]
    fabric_contract_ids = facts["fabric_contract_ids"]
    paths = facts["paths"]
    phase4_tests = facts["phase4_tests"]
    profile_ids = facts["profile_ids"]
    quality_modules = facts["quality_modules"]
    quality_tests = facts["quality_tests"]
    repo_root = facts["repo_root"]
    source_contract_tests = facts["source_contract_tests"]
    source_contract_v2_ids = facts["source_contract_v2_ids"]
    source_platform_tests = facts["source_platform_tests"]
    source_scorecard_records = facts["source_scorecard_records"]
    return [
        _surface(
            surface_id="semantics.quality_indicators",
            plane="semantics",
            status=_status_if(_path_exists(paths["quality"]) and bool(quality_tests)),
            priority="P1",
            title="Metric-level quality indicators",
            description="Quality indicator scoring, finite-value guards, and metric fitness reports.",
            source_files=[
                _rel(paths["quality"], repo_root),
                _rel(paths["fitness_report"], repo_root),
            ],
            tests=quality_tests,
            docs=["docs/reference/fabric/quality.md"],
            evidence={
                "quality_module": _path_exists(paths["quality"]),
                "fitness_report_module": _path_exists(paths["fitness_report"]),
                "quality_tests": quality_tests,
            },
        ),
        _surface(
            surface_id="semantics.connector_quality_validators",
            plane="semantics",
            status=_status_if(bool(quality_modules) and bool(quality_tests)),
            priority="P1",
            title="Connector-level quality validators",
            description="Completeness, consistency, freshness, statistics, and validator modules for source outputs.",
            source_files=quality_modules,
            tests=quality_tests,
            docs=["docs/reference/fabric/quality.md"],
            evidence={
                "quality_module_count": len(quality_modules),
                "quality_modules": quality_modules,
            },
        ),
        _surface(
            surface_id="semantics.source_quality_contract_coverage",
            plane="semantics",
            status=_status_if(
                bool(source_contract_v2_ids)
                and _path_exists(paths["source_contracts_validator"])
                and bool(source_platform_tests),
                partial_when_false=True,
            ),
            priority="P1",
            title="Quality-contract coverage by source contract/profile",
            description=(
                "SourceContract v2 snapshot carries quality-contract refs and "
                "required quality checks for production source contracts."
            ),
            source_files=[
                _rel(paths["quality"], repo_root),
                _rel(paths["builtin_profiles"], repo_root),
                _rel(paths["fabric_contract_snapshot"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
            ],
            tests=quality_tests + source_contract_tests + source_platform_tests,
            docs=[
                "docs/reference/fabric/quality.md",
                "docs/reference/fabric/profiles.md",
                "docs/reference/fabric/source-platform.md",
            ],
            evidence={
                "contract_count": len(fabric_contract_ids),
                "source_contract_v2_count": len(source_contract_v2_ids),
                "profile_count": len(profile_ids),
                "quality_validator_module_count": len(quality_modules),
            },
            follow_up=("Phase 6: propagate source quality states into decision-data envelopes."),
        ),
        _surface(
            surface_id="semantics.source_scorecards",
            plane="semantics",
            status=_status_if(
                _path_exists(paths["scorecard"])
                and _path_exists(paths["source_scorecard_schema"])
                and bool(source_scorecard_records)
                and bool(source_platform_tests)
            ),
            priority="P1",
            title="Generated source scorecards",
            description=(
                "Scorecards summarize freshness, reliability, schema drift, quality, "
                "contract violations, quarantine, replay, latency, and source trust."
            ),
            source_files=[
                _rel(paths["scorecard"], repo_root),
                _rel(paths["source_scorecard_schema"], repo_root),
                _rel(paths["source_scorecard_snapshot"], repo_root),
            ],
            tests=source_platform_tests,
            docs=["docs/reference/fabric/source-platform.md"],
            evidence={
                "schema": _rel(paths["source_scorecard_schema"], repo_root),
                "snapshot": _rel(paths["source_scorecard_snapshot"], repo_root),
                "scorecard_count": len(source_scorecard_records),
                "required_dimensions": [
                    "freshness",
                    "reliability",
                    "schema_drift",
                    "quality",
                    "replay_success",
                ],
            },
        ),
        _surface(
            surface_id="semantics.semantic_dataset_catalog",
            plane="semantics",
            status=_status_if(
                _path_exists(paths["catalog_discovery"])
                and _has_token(paths["catalog_discovery"], "class SemanticDatasetCatalog")
                and _has_token(paths["catalog_discovery"], "DatasetDiscoveryEvidence")
                and _has_token(paths["catalog_discovery"], "SourceContract")
                and _path_exists(paths["discovery_intelligence_doc"])
                and bool(discovery_tests)
            ),
            priority="P1",
            title="SourceContract-backed semantic dataset catalog",
            description=(
                "Offline-first catalog builds one explainable discovery document per "
                "production SourceContract and carries source, profile, quality, access, "
                "trust, owner, and reviewer evidence on each ranked candidate."
            ),
            source_files=[
                _rel(paths["catalog_discovery"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
                _rel(paths["discovery_intelligence_validator"], repo_root),
            ],
            tests=discovery_tests,
            docs=["docs/reference/fabric/discovery-intelligence.md"],
            evidence={
                "source_contract_v2_count": len(source_contract_v2_ids),
                "embedding_model": "hashing-bow-dataset-v1",
                "llm_calls": 0,
                "candidate_evidence": _has_token(
                    paths["catalog_discovery"], "DatasetDiscoveryEvidence"
                ),
            },
        ),
        _surface(
            surface_id="semantics.stale_embedding_invalidation",
            plane="semantics",
            status=_status_if(
                _path_exists(paths["catalog_discovery"])
                and _has_token(paths["catalog_discovery"], "def mark_stale")
                and _has_token(paths["catalog_discovery"], "def refresh")
                and _has_token(paths["catalog_discovery"], "fingerprint")
                and _has_token(paths["catalog_discovery"], "stale_filter")
                and bool(discovery_tests)
            ),
            priority="P1",
            title="Stale semantic-vector invalidation",
            description=(
                "Dataset vectors are rebuilt when SourceContract, source metadata, profile, "
                "quality, access, or trust evidence changes; stale entries are filtered by "
                "default and labelled when explicitly requested."
            ),
            source_files=[_rel(paths["catalog_discovery"], repo_root)],
            tests=discovery_tests,
            docs=["docs/reference/fabric/discovery-intelligence.md"],
            evidence={
                "mark_stale": _has_token(paths["catalog_discovery"], "def mark_stale"),
                "refresh": _has_token(paths["catalog_discovery"], "def refresh"),
                "fingerprint": _has_token(paths["catalog_discovery"], "fingerprint"),
                "stale_filter": _has_token(paths["catalog_discovery"], "stale_filter"),
            },
        ),
        _surface(
            surface_id="semantics.nl_to_dataset_resolution_eval",
            plane="semantics",
            status=_status_if(
                _path_exists(paths["catalog_discovery"])
                and _path_exists(paths["discovery_intelligence_validator"])
                and _path_exists(paths["discovery_eval_fixture"])
                and discovery_eval_case_count > 0
                and _has_token(paths["catalog_discovery"], "DatasetResolutionPlan")
                and _has_token(paths["catalog_discovery"], "evaluate_benchmark")
                and bool(discovery_tests)
            ),
            priority="P1",
            title="Explainable NL-to-dataset resolution and eval pack",
            description=(
                "Natural-language discovery returns ranked candidates with deterministic "
                "lexical fallback, no LLM calls, relevance cases, and false-positive budget."
            ),
            source_files=[
                _rel(paths["catalog_discovery"], repo_root),
                _rel(paths["discovery_eval_fixture"], repo_root),
                _rel(paths["discovery_intelligence_validator"], repo_root),
            ],
            tests=discovery_tests,
            docs=["docs/reference/fabric/discovery-intelligence.md"],
            evidence={
                "eval_case_count": discovery_eval_case_count,
                "minimum_pass_rate": discovery_eval_payload.get("minimum_pass_rate"),
                "maximum_false_positive_failures": discovery_eval_payload.get(
                    "maximum_false_positive_failures"
                ),
                "llm_calls": 0,
            },
        ),
        _surface(
            surface_id="semantics.schema_governance_snapshot_gate",
            plane="semantics",
            status=_status_if(
                _path_exists(paths["schema_governance"]) and bool(source_contract_tests)
            ),
            priority="P1",
            title="Schema governance snapshot gate",
            description="Governance check for connector contract evolution and committed snapshots.",
            source_files=[
                _rel(paths["schema_governance"], repo_root),
                _rel(paths["fabric_contract_snapshot"], repo_root),
            ],
            tests=source_contract_tests,
            docs=["docs/reference/fabric/schema-compatibility.md"],
            evidence={
                "validator": _rel(paths["schema_governance"], repo_root),
                "contract_snapshot": _rel(paths["fabric_contract_snapshot"], repo_root),
            },
        ),
        _surface(
            surface_id="semantics.fabric_quality_governance_evidence",
            plane="semantics",
            status=_status_if(
                _path_exists(paths["quality_evidence"])
                and _path_exists(paths["scientist_quality_gate"])
                and bool(phase4_tests)
            ),
            priority="P1",
            title="Fabric quality evidence propagation",
            description=(
                "Normalized Fabric quality evidence is exported from quality reports "
                "and attached to Scientist governance state."
            ),
            source_files=[
                _rel(paths["quality_evidence"], repo_root),
                _rel(paths["scientist_quality_gate"], repo_root),
            ],
            tests=phase4_tests,
            docs=[
                "docs/reference/fabric/quality.md",
                "docs/reference/fabric/observability-governance.md",
            ],
            evidence={
                "quality_evidence_builder": _has_token(
                    paths["quality_evidence"],
                    "build_fabric_quality_governance_evidence",
                ),
                "scientist_state_key": _has_token(
                    paths["scientist_quality_gate"],
                    "fabric_quality_evidence",
                ),
            },
        ),
    ]
