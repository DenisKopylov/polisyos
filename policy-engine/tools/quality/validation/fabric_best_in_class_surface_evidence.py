"""Surface Evidence responsibilities for the Fabric baseline inventory."""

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


def build_evidence_surfaces(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    entrypoints = facts["entrypoints"]
    fabric_contract_ids = facts["fabric_contract_ids"]
    paths = facts["paths"]
    processing_tests = facts["processing_tests"]
    replay_tests = facts["replay_tests"]
    repo_root = facts["repo_root"]
    source_contract_v2_ids = facts["source_contract_v2_ids"]
    source_platform_tests = facts["source_platform_tests"]
    source_v2_non_replayable_reason_count = facts["source_v2_non_replayable_reason_count"]
    source_v2_replay_fixture_count = facts["source_v2_replay_fixture_count"]
    tests_by_plane = facts["tests_by_plane"]
    return [
        _surface(
            surface_id="evidence.record_replay_store",
            plane="evidence",
            status=_status_if(_path_exists(paths["replay_store"]) and bool(replay_tests)),
            priority="P1",
            title="Record/replay persistence surface",
            description="Data-plane replay store and tests for deterministic ingestion replay.",
            source_files=[_rel(paths["replay_store"], repo_root)],
            tests=replay_tests,
            docs=["docs/reference/fabric/data-plane.md"],
            evidence={
                "replay_store": _path_exists(paths["replay_store"]),
                "record_replay_tests": "tests/unit/fabric/data_plane/test_record_replay.py"
                in replay_tests,
            },
        ),
        _surface(
            surface_id="evidence.quarantine_replay_surface",
            plane="evidence",
            status=_status_if(_path_exists(paths["quarantine"]) and bool(replay_tests)),
            priority="P1",
            title="Quarantine/DLQ replay surface",
            description="Quarantine records, replay hooks, and DLQ operational coverage.",
            source_files=[_rel(paths["quarantine"], repo_root)],
            tests=replay_tests,
            docs=[
                "docs/reference/fabric/data-plane.md",
                "docs/runbooks/fabric-quarantine-dlq-and-data-plane-recovery.md",
            ],
            evidence={
                "quarantine_module": _path_exists(paths["quarantine"]),
                "quarantine_tests": "tests/unit/fabric/data_plane/test_quarantine.py"
                in replay_tests,
            },
        ),
        _surface(
            surface_id="evidence.production_source_replay_fixtures",
            plane="evidence",
            status=_status_if(
                bool(source_contract_v2_ids)
                and source_v2_replay_fixture_count == len(source_contract_v2_ids)
                and source_v2_non_replayable_reason_count == 0,
                partial_when_false=True,
            ),
            priority="P1",
            title="Production source replay fixture matrix",
            description=(
                "Every production SourceContract v2 carries a deterministic replay "
                "fixture; non-replayable reasons are excluded from strict Wave 2 closure."
            ),
            source_files=[
                _rel(paths["replay_store"], repo_root),
                _rel(paths["source_contract_snapshot_v2"], repo_root),
            ],
            tests=replay_tests + source_platform_tests,
            docs=[
                "docs/reference/fabric/data-plane.md",
                "docs/reference/fabric/source-platform.md",
            ],
            evidence={
                "production_entrypoint_count": len(entrypoints),
                "contract_snapshot_count": len(fabric_contract_ids),
                "source_contract_v2_count": len(source_contract_v2_ids),
                "replay_fixture_count": source_v2_replay_fixture_count,
                "non_replayable_reason_count": source_v2_non_replayable_reason_count,
                "record_replay_tests_present": bool(replay_tests),
            },
            follow_up=(
                None
                if source_v2_replay_fixture_count == len(source_contract_v2_ids)
                and source_v2_non_replayable_reason_count == 0
                else "Strict Wave 2: replace non-replayable reasons with replay fixtures."
            ),
        ),
        _surface(
            surface_id="evidence.streaming_scale_semantics",
            plane="evidence",
            status=_status_if(
                _path_exists(paths["streaming"])
                and _has_token(paths["streaming"], "processing_contract_snapshot")
                and _has_token(paths["streaming"], "_apply_out_of_order_policy")
                and _has_token(paths["streaming"], "classify_cdc_schema_change")
                and bool(processing_tests)
            ),
            priority="P1",
            title="Streaming, CDC, backpressure, and out-of-order semantics",
            description=(
                "Streaming runtime persists the effective processing contract on "
                "chunks, windows, checkpoints, cursors, and CDC events while "
                "counting late/dropped/quarantined rows."
            ),
            source_files=[
                _rel(paths["streaming"], repo_root),
                _rel(paths["processing_guarantees"], repo_root),
            ],
            tests=processing_tests,
            docs=["docs/reference/fabric/processing-guarantees.md"],
            evidence={
                "processing_artifact_metadata": _has_token(
                    paths["streaming"], "processing_contract_snapshot"
                ),
                "out_of_order_policy": _has_token(paths["streaming"], "_apply_out_of_order_policy"),
                "cdc_compatibility": _has_token(paths["streaming"], "classify_cdc_schema_change"),
                "backpressure_contract": _has_token(paths["streaming"], "backpressure.strategy"),
            },
        ),
        _surface(
            surface_id="evidence.distributed_execution_trust_gate",
            plane="evidence",
            status=_status_if(
                _path_exists(paths["orchestrator"])
                and _has_token(paths["orchestrator"], "DistributedExecutionTrustContract")
                and _has_token(paths["orchestrator"], "_validate_distributed_execution_trust")
                and "tests/unit/fabric/data_plane/test_orchestrator.py" in processing_tests
            ),
            priority="P1",
            title="Distributed execution trust gate",
            description=(
                "Dask/Ray/Celery partition execution fails closed unless lineage, "
                "quality, access, and replay/non-replayable evidence are present."
            ),
            source_files=[_rel(paths["orchestrator"], repo_root)],
            tests=_existing_paths(repo_root, ["tests/unit/fabric/data_plane/test_orchestrator.py"]),
            docs=["docs/reference/fabric/processing-guarantees.md"],
            evidence={
                "trust_contract": _has_token(
                    paths["orchestrator"], "DistributedExecutionTrustContract"
                ),
                "fail_closed_gate": _has_token(
                    paths["orchestrator"], "_validate_distributed_execution_trust"
                ),
            },
        ),
        _surface(
            surface_id="evidence.fabric_scale_benchmark_suite",
            plane="evidence",
            status=_status_if(
                _path_exists(paths["benchmarks"])
                and _has_token(paths["benchmarks"], "latency_quantiles_ms")
                and _has_token(paths["benchmarks"], "correctness_counters")
                and _has_token(paths["benchmarks"], "benchmark_query_execution")
                and "tests/unit/fabric/data_plane/test_benchmarks.py" in processing_tests
            ),
            priority="P2",
            title="Scale benchmark reports for ingestion, streaming, materialization, and query",
            description=(
                "Benchmark reports include p50/p95/p99 latency, memory, and "
                "correctness counters for Fabric scale paths."
            ),
            source_files=[_rel(paths["benchmarks"], repo_root)],
            tests=_existing_paths(repo_root, ["tests/unit/fabric/data_plane/test_benchmarks.py"]),
            docs=["docs/reference/fabric/processing-guarantees.md"],
            evidence={
                "latency_quantiles": _has_token(paths["benchmarks"], "latency_quantiles_ms"),
                "correctness_counters": _has_token(paths["benchmarks"], "correctness_counters"),
                "query_benchmark": _has_token(paths["benchmarks"], "benchmark_query_execution"),
            },
        ),
        _surface(
            surface_id="evidence.cas_evidence_bundle",
            plane="evidence",
            status="implemented"
            if _path_exists(paths["evidence"])
            and "tests/unit/fabric/test_provenance.py" in tests_by_plane["evidence"]
            else "partial",
            priority="P2",
            title="CAS-backed evidence bundle persistence",
            description="Evidence bundle helpers that persist provenance payloads into governed artifact storage.",
            source_files=[_rel(paths["evidence"], repo_root)],
            tests=_existing_paths(repo_root, ["tests/unit/fabric/test_provenance.py"]),
            docs=["docs/reference/fabric/lineage.md"],
            evidence={
                "evidence_module": _path_exists(paths["evidence"]),
                "provenance_bundle_tests": "tests/unit/fabric/test_provenance.py"
                in tests_by_plane["evidence"],
            },
        ),
    ]
