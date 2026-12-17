"""Surface World responsibilities for the Fabric baseline inventory."""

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


def build_world_surfaces(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    discovery_tests = facts["discovery_tests"]
    paths = facts["paths"]
    repo_root = facts["repo_root"]
    temporal_tests = facts["temporal_tests"]
    return [
        _surface(
            surface_id="world.bitemporal_world_query",
            plane="world",
            status=_status_if(
                _path_exists(paths["world_query"])
                and _has_token(paths["world_query"], "as_of_tx_time")
                and _has_token(paths["world_query"], "as_of_valid_time")
                and bool(temporal_tests)
            ),
            priority="P1",
            title="Bitemporal world-query support",
            description="World queries support transaction-time and valid-time filters.",
            source_files=[_rel(paths["world_query"], repo_root)],
            tests=temporal_tests,
            docs=["docs/reference/fabric/time-travel.md"],
            evidence={
                "as_of_tx_time": _has_token(paths["world_query"], "as_of_tx_time"),
                "as_of_valid_time": _has_token(paths["world_query"], "as_of_valid_time"),
                "temporal_tests": temporal_tests,
            },
        ),
        _surface(
            surface_id="world.snapshot_branch_surface",
            plane="world",
            status=_status_if(
                _path_exists(paths["snapshots"])
                and _has_token(paths["snapshots"], "create_world_branch")
                and _has_token(paths["snapshots"], "merge_world_branch")
                and _has_token(paths["snapshots"], "update_world_branch_head")
                and _has_token(paths["snapshots"], "delete_world_branch")
                and _path_exists(paths["world_branch_schema"])
                and _path_exists(paths["scenario_branch_schema"])
                and _has_token(paths["snapshots"], "_validate_snapshot_retention_governance")
                and _has_token(paths["retention"], "SnapshotDeletionImpact")
            ),
            priority="P1",
            title="Snapshot, branch, merge, governance, and retention surface",
            description=(
                "World snapshot store supports retained snapshots, governed branches, "
                "merge policy, scenario contracts, and GC metadata."
            ),
            source_files=[
                _rel(paths["snapshots"], repo_root),
                _rel(paths["retention"], repo_root),
                _rel(paths["world_branch_schema"], repo_root),
                _rel(paths["scenario_branch_schema"], repo_root),
            ],
            tests=temporal_tests,
            docs=["docs/reference/fabric/time-travel.md"],
            evidence={
                "create_world_branch": _has_token(paths["snapshots"], "create_world_branch"),
                "merge_world_branch": _has_token(paths["snapshots"], "merge_world_branch"),
                "update_world_branch_head": _has_token(
                    paths["snapshots"], "update_world_branch_head"
                ),
                "delete_world_branch": _has_token(paths["snapshots"], "delete_world_branch"),
                "export_world_branch_governance": _has_token(
                    paths["snapshots"], "export_world_branch_governance"
                ),
                "gc_world_snapshots": _has_token(paths["snapshots"], "gc_world_snapshots"),
                "world_branch_schema": _path_exists(paths["world_branch_schema"]),
                "scenario_branch_schema": _path_exists(paths["scenario_branch_schema"]),
                "legal_hold_encryption_gate": _has_token(
                    paths["snapshots"], "_validate_snapshot_retention_governance"
                ),
                "deletion_impact_record": _has_token(paths["retention"], "SnapshotDeletionImpact"),
            },
        ),
        _surface(
            surface_id="world.correction_revocation_mutations",
            plane="world",
            status=_status_if(
                _path_exists(paths["world_segments"])
                and _has_token(paths["world_segments"], "WorldMutationKind")
                and _has_token(paths["world_segments"], "parse_world_mutation_notes")
                and _has_token(paths["world_emit"], "mutation_kind")
            ),
            priority="P1",
            title="Append-only correction and revocation metadata",
            description=(
                "World fact emission can attach typed correction, revocation, branch, "
                "and scenario mutation metadata without overwriting prior facts."
            ),
            source_files=[
                _rel(paths["world_segments"], repo_root),
                _rel(paths["world_emit"], repo_root),
            ],
            tests=_existing_paths(repo_root, ["tests/unit/fabric/test_world_branch_governance.py"]),
            docs=["docs/reference/fabric/time-travel.md"],
            evidence={
                "mutation_enum": _has_token(paths["world_segments"], "WorldMutationKind"),
                "correction_required_fields": _has_token(
                    paths["world_segments"], "WorldMutationKind.CORRECTION"
                ),
                "revocation_required_fields": _has_token(
                    paths["world_segments"], "WorldMutationKind.REVOCATION"
                ),
                "emitter_support": _has_token(paths["world_emit"], "mutation_kind"),
            },
        ),
        _surface(
            surface_id="world.temporal_runtime_adapter",
            plane="world",
            status=_status_if(
                _path_exists(paths["temporal_route"])
                and _path_exists(paths["temporal_service"])
                and "tests/unit/runtime/http/test_temporal_routes.py" in temporal_tests
                and _has_token(paths["temporal_service"], "slow_query_evidence")
            ),
            priority="P1",
            title="Runtime temporal API adapter",
            description="HTTP service/route adapter maps API temporal scopes to Fabric world-query kwargs.",
            source_files=[
                _rel(paths["temporal_route"], repo_root),
                _rel(paths["temporal_service"], repo_root),
            ],
            tests=_existing_paths(
                repo_root,
                [
                    "tests/unit/runtime/http/test_temporal_api.py",
                    "tests/unit/runtime/http/test_temporal_routes.py",
                    "tests/unit/fabric/test_world_temporal_capabilities.py",
                ],
            ),
            docs=["docs/reference/fabric/time-travel.md", "docs/reference/api/index.md"],
            evidence={
                "route": _path_exists(paths["temporal_route"]),
                "service": _path_exists(paths["temporal_service"]),
                "supported_tables": _has_token(paths["temporal_service"], "supported_tables"),
                "slow_query_evidence": _has_token(paths["temporal_service"], "slow_query_evidence"),
                "branch_support": _has_token(paths["temporal_service"], "branch_support"),
            },
        ),
        _surface(
            surface_id="world.kuzu_temporal_scope_capability",
            plane="world",
            status="partial"
            if _path_exists(paths["world_kuzu"])
            and _has_token(paths["world_kuzu"], "WorldKuzuTemporalCapability")
            and _has_token(
                paths["world_kuzu"],
                'graph_temporal_scope: Literal["full", "partial", "unsupported"]',
            )
            else "missing",
            priority="P2",
            title="Kuzu temporal graph parity marker",
            description=(
                "Kuzu exports carry edge valid/tx metadata, while full bitemporal graph "
                "traversal is explicitly labelled partial and linked to R3."
            ),
            source_files=[_rel(paths["world_kuzu"], repo_root)],
            tests=_existing_paths(
                repo_root, ["tests/unit/fabric/test_world_temporal_capabilities.py"]
            ),
            docs=["docs/reference/fabric/time-travel.md"],
            evidence={
                "temporal_capability": _has_token(
                    paths["world_kuzu"], "WorldKuzuTemporalCapability"
                ),
                "partial_scope": _has_token(paths["world_kuzu"], "graph_temporal_scope"),
                "research_track": _has_token(paths["world_kuzu"], "R3"),
            },
            follow_up="R3: prove full bitemporal Kuzu traversal semantics before marking implemented.",
        ),
        _surface(
            surface_id="world.discovery_graph_reasoning",
            plane="world",
            status=_status_if(
                _path_exists(paths["world_kuzu"])
                and _has_token(paths["world_kuzu"], "query_world_origin_trace")
                and _has_token(paths["world_kuzu"], "query_world_source_overlap")
                and _has_token(paths["world_kuzu"], "query_world_conflict_neighborhood")
                and _has_token(paths["world_kuzu"], "query_world_policy_impact")
                and _has_token(paths["world_kuzu"], "query_world_entity_neighborhood")
                and bool(discovery_tests)
            ),
            priority="P1",
            title="Discovery graph reasoning helpers",
            description=(
                "World graph helpers answer origin, source-overlap, conflict-neighborhood, "
                "source-to-policy impact, and entity-neighborhood questions over in-memory "
                "fixtures and live Kuzu traversals."
            ),
            source_files=[_rel(paths["world_kuzu"], repo_root)],
            tests=discovery_tests,
            docs=[
                "docs/reference/fabric/discovery-intelligence.md",
                "docs/reference/fabric/time-travel.md",
            ],
            evidence={
                "origin_trace": _has_token(paths["world_kuzu"], "query_world_origin_trace"),
                "source_overlap": _has_token(paths["world_kuzu"], "query_world_source_overlap"),
                "conflict_neighborhood": _has_token(
                    paths["world_kuzu"], "query_world_conflict_neighborhood"
                ),
                "policy_impact": _has_token(paths["world_kuzu"], "query_world_policy_impact"),
                "entity_neighborhood": _has_token(
                    paths["world_kuzu"], "query_world_entity_neighborhood"
                ),
                "kuzu_helpers": _has_token(paths["world_kuzu"], "query_world_kuzu_origin_trace"),
            },
        ),
        _surface(
            surface_id="world.future_table_snapshot_adapters",
            plane="world",
            status="not_applicable",
            priority="P2",
            title="External table-format adapters excluded from Wave 2 production",
            description=(
                "Iceberg/Delta-style adapters are metadata-only future surfaces. Wave 2 "
                "strict closure proves they are not production-visible and local runtime "
                "create/query paths fail closed."
            ),
            source_files=[
                _rel(paths["snapshots"], repo_root),
                _rel(paths["world_query"], repo_root),
            ],
            tests=temporal_tests,
            docs=["docs/reference/fabric/time-travel.md"],
            evidence={
                "adapter_registry_present": _has_token(
                    paths["snapshots"], "list_world_snapshot_adapters"
                ),
                "runtime_rejection_test": "tests/unit/fabric/test_world_time_travel.py"
                in temporal_tests,
                "production_visible": False,
                "strict_wave2_scope": "not_applicable",
            },
        ),
        _surface(
            surface_id="world.temporal_graph_reasoning",
            plane="world",
            status="blocked_by_research",
            priority="P2",
            title="Temporal graph reasoning over world snapshots",
            description=(
                "Advanced temporal graph semantics are intentionally deferred to the "
                "research wave before being converted into runtime acceptance gates."
            ),
            source_files=[_rel(paths["world_query"], repo_root), _rel(paths["lineage"], repo_root)],
            tests=[],
            docs=["docs/plans/active/FABRIC_BEST_IN_CLASS_PLAN.md"],
            evidence={"research_wave": "Wave R / R3 temporal graph semantics"},
            follow_up="Wave R R3: define acceptance semantics before implementation.",
        ),
    ]
