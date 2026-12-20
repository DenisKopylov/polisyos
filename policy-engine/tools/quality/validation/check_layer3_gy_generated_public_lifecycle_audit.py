#!/usr/bin/env python3
"""Validate the GY generated/public lifecycle audit artifact.

This check protects the GY-M1 hard gate: every committed GY artifact must
resolve to exactly one generated-artifact family output, and registered family
outputs must dereference to files on disk.

Usage:
    python3 tools/quality/validation/check_layer3_gy_generated_public_lifecycle_audit.py [--json]
"""

from __future__ import annotations

from time import perf_counter as _timing_perf_counter

_TIMING_STARTED_AT = _timing_perf_counter()

import argparse
import json
import os as os
import tomllib
from pathlib import Path
from time import perf_counter as _timing_perf_counter
from typing import Any

from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint
from tools.quality.validation.lifecycle_audit_constants import (
    DEFAULT_AUDIT as DEFAULT_AUDIT,
)
from tools.quality.validation.lifecycle_audit_constants import (
    FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR as FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR,
)
from tools.quality.validation.lifecycle_audit_constants import (
    FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS as FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS,
)
from tools.quality.validation.lifecycle_audit_constants import (
    FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE as FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE,
)
from tools.quality.validation.lifecycle_audit_constants import (
    GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS as GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS,
)
from tools.quality.validation.lifecycle_audit_constants import (
    GY_LIFECYCLE_MARKER_KEY as GY_LIFECYCLE_MARKER_KEY,
)
from tools.quality.validation.lifecycle_audit_constants import (
    GY_MARKER_CANDIDATE_EXTENSIONS as GY_MARKER_CANDIDATE_EXTENSIONS,
)
from tools.quality.validation.lifecycle_audit_constants import (
    GY_SCHEMA_PREFIXES as GY_SCHEMA_PREFIXES,
)
from tools.quality.validation.lifecycle_audit_constants import (
    REQUIRED_ACCEPTANCE_PHRASES as REQUIRED_ACCEPTANCE_PHRASES,
)
from tools.quality.validation.lifecycle_audit_constants import (
    REQUIRED_NEGATIVES as REQUIRED_NEGATIVES,
)
from tools.quality.validation.lifecycle_audit_constants import (
    REQUIRED_PATTERNS as REQUIRED_PATTERNS,
)
from tools.quality.validation.lifecycle_audit_constants import (
    REQUIRED_ROWS as REQUIRED_ROWS,
)
from tools.quality.validation.lifecycle_audit_constants import (
    REQUIRED_SURFACES as REQUIRED_SURFACES,
)
from tools.quality.validation.lifecycle_audit_constants import (
    ScanExclusions as ScanExclusions,
)
from tools.quality.validation.lifecycle_contract_inventory import (
    _derive_gy_output_root_directories,
    _iter_contract_derived_output_root_files,
    _load_json,
    _load_toml,
)
from tools.quality.validation.lifecycle_contract_inventory import (
    _public_surface_gy_generated_artifact_outputs as _public_surface_gy_generated_artifact_outputs,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _artifact_has_gy_provenance as _artifact_has_gy_provenance,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _contains_gy_provenance as _contains_gy_provenance,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _contains_gy_provenance_field as _contains_gy_provenance_field,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _has_task_scoped_gy_namespace as _has_task_scoped_gy_namespace,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _is_committed_artifact_scope_path as _is_committed_artifact_scope_path,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _is_discovered_artifact_scope_path as _is_discovered_artifact_scope_path,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _is_gy_marker_value as _is_gy_marker_value,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _is_lifecycle_marker_value as _is_lifecycle_marker_value,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _load_marker_scan_exclusions as _load_marker_scan_exclusions,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _markdown_has_gy_lifecycle_marker as _markdown_has_gy_lifecycle_marker,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _marker_scan_exclusions_from_generated as _marker_scan_exclusions_from_generated,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _normalize_discovered_repo_relative_path as _normalize_discovered_repo_relative_path,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _normalize_exclusion_values as _normalize_exclusion_values,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _normalize_repo_relative_path as _normalize_repo_relative_path,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _path_is_marker_scan_excluded as _path_is_marker_scan_excluded,
)
from tools.quality.validation.lifecycle_marker_provenance import (
    _toml_has_gy_lifecycle_marker as _toml_has_gy_lifecycle_marker,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _allowlisted_non_gy_path as _allowlisted_non_gy_path,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _collect_policy_design_case_paths as _collect_policy_design_case_paths,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _committed_output_root_member_paths as _committed_output_root_member_paths,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _committed_output_root_members_for_head as _committed_output_root_members_for_head,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _finder_directory_records as _finder_directory_records,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _finder_single_leaf_metadata as _finder_single_leaf_metadata,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _generated_artifact_gy_output_root_allowlist as _generated_artifact_gy_output_root_allowlist,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _generated_artifact_non_gy_outputs as _generated_artifact_non_gy_outputs,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _git_worktree_prefix as _git_worktree_prefix,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _is_finder_ds_store_file as _is_finder_ds_store_file,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _iter_gy_marked_artifact_files as _iter_gy_marked_artifact_files,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _iter_repo_artifact_candidate_files as _iter_repo_artifact_candidate_files,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _iter_repo_relative_output_files as _iter_repo_relative_output_files,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _minimal_repo_relative_directories as _minimal_repo_relative_directories,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _owned_non_gy_allowlist as _owned_non_gy_allowlist,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _policy_design_case_inventory_non_gy_paths as _policy_design_case_inventory_non_gy_paths,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _public_surface_contract_non_gy_paths as _public_surface_contract_non_gy_paths,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _repo_directory_resolution_is_unsafe as _repo_directory_resolution_is_unsafe,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _repo_file_is_safe as _repo_file_is_safe,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _repo_file_lstat_identity as _repo_file_lstat_identity,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _repo_path_lstat as _repo_path_lstat,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _repo_source_file_is_safe as _repo_source_file_is_safe,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _safe_repo_directory as _safe_repo_directory,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _selected_output_root_member_inventory as _selected_output_root_member_inventory,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _snapshot_output_root_member as _snapshot_output_root_member,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _snapshot_regular_repo_file as _snapshot_regular_repo_file,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _snapshot_selected_output_root_files as _snapshot_selected_output_root_files,
)
from tools.quality.validation.lifecycle_path_inventory import (
    _untracked_finder_ds_store_output_root_paths as _untracked_finder_ds_store_output_root_paths,
)
from tools.quality.validation.lifecycle_registry_support import (
    _family_lifecycle_schema_prefixes as _family_lifecycle_schema_prefixes,
)
from tools.quality.validation.lifecycle_registry_support import (
    _is_bounded_family_lifecycle_schema_prefix as _is_bounded_family_lifecycle_schema_prefix,
)
from tools.quality.validation.lifecycle_registry_support import (
    _is_gy_lifecycle_family as _is_gy_lifecycle_family,
)
from tools.quality.validation.lifecycle_registry_support import (
    _validate_declared_output_path as _validate_declared_output_path,
)
from tools.quality.validation.lifecycle_registry_support import (
    _validate_gy_family_metadata as _validate_gy_family_metadata,
)
from tools.quality.validation.lifecycle_registry_support import (
    _validated_declared_output_paths as _validated_declared_output_paths,
)
from tools.quality.validation.lifecycle_registry_support import (
    _validated_gy_family_output_paths as _validated_gy_family_output_paths,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _SOURCE_PATH_TOKEN as _SOURCE_PATH_TOKEN,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _configured_check_module as _configured_check_module,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _ensure_repo_import_paths as _ensure_repo_import_paths,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _environment_sha256 as _environment_sha256,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _execute_bound_family_check_for_source_reads as _execute_bound_family_check_for_source_reads,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _load_producer_declared_outputs as _load_producer_declared_outputs,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _ObservedSourceBinaryReader as _ObservedSourceBinaryReader,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _producer_declared_gy_outputs as _producer_declared_gy_outputs,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _sha256_regular_file as _sha256_regular_file,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _source_of_truth_path_candidates as _source_of_truth_path_candidates,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _validate_producer_output_provenance as _validate_producer_output_provenance,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _validate_source_integrity as _validate_source_integrity,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _validated_declared_output_schemas as _validated_declared_output_schemas,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _validated_producer_output_paths as _validated_producer_output_paths,
)
from tools.quality.validation.lifecycle_source_accounting import (
    _verified_source_input_read_paths as _verified_source_input_read_paths,
)


