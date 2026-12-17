#!/usr/bin/env python3
"""Generate the Fabric best-in-class baseline inventory.

The inventory is intentionally read-only: it inspects repository files, emits a
machine-readable manifest, and renders the matching reference page. Phase 0 is
report-only, so ``--check`` only detects artifact drift and malformed accepted
risk records; it does not fail on ``missing`` or ``partial`` surfaces.
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.lib.fs import FileReadMeasurement, measure_file_reads, measured_read_text
from tools.lib.imports import ensure_repo_import_roots
from tools.quality.validation.fabric_best_in_class_common import (
    GENERATED_AT,
    OWNER,
    PHASE,
    PLANES,
    PRIORITY_VALUES,
    SCHEMA_VERSION,
    STATUS_VALUES,
    _client_operation_token,
    _contract_ids,
    _contract_records,
    _existing_paths,
    _has_token,
    _input_receipt_snapshot,
    _input_receipt_summary,
    _load_json,
    _path_exists,
    _plane_counts,
    _python_files,
    _python_files_recursive,
    _rel,
    _snapshot_records,
    _source_contract_field_policy_ids,
    _source_contract_has_complete_field_policy_coverage,
    _status_counts,
    _status_if,
)
from tools.quality.validation.fabric_best_in_class_common import (
    _input_receipt_digest as _input_receipt_digest,
)
from tools.quality.validation.fabric_best_in_class_coverage import build_coverage
from tools.quality.validation.fabric_best_in_class_paths import (
    _paths,
    _tests_by_plane,
)
from tools.quality.validation.fabric_best_in_class_report import (
    dump_json,
    render_markdown,
)
from tools.quality.validation.fabric_best_in_class_source_analysis import (
    _fabric_connector_entrypoints,
    _module_file,
    _resolve_class_symbol,
    _source_connector_exports,
    _source_profile_ids,
    _string_list_assignment,
)
from tools.quality.validation.fabric_best_in_class_surface_evidence import build_evidence_surfaces
from tools.quality.validation.fabric_best_in_class_surface_semantics import build_semantics_surfaces
from tools.quality.validation.fabric_best_in_class_surface_source import (
    append_source_contract_surfaces,
    build_source_surfaces,
)
from tools.quality.validation.fabric_best_in_class_surface_trust import build_trust_surfaces
from tools.quality.validation.fabric_best_in_class_surface_world import build_world_surfaces

REPO_ROOT, _SRC_ROOT = ensure_repo_import_roots(__file__)

from polisyos.fabric.io.atomic import atomic_write_text  # noqa: E402

DEFAULT_MANIFEST = (
    REPO_ROOT / "tools" / "quality" / "validation" / "fabric_best_in_class_manifest.json"
)
DEFAULT_REPORT = REPO_ROOT / "docs" / "reference" / "fabric" / "best-in-class-inventory.md"

REPO_ROOT, _SRC_ROOT = ensure_repo_import_roots(__file__)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--docs-out", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--check", action="store_true", help="Fail if generated artifacts drift")
    parser.add_argument("--update", action="store_true", help="Rewrite manifest and report")
    return parser.parse_args(argv)


def _resolve_path(path: Path, repo_root: Path) -> Path:
    return path if path.is_absolute() else repo_root / path


def _build_surfaces(
    repo_root: Path, reads: FileReadMeasurement
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    paths = _paths(repo_root)
    fabric_contract_records = _contract_records(paths["fabric_contract_snapshot"])
    fabric_contract_ids = _contract_ids(paths["fabric_contract_snapshot"])
    legacy_contract_ids = _contract_ids(paths["legacy_contract_snapshot"])
    source_contract_v2_records = _contract_records(paths["source_contract_snapshot_v2"])
    source_contract_v2_ids = sorted(source_contract_v2_records)
    source_scorecard_records = _snapshot_records(paths["source_scorecard_snapshot"], "scorecards")
    source_contract_v2_payloads = [
        record.get("contract", {}) for record in source_contract_v2_records.values()
    ]
    source_v2_replay_fixture_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("replay"), Mapping)
        and contract["replay"].get("fixture_ref")
    )
    source_v2_non_replayable_reason_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("replay"), Mapping)
        and contract["replay"].get("non_replayable_reason")
    )
    source_v2_classification_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("security"), Mapping)
        and contract["security"].get("classification")
    )
    source_v2_field_policy_contract_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping) and bool(_source_contract_field_policy_ids(contract))
    )
    source_v2_field_policy_count = sum(
        len(_source_contract_field_policy_ids(contract))
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
    )
    source_v2_field_policy_coverage_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and _source_contract_has_complete_field_policy_coverage(contract)
    )
    source_v2_bounded_read_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("quality"), Mapping)
        and "bounded_reads"
        in {str(check).casefold() for check in contract["quality"].get("required_checks", [])}
    )
    source_v2_processing_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("processing"), Mapping)
        and contract["processing"].get("guarantee")
    )
    source_v2_dedupe_window_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("processing"), Mapping)
        and isinstance(contract["processing"].get("idempotency"), Mapping)
        and int(contract["processing"]["idempotency"].get("dedupe_window_seconds") or 0) > 0
    )
    source_v2_replay_retention_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping)
        and isinstance(contract.get("processing"), Mapping)
        and isinstance(contract["processing"].get("idempotency"), Mapping)
        and int(contract["processing"]["idempotency"].get("replay_retention_days") or 0) > 0
    )
    source_v2_owner_reviewer_count = sum(
        1
        for contract in source_contract_v2_payloads
        if isinstance(contract, Mapping) and contract.get("owner") and contract.get("reviewer")
    )
    entrypoints = _fabric_connector_entrypoints(paths["pyproject"])
    source_exports, connector_export_inventory = _source_connector_exports(
        repo_root,
        paths["source_init"],
    )
    source_tree_files = _python_files_recursive(
        repo_root,
        "src/polisyos/fabric/connectors/sources",
        reads=reads,
    )
    concrete_connectors = connector_export_inventory["concrete_connectors"]
    profile_ids = _source_profile_ids(paths["builtin_profiles"])
    quality_modules = _python_files(
        repo_root,
        "src/polisyos/fabric/connectors/quality",
        reads=reads,
    )
    public_exports = _string_list_assignment(paths["fabric_facade"], "__all__")
    tests_by_plane = _tests_by_plane(repo_root)
    source_contract_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/connectors/test_contract_system.py",
            "tests/unit/fabric/connectors/test_schema_system.py",
            "tests/unit/fabric/connectors/test_source_contract_v2.py",
            "tests/repo_quality/tools/test_fabric_schema_governance.py",
            "tests/repo_quality/tools/test_fabric_source_contracts.py",
        ],
    )
    source_platform_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/connectors/test_source_contract_v2.py",
            "tests/repo_quality/tools/test_fabric_source_contracts.py",
        ],
    )
    processing_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/data_plane/test_processing_guarantees.py",
            "tests/unit/fabric/data_plane/test_streaming_runtime.py",
            "tests/unit/fabric/data_plane/test_benchmarks.py",
            "tests/unit/fabric/data_plane/test_orchestrator.py",
            "tests/repo_quality/tools/test_fabric_processing_guarantees.py",
        ],
    )
    discovery_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_discovery_intelligence.py",
            "tests/unit/fabric/test_entity_resolution.py",
            "tests/repo_quality/tools/test_fabric_discovery_intelligence.py",
        ],
    )
    profile_tests = _existing_paths(
        repo_root, ["tests/unit/fabric/connectors/profiles/test_source_profiles.py"]
    )
    quality_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_quality_indicators.py",
            "tests/unit/fabric/connectors/test_quality_system.py",
            "tests/unit/fabric/connectors/test_quality_statistics.py",
        ],
    )
    phase4_tests = _existing_paths(
        repo_root,
        ["tests/unit/fabric/test_observability_governance_quality_phase4.py"],
    )
    lineage_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_lineage.py",
            "tests/unit/fabric/test_fabric_observability.py",
        ],
    )
    temporal_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_world_time_travel.py",
            "tests/unit/fabric/test_world_materialization.py",
            "tests/unit/fabric/test_world_branch_governance.py",
            "tests/unit/fabric/test_world_temporal_capabilities.py",
            "tests/unit/runtime/http/test_temporal_api.py",
            "tests/unit/runtime/http/test_temporal_routes.py",
        ],
    )
    replay_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/data_plane/test_record_replay.py",
            "tests/unit/fabric/data_plane/test_quarantine.py",
            "tests/unit/fabric/test_ingestion_quarantine.py",
        ],
    )
    access_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_access_control.py",
            "tests/unit/fabric/test_duckdb_storage_access_control.py",
            "tests/unit/fabric/test_world_query_column_masking.py",
        ],
    )
    facade_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_connector_bridge.py",
            "tests/unit/fabric/test_world_query_multibackend.py",
            "tests/unit/runtime/http/test_e2e_ingestion.py",
        ],
    )
    decision_data_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/fabric/test_decision_data_envelope.py",
            "tests/unit/runtime/http/test_lineage_routes.py",
            "tests/unit/runtime/http/test_temporal_routes.py",
            "tests/repo_quality/tools/test_fabric_decision_data_coverage.py",
        ],
    )
    product_integration_tests = _existing_paths(
        repo_root,
        [
            "tests/unit/runtime/http/test_fabric_integration_routes.py",
            "tests/repo_quality/tools/test_fabric_product_integration.py",
            "tests/unit/fabric/test_product_integration.py",
            "tests/unit/scientist/governance/test_fabric_trust_gate_pass.py",
            "tests/unit/scientist/search/test_phase_b_policy_runtime.py",
            "tests/unit/scholar/test_fabric_provenance.py",
            "tests/unit/lex/provenance/test_adapter.py",
            "tests/unit/foundry/calibration/test_fabric_quality.py",
            "tests/unit/foundry/uncertainty/test_fabric_quality.py",
        ],
    )
    product_fixture_names = [
        "run-quantities.json",
        "run-fabric-decision-data.json",
        "lineage.json",
        "lineage-batch.json",
        "temporal-capabilities.json",
        "compare-run.json",
        "counterfactual-metrics.json",
        "fabric-source-scorecards.json",
        "fabric-quality-batch.json",
        "fabric-trust-batch.json",
        "fabric-replay.json",
        "fabric-impact.json",
    ]
    product_fixture_count = sum(
        1 for name in product_fixture_names if _path_exists(paths["dashboard_fixture_dir"] / name)
    )
    product_runtime_operation_ids = [
        "get_fabric_source_scorecards",
        "get_fabric_quality_batch",
        "get_fabric_trust_batch",
        "get_fabric_run_replay",
        "analyze_fabric_impact",
    ]
    runtime_product_status = _status_if(
        _path_exists(paths["fabric_route"])
        and _path_exists(paths["fabric_service"])
        and all(
            _has_token(paths["fabric_route"], operation)
            for operation in product_runtime_operation_ids
        )
        and all(
            _has_token(paths["runtime_openapi"], operation)
            for operation in product_runtime_operation_ids
        )
        and all(
            _has_token(paths["runtime_client_ts"], _client_operation_token(operation))
            for operation in product_runtime_operation_ids
        )
        and "tests/unit/runtime/http/test_fabric_integration_routes.py" in product_integration_tests
    )
    frontend_product_status = _status_if(
        product_fixture_count == len(product_fixture_names)
        and all(
            _has_token(paths["dashboard_fixture_registry"], name) for name in product_fixture_names
        )
        and _has_token(paths["dashboard_validators"], "fabricImpactAnalysisSchema")
        and _has_token(
            paths["dashboard_fabric_decision_adapter"], "fabricDecisionDataToQuantityValue"
        )
        and _has_token(paths["dashboard_fabric_decision_adapter"], "fabric_trust_envelope")
        and _has_token(paths["dashboard_fabric_decision_hook"], "useRunFabricDecisionData")
    )
    scientist_product_status = _status_if(
        _path_exists(paths["scientist_fabric_trust_gate"])
        and _has_token(paths["scientist_fabric_trust_gate"], "FabricTrustGatePass")
        and _has_token(paths["scientist_readiness"], "fabric_readiness_cap")
        and "tests/unit/scientist/governance/test_fabric_trust_gate_pass.py"
        in product_integration_tests
    )
    lex_facade_path, lex_facade_error = _module_file(repo_root, "polisyos.lex.provenance")
    lex_adapter_symbol_kinds = {
        "LexFabricEvidencePath": "class",
        "lex_evidence_from_evidence_path": "function",
        "lex_evidence_from_fabric_decision_data": "function",
    }
    lex_adapter_module_cache: dict[str, tuple[Path | None, ast.Module | None, str | None]] = {}
    lex_adapter_resolutions = {
        symbol: _resolve_class_symbol(
            repo_root,
            "polisyos.lex.provenance.adapter",
            symbol,
            lex_adapter_module_cache,
        )
        for symbol in lex_adapter_symbol_kinds
    }
    lex_adapter_implementation_present = all(
        resolution[0] == expected_kind
        and resolution[1] == paths["lex_provenance"]
        and resolution[4] is None
        for symbol, expected_kind in lex_adapter_symbol_kinds.items()
        for resolution in (lex_adapter_resolutions[symbol],)
    )
    lex_adapter_status = (
        lex_facade_error is None
        and lex_facade_path == paths["lex_provenance_facade"]
        and _path_exists(paths["lex_provenance_facade"])
        and _has_token(paths["lex_provenance_facade"], "LexFabricEvidencePath")
        and lex_adapter_implementation_present
        and "tests/unit/lex/provenance/test_adapter.py" in product_integration_tests
    )
    product_adapter_status = _status_if(
        _path_exists(paths["product_integration"])
        and _path_exists(paths["scholar_provenance"])
        and _path_exists(paths["lex_provenance"])
        and _path_exists(paths["foundry_calibration_fabric"])
        and _path_exists(paths["foundry_uncertainty_fabric"])
        and _has_token(paths["product_integration"], "FabricProductEvidencePath")
        and _has_token(paths["scholar_provenance"], "ScholarFabricCitation")
        and lex_adapter_status
        and _has_token(paths["foundry_calibration_fabric"], "FabricCalibrationContext")
        and _has_token(paths["foundry_uncertainty_fabric"], "FabricUncertaintyContext")
    )
    compatibility_status = _status_if(
        _path_exists(paths["compatibility"])
        and _has_token(paths["compatibility"], "FABRIC_COMPATIBILITY_BRIDGES")
        and _has_token(paths["compatibility"], "sunset_date")
        and _has_token(paths["compatibility"], "migration_issue")
        and _path_exists(paths["product_integration_validator"])
        and _path_exists(paths["product_integration_doc"])
    )
    decision_data_report = _load_json(paths["decision_data_coverage_report"])
    decision_data_status = (
        "implemented"
        if _path_exists(paths["decision_data"])
        and _path_exists(paths["trust_envelope_schema"])
        and _path_exists(paths["decision_data_coverage"])
        and decision_data_report.get("summary", {}).get("status") == "implemented"
        else "missing"
    )
    discovery_eval_payload = _load_json(paths["discovery_eval_fixture"])
    discovery_eval_cases = discovery_eval_payload.get("cases", [])
    discovery_eval_case_count = (
        len(discovery_eval_cases) if isinstance(discovery_eval_cases, list) else 0
    )
    ir_connectors_path, ir_connectors_error = _module_file(repo_root, "polisyos.ir.connectors")
    ir_connectors = ir_connectors_path if ir_connectors_error is None else None
    facts = locals()
    surfaces: list[dict[str, Any]] = []
    surfaces.extend(build_source_surfaces(facts))
    surfaces.extend(build_evidence_surfaces(facts))
    surfaces.extend(build_semantics_surfaces(facts))
    surfaces.extend(build_world_surfaces(facts))
    surfaces.extend(build_trust_surfaces(facts))
    append_source_contract_surfaces(surfaces, facts)
    coverage = build_coverage(facts)
    return (sorted(surfaces, key=lambda row: str(row["id"])), coverage)


def build_manifest(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    with measure_file_reads(repo_root) as reads:
        surfaces, coverage = _build_surfaces(repo_root, reads=reads)
        input_receipt = _input_receipt_snapshot(reads)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": GENERATED_AT,
        "phase": PHASE,
        "phase_owner": OWNER,
        "status_model": {
            "allowed_statuses": list(STATUS_VALUES),
            "allowed_priorities": list(PRIORITY_VALUES),
            "allowed_severities": list(PRIORITY_VALUES),
            "planes": list(PLANES),
            "accepted_risk_required_fields": [
                "owner",
                "reason",
                "review_date",
                "expiry_date",
            ],
            "report_only_until": "Wave 1 hardening ratchet",
        },
        "ratchet_mode": {
            "phase_0": "report_only",
            "after_wave_1": (
                "P0/P1 missing entries fail CI unless they carry accepted_risk metadata."
            ),
            "after_phase_6": (
                "decision-bearing untraced, unknown_quality, and non_replayable statuses "
                "require reason codes."
            ),
        },
        "summary": {
            "surface_count": len(surfaces),
            "status_counts": _status_counts(surfaces),
            "plane_counts": _plane_counts(surfaces),
        },
        "coverage": coverage,
        "input_receipt": input_receipt,
        "surfaces": surfaces,
    }


def validate_manifest_payload(payload: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if payload.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version must be fabric.best_in_class_manifest.v1")
    if payload.get("phase") != PHASE:
        errors.append("phase must be 0")

    status_model = payload.get("status_model", {})
    if not isinstance(status_model, Mapping):
        errors.append("status_model must be an object")
    else:
        statuses = status_model.get("allowed_statuses", [])
        priorities = status_model.get("allowed_priorities", [])
        severities = status_model.get("allowed_severities", [])
        planes = status_model.get("planes", [])
        if list(statuses) != list(STATUS_VALUES):
            errors.append("status_model.allowed_statuses is out of date")
        if list(priorities) != list(PRIORITY_VALUES):
            errors.append("status_model.allowed_priorities is out of date")
        if list(severities) != list(PRIORITY_VALUES):
            errors.append("status_model.allowed_severities is out of date")
        if list(planes) != list(PLANES):
            errors.append("status_model.planes is out of date")

    surfaces = payload.get("surfaces", [])
    if not isinstance(surfaces, list):
        return errors + ["surfaces must be a list"]

    seen_ids: set[str] = set()
    required_surface_fields = {
        "id",
        "plane",
        "status",
        "priority",
        "severity",
        "phase",
        "owner",
        "source_files",
        "tests",
        "docs",
        "evidence",
    }
    for index, surface in enumerate(surfaces):
        if not isinstance(surface, Mapping):
            errors.append(f"surfaces[{index}] must be an object")
            continue
        surface_id = str(surface.get("id", f"surfaces[{index}]"))
        missing_fields = sorted(required_surface_fields - set(surface))
        if missing_fields:
            errors.append(f"{surface_id}: missing fields: {', '.join(missing_fields)}")
        if surface_id in seen_ids:
            errors.append(f"{surface_id}: duplicate surface id")
        seen_ids.add(surface_id)

        status = surface.get("status")
        priority = surface.get("priority")
        severity = surface.get("severity")
        plane = surface.get("plane")
        if status not in STATUS_VALUES:
            errors.append(f"{surface_id}: invalid status {status!r}")
        if priority not in PRIORITY_VALUES:
            errors.append(f"{surface_id}: invalid priority {priority!r}")
        if severity not in PRIORITY_VALUES:
            errors.append(f"{surface_id}: invalid severity {severity!r}")
        if plane not in PLANES:
            errors.append(f"{surface_id}: invalid plane {plane!r}")
        if surface.get("phase") != PHASE:
            errors.append(f"{surface_id}: phase must be 0")

        for field in ("source_files", "tests", "docs"):
            if not isinstance(surface.get(field), list):
                errors.append(f"{surface_id}: {field} must be a list")
        if not isinstance(surface.get("evidence"), Mapping):
            errors.append(f"{surface_id}: evidence must be an object")

        if status in {"partial", "missing", "blocked_by_research"}:
            if not surface.get("owner") and not surface.get("follow_up"):
                errors.append(f"{surface_id}: gap surfaces require owner or follow_up")
            if not surface.get("follow_up"):
                errors.append(f"{surface_id}: gap surfaces require a follow_up placeholder")

        if status == "accepted_risk":
            risk = surface.get("accepted_risk")
            if not isinstance(risk, Mapping):
                errors.append(f"{surface_id}: accepted_risk metadata is required")
            else:
                for field in ("owner", "reason", "review_date", "expiry_date"):
                    if not risk.get(field):
                        errors.append(f"{surface_id}: accepted_risk.{field} is required")

    summary = payload.get("summary", {})
    if isinstance(summary, Mapping):
        status_counts = summary.get("status_counts", {})
        if isinstance(status_counts, Mapping):
            for status in STATUS_VALUES:
                if status not in status_counts:
                    errors.append(f"summary.status_counts missing {status}")
    return errors


def check_artifacts(
    *,
    repo_root: Path,
    manifest_path: Path,
    docs_path: Path,
) -> list[str]:
    manifest = build_manifest(repo_root)
    errors = validate_manifest_payload(manifest)
    if errors:
        return errors

    expected_manifest = dump_json(manifest)
    expected_report = render_markdown(manifest)

    drift: list[str] = []
    if not _path_exists(manifest_path):
        drift.append(f"manifest missing: {_rel(manifest_path, repo_root)}")
    elif measured_read_text(manifest_path, encoding="utf-8") != expected_manifest:
        drift.append(f"manifest out of date: {_rel(manifest_path, repo_root)}")

    if not _path_exists(docs_path):
        drift.append(f"report missing: {_rel(docs_path, repo_root)}")
    elif measured_read_text(docs_path, encoding="utf-8") != expected_report:
        drift.append(f"report out of date: {_rel(docs_path, repo_root)}")
    return drift


def update_artifacts(
    *,
    repo_root: Path,
    manifest_path: Path,
    docs_path: Path,
) -> dict[str, Any]:
    manifest = build_manifest(repo_root)
    errors = validate_manifest_payload(manifest)
    if errors:
        raise ValueError("\n".join(errors))
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    docs_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(manifest_path, dump_json(manifest))
    atomic_write_text(docs_path, render_markdown(manifest))
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.check and args.update:
        print("ERROR: --check and --update are mutually exclusive")
        return 2

    repo_root = args.repo_root.resolve()
    manifest_path = _resolve_path(args.manifest, repo_root)
    docs_path = _resolve_path(args.docs_out, repo_root)

    if args.update:
        try:
            manifest = update_artifacts(
                repo_root=repo_root,
                manifest_path=manifest_path,
                docs_path=docs_path,
            )
        except ValueError as exc:
            print("Fabric best-in-class inventory update FAILED")
            print(exc)
            return 1
        print(f"Updated Fabric best-in-class manifest: {_rel(manifest_path, repo_root)}")
        print(f"Updated Fabric best-in-class report: {_rel(docs_path, repo_root)}")
        print(
            "Input receipt: "
            + _input_receipt_summary(manifest["input_receipt"])
            + "; full receipt is in the manifest."
        )
        return 0

    if args.check:
        with measure_file_reads(repo_root) as reads:
            drift = check_artifacts(
                repo_root=repo_root,
                manifest_path=manifest_path,
                docs_path=docs_path,
            )
            check_receipt = _input_receipt_snapshot(
                reads,
                scope=(
                    "Artifact check includes manifest derivation plus explicit reads and "
                    "probes of the checked manifest and Markdown report."
                ),
            )
        if drift:
            print("Fabric best-in-class inventory check FAILED")
            for row in drift:
                print(f"- {row}")
            print(
                "Run: uv run python tools/quality/validation/"
                "fabric_best_in_class_inventory.py --update"
            )
            print("Input receipt (explicit operations; incomplete by construction):")
            print(dump_json(check_receipt), end="")
            return 1
        print("Fabric best-in-class inventory check PASSED (report-only)")
        print("Input receipt (explicit operations; incomplete by construction):")
        print(dump_json(check_receipt), end="")
        return 0

    manifest = build_manifest(repo_root)
    errors = validate_manifest_payload(manifest)
    if errors:
        print("Fabric best-in-class inventory is invalid", file=sys.stderr)
        for row in errors:
            print(f"- {row}", file=sys.stderr)
        return 1
    print(dump_json(manifest), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