def _rows_by_id(rows: object, key: str) -> dict[str, dict[str, Any]]:
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get(key), str):
            out[str(row[key])] = row
    return out


def _list_value(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _expected_file_sets(
    repo_root: Path,
    lifecycle_report: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    if lifecycle_report is None:
        lifecycle_report = validate_gy_lifecycle_registry(repo_root)
    return {
        "paths": list(lifecycle_report.get("discovered_artifacts") or []),
        "producer_declared_outputs": list(lifecycle_report.get("producer_declared_outputs") or []),
        "source_committed_outputs": list(lifecycle_report.get("source_committed_outputs") or []),
        "output_root_files": list(lifecycle_report.get("output_root_files") or []),
        "unaccounted_output_root_files": list(
            lifecycle_report.get("unaccounted_output_root_files") or []
        ),
        "validators": sorted(
            path.relative_to(repo_root).as_posix()
            for path in (repo_root / "tools" / "quality" / "validation").glob("check_layer3_gy*.py")
            if path.is_file()
        ),
        "validator_tests": sorted(
            path.relative_to(repo_root).as_posix()
            for path in (repo_root / "tests" / "repo_quality" / "tools").glob("test_layer3_gy*.py")
            if path.is_file()
        ),
    }


def validate_gy_lifecycle_registry(repo_root: Path) -> dict[str, Any]:
    """Validate that every committed GY artifact belongs to exactly one family."""

    repo_root = repo_root.resolve()
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return {
            "status": "fail",
            "issues": [{"code": "generated_artifacts_registry_missing"}],
            "discovered_artifacts": [],
            "registered_artifacts": [],
            "registered_outputs": [],
            "output_root_files": [],
            "output_root_non_gy_allowlisted_files": [],
            "finder_metadata_output_root_paths": [],
            "source_input_read_paths": [],
            "unaccounted_output_root_files": [],
            "registered_artifact_count": 0,
            "orphan_count": 0,
            "phantom_output_count": 0,
            "duplicate_claim_count": 0,
            "family_ids": [],
        }

    issues: list[dict[str, Any]] = []
    generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    marker_scan_exclusions = _marker_scan_exclusions_from_generated(generated, issues)
    families = [family for family in generated.get("family", []) if isinstance(family, dict)]
    gy_families = [family for family in families if _is_gy_lifecycle_family(family)]
    family_output_paths = _validated_gy_family_output_paths(gy_families, issues)
    schema_versions_by_family: dict[str, dict[str, str]] = {}
    producer_outputs_by_family = _producer_declared_gy_outputs(
        repo_root,
        gy_families,
        issues,
        scope_exclusions=marker_scan_exclusions,
        schema_versions_by_family=schema_versions_by_family,
    )
    producer_declared_outputs = {
        output for outputs in producer_outputs_by_family.values() for output in outputs
    }
    source_committed_outputs = {
        output
        for family in gy_families
        if family.get("lifecycle") == "source_committed"
        for output in family_output_paths[id(family)]
    }
    output_root_directories = _derive_gy_output_root_directories(
        repo_root,
        gy_families,
        family_output_paths,
        producer_declared_outputs,
        source_committed_outputs,
        issues,
    )
    raw_output_root_files = set(
        _iter_contract_derived_output_root_files(
            repo_root,
            output_root_directories,
            issues=issues,
        )
    )
    marker_detected_outputs = set(
        _iter_gy_marked_artifact_files(
            repo_root,
            marker_scan_exclusions,
            extra_candidate_paths=raw_output_root_files,
        )
    )
    discovered = sorted(
        producer_declared_outputs | source_committed_outputs | marker_detected_outputs
    )
    finder_metadata_output_root_paths = _untracked_finder_ds_store_output_root_paths(
        repo_root,
        raw_output_root_files,
        gy_paths=producer_declared_outputs | source_committed_outputs | marker_detected_outputs,
    )
    owned_non_gy_allowlist = _owned_non_gy_allowlist(
        repo_root,
        gy_paths=producer_declared_outputs | source_committed_outputs | marker_detected_outputs,
        issues=issues,
        scope_exclusions=marker_scan_exclusions,
        additional_paths=finder_metadata_output_root_paths,
    )
    output_root_files = raw_output_root_files - owned_non_gy_allowlist
    source_input_read_paths = _verified_source_input_read_paths(
        repo_root,
        gy_families,
        output_root_files=output_root_files,
        producer_outputs_by_family=producer_outputs_by_family,
        family_output_paths=family_output_paths,
        scope_exclusions=marker_scan_exclusions,
    )
    accounted_output_root_files = (
        producer_declared_outputs | source_committed_outputs | source_input_read_paths
    )
    for output in sorted(accounted_output_root_files):
        if output not in raw_output_root_files:
            issues.append(
                {
                    "code": "layer3_gy_accounted_output_outside_output_root",
                    "path": output,
                }
            )
    for output in sorted(output_root_files - accounted_output_root_files):
        issues.append(
            {
                "code": "layer3_gy_unaccounted_output_root_file",
                "path": output,
            }
        )
        issues.append(
            {
                "code": "layer3_gy_artifact_not_registered",
                "path": output,
            }
        )
    output_claims: dict[str, list[str]] = {}
    family_ids: set[str] = set()

    for family in gy_families:
        family_id = str(family.get("id") or "")
        gy_outputs = family_output_paths[id(family)]
        if not gy_outputs:
            continue
        family_ids.add(family_id)
        _validate_gy_family_metadata(family, issues)
        family_declared_outputs = producer_outputs_by_family.get(family_id, set())
        lifecycle = str(family.get("lifecycle") or "")
        seen_outputs: set[str] = set()
        for output in gy_outputs:
            if output in seen_outputs:
                issues.append(
                    {
                        "code": "layer3_gy_family_output_listed_more_than_once",
                        "path": output,
                        "family_id": family_id,
                    }
                )
            seen_outputs.add(output)
            output_claims.setdefault(output, []).append(family_id)
            if not (repo_root / output).exists():
                issues.append(
                    {
                        "code": "layer3_gy_registered_output_missing",
                        "path": output,
                        "family_id": family_id,
                    }
                )
            if lifecycle == "generated_committed":
                if output not in family_declared_outputs:
                    issues.append(
                        {
                            "code": "layer3_gy_registered_output_not_declared_by_producer",
                            "path": output,
                            "family_id": family_id,
                        }
                    )
        if lifecycle == "generated_committed":
            family_registered_outputs = set(gy_outputs)
            declared_schemas = schema_versions_by_family.get(family_id, {})
            for output in sorted(family_declared_outputs - family_registered_outputs):
                issues.append(
                    {
                        "code": "layer3_gy_producer_output_not_registered",
                        "path": output,
                        "family_id": family_id,
                    }
                )
            for output in sorted(family_declared_outputs):
                if not (repo_root / output).is_file():
                    issues.append(
                        {
                            "code": "layer3_gy_producer_output_missing",
                            "path": output,
                            "family_id": family_id,
                        }
                    )
                _validate_producer_output_provenance(
                    repo_root,
                    family,
                    output,
                    issues,
                    expected_schema_version=declared_schemas.get(output),
                )
        if lifecycle == "source_committed":
            _validate_source_integrity(repo_root, family, gy_outputs, issues)

    orphan_count = 0
    duplicate_claim_count = 0
    for artifact_path in discovered:
        claiming_families = sorted(set(output_claims.get(artifact_path, [])))
        if not claiming_families:
            orphan_count += 1
            issues.append(
                {
                    "code": "layer3_gy_artifact_not_registered",
                    "path": artifact_path,
                }
            )
        elif len(claiming_families) > 1:
            duplicate_claim_count += 1
            issues.append(
                {
                    "code": "layer3_gy_artifact_registered_multiple_families",
                    "path": artifact_path,
                    "family_ids": ",".join(claiming_families),
                }
            )

    phantom_output_count = sum(1 for output in output_claims if not (repo_root / output).exists())
    registered_artifacts = sorted(
        path
        for path in discovered
        if len(set(output_claims.get(path, []))) == 1 and (repo_root / path).is_file()
    )
    return {
        "status": "pass" if not issues else "fail",
        "issues": issues,
        "discovered_artifacts": discovered,
        "producer_declared_outputs": sorted(producer_declared_outputs),
        "source_committed_outputs": sorted(source_committed_outputs),
        "marker_detected_outputs": sorted(marker_detected_outputs),
        "marker_scan_excluded_paths": sorted(marker_scan_exclusions[0]),
        "marker_scan_excluded_directories": sorted(marker_scan_exclusions[1]),
        "output_root_files": sorted(output_root_files),
        "output_root_non_gy_allowlisted_files": sorted(
            raw_output_root_files & owned_non_gy_allowlist
        ),
        "finder_metadata_output_root_paths": sorted(finder_metadata_output_root_paths),
        "source_input_read_paths": sorted(source_input_read_paths),
        "unaccounted_output_root_files": sorted(output_root_files - accounted_output_root_files),
        "registered_artifacts": registered_artifacts,
        "registered_outputs": sorted(output_claims),
        "registered_artifact_count": len(registered_artifacts),
        "orphan_count": orphan_count,
        "phantom_output_count": phantom_output_count,
        "duplicate_claim_count": duplicate_claim_count,
        "family_ids": sorted(family_ids),
    }


def _discover_gy_artifact_paths(repo_root: Path) -> list[str]:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return []
    generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    issues: list[dict[str, Any]] = []
    marker_scan_exclusions = _marker_scan_exclusions_from_generated(generated, issues)
    gy_families = [
        family
        for family in generated.get("family", [])
        if isinstance(family, dict) and _is_gy_lifecycle_family(family)
    ]
    family_output_paths = _validated_gy_family_output_paths(gy_families, issues)
    producer_declared_outputs = {
        output
        for outputs in _producer_declared_gy_outputs(
            repo_root,
            gy_families,
            issues,
            scope_exclusions=marker_scan_exclusions,
        ).values()
        for output in outputs
    }
    source_committed_outputs = {
        output
        for family in gy_families
        if family.get("lifecycle") == "source_committed"
        for output in family_output_paths[id(family)]
    }
    output_root_directories = _derive_gy_output_root_directories(
        repo_root,
        gy_families,
        family_output_paths,
        producer_declared_outputs,
        source_committed_outputs,
        issues,
    )
    output_root_files = _iter_contract_derived_output_root_files(
        repo_root,
        output_root_directories,
        issues=issues,
    )
    marker_detected_outputs = set(
        _iter_gy_marked_artifact_files(
            repo_root,
            marker_scan_exclusions,
            extra_candidate_paths=output_root_files,
        )
    )
    return sorted(producer_declared_outputs | source_committed_outputs | marker_detected_outputs)


def _lifecycle_facts(
    repo_root: Path,
    lifecycle_report: dict[str, Any],
) -> dict[str, Any]:
    generated = _load_toml(repo_root / "architecture/generated_artifacts.toml")
    families = [family for family in generated.get("family", []) if isinstance(family, dict)]
    layer3_families = [
        family
        for family in families
        if str(family.get("id") or "").startswith("policy-design-case-layer3-")
    ]
    gx_family_ids = {
        str(family.get("id") or "")
        for family in layer3_families
        if str(family.get("id") or "").startswith("policy-design-case-layer3-gx-")
    }
    gy_family_ids = set(lifecycle_report.get("family_ids") or [])
    gy_paths = set(lifecycle_report.get("discovered_artifacts") or []) | set(
        lifecycle_report.get("registered_outputs") or []
    )
    pdc_inventory = _load_json(repo_root / "architecture/policy_design_case/inventory.json")
    pdc_artifacts = [
        artifact for artifact in pdc_inventory.get("artifacts", []) if isinstance(artifact, dict)
    ]
    pdc_gy_entries = [
        artifact for artifact in pdc_artifacts if str(artifact.get("path") or "") in gy_paths
    ]
    public_surface = _load_toml(repo_root / "architecture/public_surface/contract.toml")
    public_generated_families = [
        family
        for family in public_surface.get("generated_artifact_family", [])
        if isinstance(family, dict)
    ]
    return {
        "generated_artifact_family_count": len(families),
        "registered_layer3_family_count": len(layer3_families),
        "registered_layer3_family_ids": sorted(
            str(family.get("id") or "") for family in layer3_families
        ),
        "registered_layer3_output_count": sum(
            len(family.get("outputs") or []) for family in layer3_families
        ),
        "gx_generated_family_registered": bool(gx_family_ids),
        "gy_generated_family_registered": bool(gy_family_ids),
        "gy_generated_family_ids": sorted(gy_family_ids),
        "gy_artifact_files_detected": len(lifecycle_report["discovered_artifacts"]),
        "gy_artifact_files_registered_count": lifecycle_report["registered_artifact_count"],
        "gy_producer_declared_output_count": len(lifecycle_report["producer_declared_outputs"]),
        "gy_source_committed_output_count": len(lifecycle_report["source_committed_outputs"]),
        "gy_output_root_file_count": len(lifecycle_report["output_root_files"]),
        "gy_unaccounted_output_root_count": len(lifecycle_report["unaccounted_output_root_files"]),
        "gy_lifecycle_orphan_count": lifecycle_report["orphan_count"],
        "gy_lifecycle_phantom_output_count": lifecycle_report["phantom_output_count"],
        "gy_lifecycle_duplicate_claim_count": lifecycle_report["duplicate_claim_count"],
        "policy_design_case_inventory_artifact_count": len(pdc_artifacts),
        "policy_design_case_inventory_gy_entries": len(pdc_gy_entries),
        "policy_design_case_inventory_registered_in_generated_artifacts": any(
            "architecture/policy_design_case/inventory.json" in (family.get("outputs") or [])
            for family in families
        ),
        "public_surface_generated_artifact_family_count": len(public_generated_families),
        "gy_public_surface_family_registered": any(
            str(family.get("id") or "") in gy_family_ids for family in public_generated_families
        ),
    }


def validate(
    audit: dict[str, Any],
    *,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Return audit integrity violations."""
    if repo_root is None:
        repo_root = Path(__file__).resolve().parents[3]
    repo_root = repo_root.resolve()
    violations: list[dict[str, Any]] = []
    lifecycle_report = validate_gy_lifecycle_registry(repo_root)
    violations.extend(lifecycle_report["issues"])
    facts = _lifecycle_facts(repo_root, lifecycle_report)

    if audit.get("schema_version") != "layer3_gy_generated_public_lifecycle_audit.v2":
        violations.append({"code": "bad_schema_version", "detail": audit.get("schema_version")})

    methodology = audit.get("methodology")
    if not isinstance(methodology, dict):
        violations.append({"code": "missing_methodology", "detail": "methodology missing"})
        methodology = {}
    expected_methodology = {
        "agents_used": False,
        "network_fetches_run": False,
        "runtime_server_started": False,
        "parsed_generated_artifacts_toml": True,
        "parsed_public_surface_contract": True,
        "parsed_public_surface_markdown": True,
        "parsed_policy_design_case_inventory": True,
        "parsed_runtime_openapi_snapshot": True,
        "filesystem_gy_artifact_inventory": True,
        "runtime_route_execution_reused_from_runtime_surface_audit": True,
    }
    for key, expected in expected_methodology.items():
        if methodology.get(key) != expected:
            violations.append(
                {
                    "code": "methodology_drift",
                    "detail": f"{key}={methodology.get(key)!r}; expected {expected!r}",
                }
            )
    if methodology.get("probe_type") != "source_registry_class_invariant_audit":
        violations.append({"code": "probe_type_drift", "detail": methodology.get("probe_type")})

    classification = audit.get("classification")
    if not isinstance(classification, dict):
        violations.append({"code": "missing_classification", "detail": "classification missing"})
        classification = {}
    expected_classification = {
        "primary": "gy_artifact_lifecycle_registered_and_class_gate_enforced",
        "gap_class": "closed",
        "capability_label": "gy_generated_artifact_lifecycle_class_invariant_complete",
        "route_pinned": True,
        "repair_before_downstream_governance": True,
    }
    for key, expected in expected_classification.items():
        if classification.get(key) != expected:
            violations.append(
                {
                    "code": "classification_drift",
                    "detail": f"{key}={classification.get(key)!r}; expected {expected!r}",
                }
            )
    patterns = set(_list_value(classification.get("patterns")))
    if not patterns >= REQUIRED_PATTERNS:
        violations.append({"code": "pattern_coverage_drift", "detail": sorted(patterns)})

    summary = audit.get("summary")
    if not isinstance(summary, dict):
        violations.append({"code": "missing_summary", "detail": "summary missing"})
        summary = {}
    expected_files = _expected_file_sets(repo_root, lifecycle_report)
    expected_summary = {
        "generated_artifact_family_count": facts["generated_artifact_family_count"],
        "registered_layer3_family_count": facts["registered_layer3_family_count"],
        "registered_layer3_output_count": facts["registered_layer3_output_count"],
        "gx_generated_family_registered": facts["gx_generated_family_registered"],
        "gy_generated_family_registered": facts["gy_generated_family_registered"],
        "gy_artifact_files_detected": facts["gy_artifact_files_detected"],
        "gy_artifact_files_registered_count": facts["gy_artifact_files_registered_count"],
        "gy_producer_declared_output_count": facts["gy_producer_declared_output_count"],
        "gy_source_committed_output_count": facts["gy_source_committed_output_count"],
        "gy_output_root_file_count": facts["gy_output_root_file_count"],
        "gy_unaccounted_output_root_count": facts["gy_unaccounted_output_root_count"],
        "gy_lifecycle_orphan_count": facts["gy_lifecycle_orphan_count"],
        "gy_lifecycle_phantom_output_count": facts["gy_lifecycle_phantom_output_count"],
        "gy_lifecycle_duplicate_claim_count": facts["gy_lifecycle_duplicate_claim_count"],
        "gy_validators_detected": len(expected_files["validators"]),
        "gy_validator_tests_detected": len(expected_files["validator_tests"]),
        "runtime_openapi_family_registered": True,
        "runtime_api_client_family_registered": True,
        "runtime_dashboard_api_types_family_registered": True,
        "public_surface_inventory_family_registered": True,
        "policy_design_case_inventory_artifact_count": (
            facts["policy_design_case_inventory_artifact_count"]
        ),
        "policy_design_case_inventory_gy_entries": facts["policy_design_case_inventory_gy_entries"],
        "policy_design_case_inventory_registered_in_generated_artifacts": facts[
            "policy_design_case_inventory_registered_in_generated_artifacts"
        ],
        "public_surface_generated_artifact_family_count": facts[
            "public_surface_generated_artifact_family_count"
        ],
        "gy_public_surface_family_registered": facts["gy_public_surface_family_registered"],
        "policy_design_case_public_surface_section_hardcoded_in_renderer": True,
        "policy_design_case_public_surface_section_registered_surface_count": 8,
        "layer3_public_export_projection_ref_family_count": 8,
        "runtime_openapi_interesting_surface_route_count": 41,
        "openapi_policy_design_case_projection_has_authority_boundary_fields": True,
        "dashboard_validators_model_runtime_vs_projection_authority": True,
        "overall_status": "gy_lifecycle_registered_and_class_gate_enforced",
    }
    for key, expected in expected_summary.items():
        if summary.get(key) != expected:
            violations.append(
                {
                    "code": "summary_semantics_drift",
                    "detail": f"{key}={summary.get(key)!r}; expected {expected!r}",
                }
            )

    rows = _rows_by_id(audit.get("lifecycle_matrix"), "row_id")
    missing_rows = sorted(REQUIRED_ROWS - set(rows))
    if missing_rows:
        violations.append({"code": "missing_lifecycle_rows", "detail": missing_rows})

    for row_id in (
        "layer3_g1_to_g8_and_gl",
        "layer3_gx_hardening",
        "layer3_gy_task0_audit_artifacts",
        "runtime_openapi_snapshot",
        "runtime_api_client",
        "runtime_dashboard_api_types",
        "public_surface_inventory",
    ):
        row = rows.get(row_id, {})
        if row.get("registered") is not True:
            violations.append({"code": "registered_family_marked_unregistered", "detail": row_id})
        for field in ("source_of_truth", "verifier", "stale_output_behavior"):
            if not str(row.get(field, "")).strip() or row.get(field) == "missing_registry":
                violations.append(
                    {
                        "code": "registered_family_missing_lifecycle_metadata",
                        "detail": f"{row_id}.{field}",
                    }
                )
        if int(row.get("outputs_registered_count") or 0) <= 0:
            violations.append(
                {
                    "code": "registered_family_missing_outputs",
                    "detail": row_id,
                }
            )

    gy_row = rows.get("layer3_gy_task0_audit_artifacts", {})
    if gy_row.get("registered") is not True:
        violations.append({"code": "gy_family_registration_drift", "detail": gy_row})
    if gy_row.get("family_id") != "policy-design-case-layer3-gy-task0-audit-artifacts":
        violations.append({"code": "gy_family_id_drift", "detail": gy_row.get("family_id")})
    if gy_row.get("outputs_registered_count") != facts["gy_artifact_files_registered_count"]:
        violations.append(
            {
                "code": "gy_registered_output_count_drift",
                "detail": gy_row.get("outputs_registered_count"),
            }
        )
    if gy_row.get("stale_output_behavior") != "fail":
        violations.append(
            {
                "code": "gy_stale_policy_drift",
                "detail": gy_row.get("stale_output_behavior"),
            }
        )
    if "registered_source_committed" not in str(gy_row.get("authority_boundary_status", "")):
        violations.append(
            {
                "code": "gy_authority_boundary_drift",
                "detail": gy_row.get("authority_boundary_status"),
            }
        )

    pdc_row = rows.get("policy_design_case_inventory", {})
    if (
        pdc_row.get("registered")
        is not facts["policy_design_case_inventory_registered_in_generated_artifacts"]
    ):
        violations.append({"code": "pdc_inventory_registration_greenwash", "detail": pdc_row})
    if pdc_row.get("contains_gy_entries") is not True:
        violations.append({"code": "pdc_inventory_gy_entry_missing", "detail": pdc_row})
    if pdc_row.get("artifact_count") != facts["policy_design_case_inventory_artifact_count"]:
        violations.append(
            {
                "code": "pdc_inventory_artifact_count_drift",
                "detail": pdc_row.get("artifact_count"),
            }
        )

    surfaces = _rows_by_id(audit.get("public_surface_lifecycle"), "surface_id")
    missing_surfaces = sorted(REQUIRED_SURFACES - set(surfaces))
    if missing_surfaces:
        violations.append({"code": "missing_public_surface_rows", "detail": missing_surfaces})

    pdc_surface = surfaces.get("policy_design_case_generated_audit_surfaces_section", {})
    if pdc_surface.get("gy_surface_registered") is not True:
        violations.append({"code": "gy_public_surface_registration_drift", "detail": pdc_surface})
    if pdc_surface.get("derivation_model") != (
        "hardcoded renderer prose, not derived from policy_design_case/inventory.json"
    ):
        violations.append({"code": "pdc_surface_derivation_drift", "detail": pdc_surface})

    projection_surface = surfaces.get("layer3_public_export_projection_refs", {})
    if projection_surface.get("api_dashboard_enforcement") is not False:
        violations.append(
            {
                "code": "projection_refs_api_enforcement_laundering",
                "detail": projection_surface,
            }
        )
    if projection_surface.get("public_export_route_registered") is not False:
        violations.append(
            {
                "code": "projection_refs_public_export_laundering",
                "detail": projection_surface,
            }
        )

    inventory = audit.get("gy_artifact_inventory")
    if not isinstance(inventory, dict):
        violations.append({"code": "missing_gy_artifact_inventory", "detail": "missing"})
        inventory = {}
    for key, expected in expected_files.items():
        actual = _list_value(inventory.get(key))
        if actual != expected:
            violations.append(
                {
                    "code": "gy_detected_artifact_list_drift",
                    "detail": {"key": key, "actual": actual, "expected": expected},
                }
            )
    if inventory.get("registered_output_count") != facts["gy_artifact_files_registered_count"]:
        violations.append(
            {
                "code": "gy_inventory_registered_output_count_drift",
                "detail": inventory.get("registered_output_count"),
            }
        )

    negatives = _rows_by_id(audit.get("negative_assertions"), "id")
    missing_negatives = sorted(REQUIRED_NEGATIVES - set(negatives))
    if missing_negatives:
        violations.append({"code": "missing_negative_assertions", "detail": missing_negatives})
    for negative_id in REQUIRED_NEGATIVES & set(negatives):
        if negatives[negative_id].get("assertion_holds") is not True:
            violations.append(
                {
                    "code": "negative_assertion_not_enforced",
                    "detail": negative_id,
                }
            )

    acceptance = _list_value(audit.get("acceptance_signal"))
    acceptance_text = "\n".join(acceptance)
    for phrase in REQUIRED_ACCEPTANCE_PHRASES:
        if phrase not in acceptance_text:
            violations.append({"code": "missing_acceptance_guardrail", "detail": phrase})

    return violations


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[3],
        help="Repository root containing architecture/ and docs/.",
    )
    parser.add_argument("--audit", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--check", action="store_true", help="Run fail-closed validation.")
    parser.add_argument("--json", action="store_true")
    args = parse_args_for_timing(
        parser,
        mode_options=("--check",),
    )

    violations = validate(_load(args.audit), repo_root=args.repo_root)
    report = {
        "status": "pass" if not violations else "fail",
        "violation_count": len(violations),
        "violations": violations,
    }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif violations:
        print("FAIL layer3_gy_generated_public_lifecycle_audit")
        for violation in violations:
            detail = violation.get("detail", violation)
            print(f"- {violation['code']}: {detail}")
    else:
        print("PASS layer3_gy_generated_public_lifecycle_audit")
    return 0 if not violations else 1


if __name__ == "__main__":
    import sys

    raise SystemExit(
        run_timed_entrypoint(
            main,
            script_path=__file__,
            argv=sys.argv[1:],
            started_perf_counter=_TIMING_STARTED_AT,
        )
    )
