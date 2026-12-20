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
import ast
import builtins
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import runpy
import stat
import subprocess
import sys
import threading
import tomllib
from collections.abc import Iterable, Sequence
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from tools.lib.fs import FileReadMeasurement, measure_file_reads
from tools.lib.timing import parse_args_for_timing, run_timed_entrypoint
from tools.quality.validation.depth_n_output_declaration import (
    DEPTH_N_GENERATED_FAMILY,
    DEPTH_N_WORKFLOW,
    read_depth_n_declared_output,
)
from tools.quality.validation.directory_health_inventory import iter_git_paths, iter_nul_records

DEFAULT_AUDIT = (
    Path(__file__).resolve().parents[3]
    / "architecture"
    / "policy_design_case"
    / "layer3_gy_task0_audit"
    / "layer3_gy_generated_public_lifecycle_audit.json"
)

REQUIRED_PATTERNS = {
    "P01",
    "P03",
    "P05",
    "P07",
    "P10",
    "P13",
    "P15",
    "P25",
    "P29",
    "P31",
    "P32",
    "P33",
}
REQUIRED_NEGATIVES = {
    "do_not_count_projection_refs_as_api_dashboard_enforcement",
    "unregistered_gy_artifact_probe_fails_class_gate",
    "missing_registered_gy_output_fails_class_gate",
    "duplicate_gy_family_claim_fails_class_gate",
}
REQUIRED_ROWS = {
    "layer3_g1_to_g8_and_gl",
    "layer3_gx_hardening",
    "layer3_gy_task0_audit_artifacts",
    "runtime_openapi_snapshot",
    "runtime_api_client",
    "runtime_dashboard_api_types",
    "public_surface_inventory",
    "policy_design_case_inventory",
}
REQUIRED_SURFACES = {
    "policy_design_case_generated_audit_surfaces_section",
    "layer3_public_export_projection_refs",
    "runtime_api_dashboard_public_export_routes",
}
REQUIRED_ACCEPTANCE_PHRASES = {
    "producer write-closure",
    "deny-by-default output-root accounting",
    "exactly one generated-artifacts family",
    "missing registered outputs",
    "duplicate family claims",
    "stale_output_behavior",
    "unregistered GY output-root artifacts",
    "may_not_use_for/candidate_only/not_publishable",
}
GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS = {
    "generated_committed",
    "source_committed",
    "surface_out_of_scope",
}
# Only bounds files considered for marker parsing; output-root accounting has no suffix filter.
GY_MARKER_CANDIDATE_EXTENSIONS = {
    ".blob",
    ".json",
    ".jsonl",
    ".md",
    ".toml",
}
GY_SCHEMA_PREFIXES = (
    "policyos.policy_design_case.layer3_gy",
    "layer3_gy",
)
FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE = (
    "policyos",
    "policy_design_case",
)
FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR = "layer3_g"
FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS = 3
GY_LIFECYCLE_MARKER_KEY = "gy_lifecycle_marker"
ScanExclusions = tuple[set[str], set[str]]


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


def _is_gy_lifecycle_family(family: dict[str, Any]) -> bool:
    return family.get("gy_lifecycle_family") is True


def _validate_gy_family_metadata(
    family: dict[str, Any],
    issues: list[dict[str, Any]],
) -> None:
    family_id = str(family.get("id") or "")
    for field in ("id", "owner"):
        if not str(family.get(field) or "").strip():
            issues.append(
                {
                    "code": "layer3_gy_family_lifecycle_metadata_missing",
                    "family_id": family_id,
                    "field": field,
                }
            )
    lifecycle = str(family.get("lifecycle") or "")
    if lifecycle not in GY_LIFECYCLE_ALLOWED_CLASSIFICATIONS:
        issues.append(
            {
                "code": "layer3_gy_family_bad_lifecycle_classification",
                "family_id": family_id,
                "lifecycle": lifecycle,
            }
        )
    if lifecycle == "surface_out_of_scope":
        rationale = str(family.get("surface_out_of_scope_rationale") or "")
        if not rationale.strip():
            issues.append(
                {
                    "code": "layer3_gy_surface_out_of_scope_rationale_missing",
                    "family_id": family_id,
                }
            )
    if lifecycle == "source_committed":
        if not str(family.get("source_committed_rationale") or "").strip():
            issues.append(
                {
                    "code": "layer3_gy_source_committed_rationale_missing",
                    "family_id": family_id,
                }
            )
        if not isinstance(family.get("source_integrity_sha256"), dict):
            issues.append(
                {
                    "code": "layer3_gy_source_integrity_manifest_missing",
                    "family_id": family_id,
                }
            )
    for field, expected in (
        ("gy_lifecycle_family", True),
        ("stale_output_behavior", "fail"),
        ("drift_gate", "automated"),
    ):
        if family.get(field) != expected:
            issues.append(
                {
                    "code": "layer3_gy_family_lifecycle_metadata_bad_value",
                    "family_id": family_id,
                    "field": field,
                    "expected": expected,
                    "actual": str(family.get(field)),
                }
            )
    _family_lifecycle_schema_prefixes(family, issues)
    if not family.get("regenerate_commands"):
        issues.append({"code": "layer3_gy_regenerate_command_missing", "family_id": family_id})
    if not family.get("check_command"):
        issues.append({"code": "layer3_gy_check_command_missing", "family_id": family_id})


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


def _validate_declared_output_path(
    value: object,
    issues: list[dict[str, Any]],
    *,
    source: str,
    family_id: str | None = None,
    bad_path_code: str = "layer3_gy_output_path_bad_path",
    bad_type_code: str = "layer3_gy_output_path_bad_type",
    workflow: str | None = None,
) -> str | None:
    """Validate one exact POSIX repo-relative output path before root derivation."""
    if not isinstance(value, str):
        issue: dict[str, Any] = {
            "code": bad_type_code,
            "source": source,
            "value_type": type(value).__name__,
        }
        if family_id is not None:
            issue["family_id"] = family_id
        if workflow is not None:
            issue["workflow"] = workflow
        issues.append(issue)
        return None

    normalized = _normalize_repo_relative_path(value)
    if normalized:
        return normalized
    issue = {
        "code": bad_path_code,
        "source": source,
        "path": value,
    }
    if family_id is not None:
        issue["family_id"] = family_id
    if workflow is not None:
        issue["workflow"] = workflow
    issues.append(issue)
    return None


def _validated_declared_output_paths(
    value: object,
    issues: list[dict[str, Any]],
    *,
    source: str,
    present: bool,
    family_id: str | None = None,
    workflow: str | None = None,
    bad_collection_code: str = "layer3_gy_output_paths_bad_type",
    bad_path_code: str = "layer3_gy_output_path_bad_path",
    bad_item_type_code: str = "layer3_gy_output_path_bad_type",
) -> list[str]:
    """Validate one declared output collection and every path before root derivation."""
    if not present:
        return []
    if not isinstance(value, (list, tuple, set)):
        issue: dict[str, Any] = {
            "code": bad_collection_code,
            "source": source,
            "value_type": type(value).__name__,
        }
        if family_id is not None:
            issue["family_id"] = family_id
        if workflow is not None:
            issue["workflow"] = workflow
        issues.append(issue)
        return []

    outputs: list[str] = []
    for item in value:
        output = _validate_declared_output_path(
            item,
            issues,
            source=source,
            family_id=family_id,
            workflow=workflow,
            bad_path_code=bad_path_code,
            bad_type_code=bad_item_type_code,
        )
        if output is not None:
            outputs.append(output)
    return outputs


def _validated_gy_family_output_paths(
    gy_families: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> dict[int, list[str]]:
    """Validate family outputs once so every consumer shares the same path set."""
    validated: dict[int, list[str]] = {}
    for family in gy_families:
        family_id = str(family.get("id") or "")
        validated[id(family)] = _validated_declared_output_paths(
            family.get("outputs"),
            issues,
            source="generated_artifacts.family.outputs",
            present="outputs" in family,
            family_id=family_id,
        )
    return validated


def _derive_gy_output_root_directories(
    repo_root: Path,
    gy_families: list[dict[str, Any]],
    family_output_paths: dict[int, list[str]],
    producer_declared_outputs: set[str],
    source_committed_outputs: set[str],
    issues: list[dict[str, Any]],
) -> set[str]:
    output_paths = set(producer_declared_outputs) | set(source_committed_outputs)
    for family in gy_families:
        output_paths.update(family_output_paths[id(family)])
    output_paths.update(
        _public_surface_gy_generated_artifact_outputs(
            repo_root,
            gy_family_ids={str(family.get("id") or "") for family in gy_families},
            issues=issues,
        )
    )
    return {
        PurePosixPath(output).parent.as_posix()
        for output in output_paths
        if PurePosixPath(output).parent.as_posix() != "."
    }


def _public_surface_gy_generated_artifact_outputs(
    repo_root: Path,
    *,
    gy_family_ids: set[str],
    issues: list[dict[str, Any]] | None = None,
) -> set[str]:
    contract_path = repo_root / "architecture/public_surface/contract.toml"
    if not contract_path.is_file():
        return set()
    try:
        contract = tomllib.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    issue_sink = issues if issues is not None else []
    outputs: set[str] = set()
    for family in contract.get("generated_artifact_family", []):
        if not isinstance(family, dict):
            continue
        family_id = str(family.get("id") or "")
        if family_id not in gy_family_ids and not family_id.startswith(
            "policy-design-case-layer3-gy"
        ):
            continue
        outputs.update(
            _validated_declared_output_paths(
                family.get("outputs"),
                issue_sink,
                source="public_surface.generated_artifact_family.outputs",
                present="outputs" in family,
                family_id=family_id,
            )
        )
    return outputs


def _iter_contract_derived_output_root_files(
    repo_root: Path,
    output_root_directories: set[str],
    *,
    issues: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return the complete member inventory beneath selected output roots."""
    return _iter_repo_relative_output_files(
        repo_root,
        output_root_directories,
        issues=issues,
    )


class _ObservedSourceBinaryReader:
    """Hash bytes actually returned by one bounded candidate-file read."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        path: str,
        expected_sha256: str,
        expected_bytes: int,
        measurement: FileReadMeasurement,
    ) -> None:
        self._stream = stream
        self._path = path
        self._expected_sha256 = expected_sha256
        self._expected_bytes = expected_bytes
        self._measurement = measurement
        self._digest = hashlib.sha256()
        self._byte_count = 0
        self._read_called = False
        self._seek_called = False
        self._unsupported_access = False
        self._closed = False

    def _record(self, value: object) -> None:
        if isinstance(value, (bytes, bytearray, memoryview)):
            data = bytes(value)
            self._digest.update(data)
            self._byte_count += len(data)
            self._read_called = True

    def read(self, size: int = -1) -> bytes:
        value = self._stream.read(size)
        self._record(value)
        return value

    def read1(self, size: int = -1) -> bytes:
        reader = getattr(self._stream, "read1", self._stream.read)
        value = reader(size)
        self._record(value)
        return value

    def readall(self) -> bytes:
        reader = getattr(self._stream, "readall", self._stream.read)
        value = reader()
        self._record(value)
        return value

    def readinto(self, buffer: bytearray | memoryview) -> int | None:
        count = self._stream.readinto(buffer)
        if count:
            self._record(memoryview(buffer)[:count])
        return count

    def readinto1(self, buffer: bytearray | memoryview) -> int | None:
        reader = getattr(self._stream, "readinto1", self._stream.readinto)
        count = reader(buffer)
        if count:
            self._record(memoryview(buffer)[:count])
        return count

    def readline(self, size: int = -1) -> bytes:
        value = self._stream.readline(size)
        self._record(value)
        return value

    def readlines(self, hint: int = -1) -> list[bytes]:
        values = self._stream.readlines(hint)
        for value in values:
            self._record(value)
        return values

    def seek(self, offset: int, whence: int = 0) -> int:
        self._seek_called = True
        return self._stream.seek(offset, whence)

    def __iter__(self) -> _ObservedSourceBinaryReader:
        return self

    def __next__(self) -> bytes:
        value = self.readline()
        if not value:
            raise StopIteration
        return value

    def __enter__(self) -> _ObservedSourceBinaryReader:
        self._stream.__enter__()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        try:
            result = self._stream.__exit__(exc_type, exc, tb)
        finally:
            self.close()
        return bool(result)

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._stream.close()
        finally:
            self._closed = True
            digest = self._digest.hexdigest()
            self._measurement.record(
                Path(self._path),
                "observed_python_binary_read",
                status="read" if self._read_called else "opened_without_read",
                bytes=self._byte_count,
                sha256=digest if self._read_called else None,
                complete_candidate_read=(
                    self._read_called
                    and not self._seek_called
                    and not self._unsupported_access
                    and self._byte_count == self._expected_bytes
                    and digest == self._expected_sha256
                ),
            )

    def __getattr__(self, name: str) -> object:
        if name in {"raw", "peek", "fileno", "detach"}:
            self._unsupported_access = True
        return getattr(self._stream, name)


_SOURCE_PATH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])((?:architecture|src|tools|tests)/"
    r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+)"
)


def _source_of_truth_path_candidates(value: object) -> tuple[str, ...]:
    """Parse exact path-shaped selectors; declarations alone never grant source role."""
    if not isinstance(value, str):
        return ()
    paths = {
        normalized
        for match in _SOURCE_PATH_TOKEN.finditer(value)
        if (normalized := _normalize_repo_relative_path(match.group(1).rstrip(".,;:")))
    }
    return tuple(sorted(paths))


def _sha256_regular_file(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _environment_sha256() -> str:
    frozen = json.dumps(
        sorted(os.environ.items()),
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(frozen).hexdigest()


def _configured_check_module(
    family: dict[str, Any],
) -> tuple[str, tuple[str, ...]] | None:
    """Accept only the declared ``uv run python -m ... --check`` command shape."""
    command = family.get("check_command")
    workflow = family.get("workflow")
    if (
        not isinstance(command, list)
        or len(command) < 6
        or any(not isinstance(item, str) or not item for item in command)
        or command[:4] != ["uv", "run", "python", "-m"]
        or not isinstance(workflow, str)
        or not workflow.endswith(".py")
    ):
        return None
    module_name = command[4]
    expected_module = workflow[:-3].replace("/", ".")
    arguments = tuple(command[5:])
    if module_name != expected_module or "--check" not in arguments:
        return None
    if any(flag in arguments for flag in ("--write", "--declare", "--declare-proof-input")):
        return None
    return module_name, arguments


def _verified_source_input_read_paths(
    repo_root: Path,
    gy_families: list[dict[str, Any]],
    *,
    output_root_files: set[str],
    producer_outputs_by_family: dict[str, set[str]],
    family_output_paths: dict[int, list[str]],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    """Subtract only exact source candidates read by a successful bound check run.

    Source declarations choose candidates inside that family's selected output roots.
    Same-process reads qualify only while the complete selected-root member set, byte
    identities, workflow, arguments, environment, and declared output identities stay
    stable. This proves bounded Python file-read use, not causality or authority.
    """
    qualified: set[str] = set()
    for family in gy_families:
        if family.get("lifecycle") != "generated_committed":
            continue
        family_id = str(family.get("id") or "")
        outputs = set(family_output_paths.get(id(family), [])) | set(
            producer_outputs_by_family.get(family_id, set())
        )
        output_root_directories = tuple(
            _minimal_repo_relative_directories(
                {
                    PurePosixPath(output).parent.as_posix()
                    for output in outputs
                    if PurePosixPath(output).parent.as_posix() != "."
                }
            )
        )
        if not output_root_directories:
            continue
        candidates = tuple(
            sorted(
                path
                for path in _source_of_truth_path_candidates(family.get("source_of_truth"))
                if path in output_root_files
                and any(path.startswith(f"{root}/") for root in output_root_directories)
            )
        )
        if not candidates:
            continue
        try:
            qualified.update(
                _execute_bound_family_check_for_source_reads(
                    repo_root,
                    family,
                    candidates=candidates,
                    outputs=tuple(sorted(outputs)),
                    output_root_directories=output_root_directories,
                    scope_exclusions=scope_exclusions,
                )
            )
        except (OSError, RuntimeError, ValueError, TypeError):
            # Unsupported or stale observations leave every candidate unaccounted.
            continue
    return qualified


def _execute_bound_family_check_for_source_reads(
    repo_root: Path,
    family: dict[str, Any],
    *,
    candidates: tuple[str, ...],
    outputs: tuple[str, ...],
    output_root_directories: tuple[str, ...],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    """Run a supported check and recheck the selected output-root basis."""
    configured = _configured_check_module(family)
    if configured is None or not candidates or not outputs or not output_root_directories:
        return set()
    module_name, arguments = configured
    workflow = family.get("workflow")
    assert isinstance(workflow, str)
    workflow_relative = _normalize_repo_relative_path(workflow)
    workflow_path = repo_root / workflow_relative if workflow_relative else Path()
    workflow_digest_before = _sha256_regular_file(workflow_path)
    if workflow_digest_before is None or not _repo_source_file_is_safe(
        repo_root, workflow_relative
    ):
        return set()

    expected_module = workflow_relative[:-3].replace("/", ".")
    try:
        module_spec = importlib.util.find_spec(module_name)
    except (ImportError, ModuleNotFoundError, ValueError):
        return set()
    if (
        module_name != expected_module
        or module_spec is None
        or not isinstance(module_spec.origin, str)
        or not module_spec.origin.endswith(".py")
    ):
        return set()
    try:
        module_path = Path(module_spec.origin).resolve(strict=True)
    except OSError:
        return set()
    module_digest_before = _sha256_regular_file(module_path)
    if module_digest_before is None or module_digest_before != workflow_digest_before:
        return set()

    # ``uv run python`` must resolve to the same project environment as this process.
    active_prefix = Path(sys.prefix).resolve()
    code_root = next(
        (
            parent
            for parent in module_path.parents
            if (parent / ".venv").is_dir() and (parent / ".venv").resolve() == active_prefix
        ),
        None,
    )
    if code_root is None:
        return set()
    if threading.active_count() != 1:
        return set()
    active_environment = os.environ.get("VIRTUAL_ENV")
    if active_environment and Path(active_environment).resolve() != Path(sys.prefix).resolve():
        return set()

    check_cwd_value = family.get("check_cwd", ".")
    if not isinstance(check_cwd_value, str):
        return set()
    if check_cwd_value in {"", "."}:
        check_cwd = repo_root
    else:
        declared_cwd = Path(check_cwd_value)
        if declared_cwd.is_absolute():
            try:
                check_cwd = declared_cwd.resolve(strict=True)
                check_cwd.relative_to(code_root)
            except (OSError, ValueError):
                return set()
            if check_cwd != declared_cwd:
                return set()
        else:
            check_cwd_relative = _normalize_repo_relative_path(check_cwd_value)
            if not check_cwd_relative:
                return set()
            check_cwd = repo_root
            for part in PurePosixPath(check_cwd_relative).parts:
                check_cwd = check_cwd / part
                if check_cwd.is_symlink():
                    return set()
            try:
                check_cwd.resolve(strict=True).relative_to(code_root)
            except (OSError, ValueError):
                return set()
        if not check_cwd.is_dir() or check_cwd.is_symlink():
            return set()

    if "--world-cas" in arguments:
        index = arguments.index("--world-cas")
        if index + 1 >= len(arguments):
            return set()
        cas_path = Path(arguments[index + 1])
        if not cas_path.is_absolute():
            cas_path = check_cwd / cas_path
        if cas_path.is_symlink() or not cas_path.is_dir():
            # Some check entrypoints build a missing CAS as a convenience. Never do that here.
            return set()

    output_root_before = _snapshot_selected_output_root_files(
        repo_root,
        output_root_directories,
    )
    if output_root_before is None:
        return set()
    output_identities: set[tuple[int, int]] = set()
    for relative in outputs:
        identity = _repo_file_lstat_identity(repo_root, relative)
        if identity is None:
            return set()
        output_identities.add(identity)
    candidate_hashes: dict[str, tuple[tuple[int, int], str, int]] = {}
    for relative in candidates:
        identity = _repo_file_lstat_identity(repo_root, relative)
        if identity is None or identity in output_identities or relative in outputs:
            continue
        snapshot = _snapshot_regular_repo_file(repo_root, relative)
        if snapshot is None or (snapshot[0], snapshot[1]) != identity:
            continue
        candidate_hashes[relative] = (identity, snapshot[5], snapshot[2])
    if not candidate_hashes:
        return set()

    environment_digest = _environment_sha256()
    candidate_by_absolute_path = {
        (repo_root / relative).absolute(): (relative, sha, byte_count)
        for relative, (_identity, sha, byte_count) in candidate_hashes.items()
    }
    unsupported_candidates: set[str] = set()
    read_events: list[dict[str, Any]] = []
    old_builtin_open = builtins.open
    old_io_open = io.open
    old_argv = sys.argv
    old_path = list(sys.path)
    old_cwd = Path.cwd()
    old_dont_write_bytecode = sys.dont_write_bytecode
    old_environment = dict(os.environ)
    stdout = io.StringIO()
    stderr = io.StringIO()
    exit_code = 1
    environment_changed_during_invocation = False
    snapshot: dict[str, Any] = {"inputs": []}
    try:
        with measure_file_reads(repo_root) as measurement:

            def _observed_open_factory(original_open: Any) -> Any:
                def _observed_open(
                    file: object,
                    mode: str = "r",
                    *args: object,
                    **kwargs: object,
                ) -> Any:
                    stream = original_open(file, mode, *args, **kwargs)
                    if not isinstance(file, (str, bytes, os.PathLike)):
                        return stream
                    try:
                        raw_path = Path(os.fsdecode(file))
                    except (TypeError, ValueError):
                        return stream
                    absolute = raw_path if raw_path.is_absolute() else Path.cwd() / raw_path
                    try:
                        absolute = Path(os.path.abspath(absolute))
                    except OSError:
                        return stream
                    source = candidate_by_absolute_path.get(absolute)
                    if source is None or not ("r" in mode or "+" in mode):
                        return stream
                    relative, expected_sha, expected_bytes = source
                    if "b" not in mode:
                        unsupported_candidates.add(relative)
                        measurement.record(
                            Path(relative),
                            "observed_python_text_read_unsupported",
                            status="unsupported",
                        )
                        return stream
                    return _ObservedSourceBinaryReader(
                        stream,
                        path=relative,
                        expected_sha256=expected_sha,
                        expected_bytes=expected_bytes,
                        measurement=measurement,
                    )

                return _observed_open

            builtins.open = _observed_open_factory(old_builtin_open)
            io.open = _observed_open_factory(old_io_open)
            sys.dont_write_bytecode = True
            sys.path[:] = [str(code_root), str(code_root / "src"), *old_path]
            sys.argv = [str(module_path), *arguments]
            os.chdir(check_cwd)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    runpy.run_module(module_name, run_name="__main__", alter_sys=True)
                    exit_code = 0
                except SystemExit as exc:
                    exit_code = (
                        0 if exc.code is None else int(exc.code) if isinstance(exc.code, int) else 1
                    )
                except Exception:
                    exit_code = 1
            snapshot = measurement.snapshot(complete_verdict=False)
    except (OSError, RuntimeError, ValueError, TypeError):
        return set()
    finally:
        environment_changed_during_invocation = _environment_sha256() != environment_digest
        os.environ.clear()
        os.environ.update(old_environment)
        builtins.open = old_builtin_open
        io.open = old_io_open
        sys.argv = old_argv
        sys.path[:] = old_path
        sys.dont_write_bytecode = old_dont_write_bytecode
        os.chdir(old_cwd)

    if exit_code != 0 or environment_changed_during_invocation:
        return set()
    if (
        _sha256_regular_file(workflow_path) != workflow_digest_before
        or _sha256_regular_file(module_path) != module_digest_before
    ):
        return set()
    output_root_after = _snapshot_selected_output_root_files(
        repo_root,
        output_root_directories,
    )
    if output_root_after is None or output_root_after != output_root_before:
        return set()
    for relative, (expected_identity, expected_digest, expected_bytes) in candidate_hashes.items():
        candidate_snapshot = _snapshot_regular_repo_file(repo_root, relative)
        if candidate_snapshot is None:
            return set()
        if (
            (candidate_snapshot[0], candidate_snapshot[1]) != expected_identity
            or candidate_snapshot[5] != expected_digest
            or candidate_snapshot[2] != expected_bytes
        ):
            return set()

    for item in snapshot["inputs"]:
        if item.get("operation") == "observed_python_binary_read" and item.get("status") == "read":
            read_events.append(item)
    qualified: set[str] = set()
    for relative, (_identity, expected_digest, expected_bytes) in candidate_hashes.items():
        if relative in unsupported_candidates:
            continue
        if any(
            event.get("path") == relative
            and event.get("complete_candidate_read") is True
            and event.get("bytes") == expected_bytes
            and event.get("sha256") == expected_digest
            for event in read_events
        ):
            qualified.add(relative)
    return qualified


def _minimal_repo_relative_directories(directories: Iterable[str]) -> list[str]:
    """Collapse overlapping repo-relative roots to their ancestor set."""
    normalized = {
        path for directory in directories if (path := _normalize_repo_relative_path(str(directory)))
    }
    minimal: list[str] = []
    for path in sorted(normalized, key=lambda value: (len(PurePosixPath(value).parts), value)):
        if any(path.startswith(f"{parent}/") for parent in minimal):
            continue
        minimal.append(path)
    return minimal


def _safe_repo_directory(repo_root: Path, relative: str) -> Path | None:
    """Resolve an existing repo directory without crossing a symlink."""
    repo_root = repo_root.resolve()
    normalized = _normalize_repo_relative_path(relative)
    if not normalized:
        return None
    path = repo_root
    for part in PurePosixPath(normalized).parts:
        path = path / part
        if path.is_symlink():
            return None
    try:
        path.resolve(strict=True).relative_to(repo_root)
    except (OSError, RuntimeError, ValueError):
        return None
    return path if path.is_dir() else None


def _repo_path_lstat(
    repo_root: Path,
    relative: str,
) -> tuple[Path, os.stat_result] | None:
    """Return one repo path's lstat after rejecting every symlink parent."""
    normalized = _normalize_discovered_repo_relative_path(relative)
    if not normalized:
        return None
    root = repo_root.resolve()
    path = root
    parts = PurePosixPath(normalized).parts
    for part in parts[:-1]:
        path = path / part
        try:
            parent_info = path.lstat()
        except OSError:
            return None
        if not stat.S_ISDIR(parent_info.st_mode):
            return None
    path = path / parts[-1]
    try:
        return path, path.lstat()
    except OSError:
        return None


def _repo_file_lstat_identity(repo_root: Path, relative: str) -> tuple[int, int] | None:
    """Return identity only for a regular leaf with nonsymlink parents."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return None
    _path, info = observed
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def _snapshot_regular_repo_file(
    repo_root: Path,
    relative: str,
) -> tuple[int, int, int, int, int, str] | None:
    """Hash a regular nonsymlink file while binding its lstat identity and times."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return None
    path, before = observed
    if not stat.S_ISREG(before.st_mode):
        return None
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return None
    digest = hashlib.sha256()
    byte_count = 0
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            return None
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
            byte_count += len(chunk)
        after_descriptor = os.fstat(descriptor)
        after_path = path.lstat()
        if (
            (after_descriptor.st_dev, after_descriptor.st_ino) != (opened.st_dev, opened.st_ino)
            or (after_path.st_dev, after_path.st_ino) != (opened.st_dev, opened.st_ino)
            or after_descriptor.st_size != opened.st_size
            or after_descriptor.st_mtime_ns != opened.st_mtime_ns
            or after_descriptor.st_ctime_ns != opened.st_ctime_ns
            or byte_count != opened.st_size
        ):
            return None
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return (
        opened.st_dev,
        opened.st_ino,
        byte_count,
        opened.st_mtime_ns,
        opened.st_ctime_ns,
        digest.hexdigest(),
    )


def _selected_output_root_member_inventory(
    repo_root: Path,
    output_root_directories: Iterable[str],
) -> tuple[list[str], list[str]]:
    """Enumerate all selected-root members and paths whose contents are unobservable.

    Membership is independent of marker suffixes and marker-scan exclusions. Directory
    symlinks are retained as leaf members but never traversed. Errors are returned for a
    typed fail-closed issue or source-read refusal rather than being treated as absence.
    """
    repo_root = repo_root.resolve()
    roots = tuple(_minimal_repo_relative_directories(output_root_directories))
    committed_paths, git_incomplete = _committed_output_root_member_paths(repo_root, roots)
    paths: set[str] = set(committed_paths)
    incomplete: set[str] = set(git_incomplete)

    def repo_relative(path: Path, fallback: str) -> str:
        try:
            return path.relative_to(repo_root).as_posix()
        except ValueError:
            return fallback

    for relative_directory in roots:
        root = _safe_repo_directory(repo_root, relative_directory)
        if root is None:
            if _repo_directory_resolution_is_unsafe(repo_root, relative_directory):
                incomplete.add(relative_directory)
            continue

        def record_walk_error(
            error: OSError,
            *,
            selected_root: Path = root,
            root_name: str = relative_directory,
        ) -> None:
            raw_path = error.filename
            error_path = Path(os.fsdecode(raw_path)) if raw_path else selected_root
            incomplete.add(repo_relative(error_path, root_name))

        for directory, dirnames, filenames in os.walk(
            root,
            topdown=True,
            onerror=record_walk_error,
            followlinks=False,
        ):
            current = Path(directory)
            for name in tuple(dirnames):
                path = current / name
                relative = repo_relative(path, relative_directory)
                try:
                    info = path.lstat()
                except OSError:
                    paths.add(relative)
                    incomplete.add(relative)
                    dirnames.remove(name)
                    continue
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    paths.add(relative)
                    dirnames.remove(name)
            for name in filenames:
                path = current / name
                relative = repo_relative(path, relative_directory)
                paths.add(relative)
                try:
                    path.lstat()
                except OSError:
                    incomplete.add(relative)

    return sorted(paths), sorted(incomplete)


def _committed_output_root_member_paths(
    repo_root: Path,
    roots: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read committed members only below selected roots for this immutable HEAD."""
    if not roots:
        return (), ()
    try:
        head_result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
            cwd=repo_root,
            check=False,
            capture_output=True,
        )
    except OSError:
        return (), roots
    if head_result.returncode == 1:
        # An initialized repository with no commit has no committed root members.
        return (), ()
    if head_result.returncode != 0:
        return (), roots
    head = head_result.stdout.decode("ascii", errors="strict").strip()
    try:
        prefix = _git_worktree_prefix(repo_root)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return (), roots
    return _committed_output_root_members_for_head(str(repo_root), head, prefix, roots)


@lru_cache(maxsize=128)
def _committed_output_root_members_for_head(
    repo_root: str,
    head: str,
    prefix: str,
    roots: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Cache only immutable tree paths; every call still re-walks the working roots."""
    pathspec_prefix = f"{prefix}/" if prefix else ""
    pathspecs = [f":(top,literal){pathspec_prefix}{root}" for root in roots]
    command = ["git", "ls-tree", "-r", "--full-tree", "-z", head, "--", *pathspecs]
    try:
        process = subprocess.Popen(  # noqa: S603
            command,
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError:
        return (), roots
    assert process.stdout is not None
    paths: set[str] = set()
    malformed = False
    try:
        chunks = iter(lambda: process.stdout.read(64 * 1024), b"")
        for record in iter_nul_records(chunks):
            _metadata, separator, git_path = record.partition("\t")
            if not separator:
                malformed = True
                continue
            relative = git_path
            if prefix:
                prefix_with_separator = f"{prefix}/"
                if not relative.startswith(prefix_with_separator):
                    continue
                relative = relative[len(prefix_with_separator) :]
            normalized = _normalize_discovered_repo_relative_path(relative)
            if not normalized:
                malformed = True
                continue
            if any(normalized == root or normalized.startswith(f"{root}/") for root in roots):
                paths.add(normalized)
        returncode = process.wait()
        if returncode or malformed:
            return tuple(sorted(paths)), roots
        return tuple(sorted(paths)), ()
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
            process.wait()


def _repo_directory_resolution_is_unsafe(repo_root: Path, relative: str) -> bool:
    """Distinguish a missing output root from an existing unsafe or unreadable one."""
    path = repo_root.resolve()
    for part in PurePosixPath(relative).parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if not stat.S_ISDIR(info.st_mode):
            return True
    return False


def _snapshot_output_root_member(repo_root: Path, relative: str) -> tuple[Any, ...] | None:
    """Bind one selected root member's identity and, when regular, its bytes."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return None
    path, info = observed
    common = (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    if stat.S_ISREG(info.st_mode):
        snapshot = _snapshot_regular_repo_file(repo_root, relative)
        return ("regular", *snapshot) if snapshot is not None else None
    if stat.S_ISLNK(info.st_mode):
        try:
            return ("symlink", *common, os.readlink(path))
        except OSError:
            return None
    return ("other", *common)


def _snapshot_selected_output_root_files(
    repo_root: Path,
    output_root_directories: Iterable[str],
) -> dict[str, tuple[Any, ...]] | None:
    """Recompute complete root membership and bind each member before and after checks."""
    paths, incomplete = _selected_output_root_member_inventory(
        repo_root,
        output_root_directories,
    )
    if incomplete:
        return None
    snapshot: dict[str, tuple[Any, ...]] = {}
    for relative in paths:
        member = _snapshot_output_root_member(repo_root, relative)
        if member is None:
            return None
        snapshot[relative] = member
    return snapshot


def _repo_file_is_safe(repo_root: Path, relative: str) -> bool:
    """Require a repo-contained regular file with nonsymlink parent traversal.

    The leaf may be a file symlink when its resolved target is a regular file inside the
    repository. This is the existing inventory policy; source-read eligibility is stricter.
    """
    normalized = _normalize_discovered_repo_relative_path(relative)
    if not normalized:
        return False
    root = repo_root.resolve()
    path = root
    parts = PurePosixPath(normalized).parts
    for part in parts[:-1]:
        path = path / part
        if path.is_symlink():
            return False
    path = root.joinpath(*parts)
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved.is_file()


def _repo_source_file_is_safe(repo_root: Path, relative: str) -> bool:
    """Require a regular nonsymlink leaf and nonsymlink parents for read witnesses."""
    return _repo_file_lstat_identity(repo_root, relative) is not None


def _iter_repo_relative_output_files(
    repo_root: Path,
    directories: Iterable[str],
    *,
    issues: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return every member under explicit roots, not only marker-readable formats."""
    paths, incomplete = _selected_output_root_member_inventory(repo_root, directories)
    if issues is not None:
        issues.extend(
            {
                "code": "layer3_gy_output_root_inventory_incomplete",
                "path": relative,
            }
            for relative in incomplete
        )
    return paths


def _iter_gy_marked_artifact_files(
    repo_root: Path,
    scope_exclusions: ScanExclusions,
    *,
    extra_candidate_paths: Iterable[str] = (),
) -> list[str]:
    repo_root = repo_root.resolve()
    paths: set[str] = set()
    for path in _iter_repo_artifact_candidate_files(
        repo_root,
        scope_exclusions,
        extra_candidate_paths=extra_candidate_paths,
    ):
        if _artifact_has_gy_provenance(path):
            paths.add(path.relative_to(repo_root).as_posix())
    return sorted(paths)


def _iter_repo_artifact_candidate_files(
    repo_root: Path,
    scope_exclusions: ScanExclusions,
    *,
    extra_candidate_paths: Iterable[str] = (),
) -> list[Path]:
    """Inventory tracked and fresh nonignored files without walking the worktree."""
    repo_root = repo_root.resolve()
    prefix = _git_worktree_prefix(repo_root)
    paths: set[Path] = set()
    path_sources = (
        ("ls-files", "--cached", "--full-name"),
        ("ls-files", "--others", "--exclude-standard", "--full-name"),
    )
    for command_args in path_sources:
        for git_path in iter_git_paths(repo_root, *command_args):
            if prefix:
                prefix_with_separator = f"{prefix}/"
                if not git_path.startswith(prefix_with_separator):
                    continue
                relative = git_path[len(prefix_with_separator) :]
            else:
                relative = git_path
            normalized = _normalize_discovered_repo_relative_path(relative)
            if (
                not normalized
                or Path(normalized).suffix.lower() not in GY_MARKER_CANDIDATE_EXTENSIONS
            ):
                continue
            if not _is_discovered_artifact_scope_path(
                normalized,
                scope_exclusions=scope_exclusions,
            ):
                continue
            if _repo_file_is_safe(repo_root, normalized):
                paths.add(repo_root / normalized)
    for relative in extra_candidate_paths:
        normalized = _normalize_discovered_repo_relative_path(relative)
        if (
            normalized
            and Path(normalized).suffix.lower() in GY_MARKER_CANDIDATE_EXTENSIONS
            and _is_discovered_artifact_scope_path(
                normalized,
                scope_exclusions=scope_exclusions,
            )
            and _repo_file_is_safe(repo_root, normalized)
        ):
            paths.add(repo_root / normalized)
    return sorted(paths)


def _git_worktree_prefix(repo_root: Path) -> str:
    """Return the current directory's prefix relative to its Git worktree."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-prefix"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    prefix_bytes = result.stdout
    if prefix_bytes.endswith(b"\n"):
        prefix_bytes = prefix_bytes[:-1]
    prefix = prefix_bytes.decode("utf-8", errors="surrogateescape")
    return prefix.removesuffix("/")


def _owned_non_gy_allowlist(
    repo_root: Path,
    *,
    gy_paths: set[str],
    issues: list[dict[str, Any]] | None = None,
    scope_exclusions: ScanExclusions,
    additional_paths: Iterable[str] = (),
) -> set[str]:
    allowed: set[str] = set(additional_paths)
    allowed.update(
        _policy_design_case_inventory_non_gy_paths(
            repo_root,
            gy_paths=gy_paths,
            scope_exclusions=scope_exclusions,
        )
    )
    allowed.update(_generated_artifact_non_gy_outputs(repo_root, gy_paths=gy_paths))
    allowed.update(
        _generated_artifact_gy_output_root_allowlist(
            repo_root,
            gy_paths=gy_paths,
            issues=issues,
            scope_exclusions=scope_exclusions,
        )
    )
    allowed.update(_public_surface_contract_non_gy_paths(repo_root, gy_paths=gy_paths))
    return allowed


def _untracked_finder_ds_store_output_root_paths(
    repo_root: Path,
    output_root_files: set[str],
    *,
    gy_paths: set[str],
) -> set[str]:
    """Classify only untracked Finder metadata inside selected output roots."""
    candidates = {
        path
        for path in output_root_files
        if PurePosixPath(path).name == ".DS_Store" and path not in gy_paths
    }
    if not candidates:
        return set()

    try:
        prefix = _git_worktree_prefix(repo_root)
        prefix_with_separator = f"{prefix}/" if prefix else ""
        tracked: set[str] = set()
        for git_path in iter_git_paths(repo_root, "ls-files", "--cached", "--full-name"):
            if prefix:
                if not git_path.startswith(prefix_with_separator):
                    continue
                relative = git_path[len(prefix_with_separator) :]
            else:
                relative = git_path
            if relative in candidates:
                tracked.add(relative)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return set()

    return {
        path
        for path in candidates - tracked
        if _is_finder_ds_store_file(repo_root, path)
        and not _artifact_has_gy_provenance(repo_root / path)
    }


def _finder_single_leaf_metadata(data: bytes) -> bool:
    """Recognize the bounded three-block Finder layout, failing closed on other layouts."""
    import struct

    if len(data) < 4 + 2048:
        return False
    version, magic, offset, size, repeated = struct.unpack_from(">I4sIII", data)
    if (
        (version, magic, size) != (1, b"Bud1", 2048)
        or offset != repeated
        or offset % size
        or offset + size + 4 != len(data)
    ):
        return False
    root = offset + 4
    count, reserved, allocator, database, leaf = struct.unpack_from(">5I", data, root)
    if (count, reserved, allocator, database) != (3, 0, offset | 11, 64 | 5):
        return False
    # The padded 256-entry block map is followed by one named DSDB record.
    if any(data[root + 20 : root + 1032]) or struct.unpack_from(">I5sI", data, root + 1032) != (
        1,
        b"\x04DSDB",
        1,
    ):
        return False
    leaf_offset, leaf_size = leaf & ~31, 1 << (leaf & 31)
    if (
        leaf_size < 32
        or leaf_offset < 96
        or leaf_offset % leaf_size
        or leaf_offset + leaf_size > offset
    ):
        return False
    node, levels, records, nodes, page = struct.unpack_from(">5I", data, 68)
    if (node, levels, nodes, page) != (2, 0, 1, 4096) or records > (leaf_size - 8) // 12:
        return False
    start = leaf_offset + 4
    if struct.unpack_from(">2I", data, start) != (0, records):
        return False
    return _finder_directory_records(data[start + 8 : start + leaf_size], records)


def _finder_directory_records(body: bytes, count: int) -> bool:
    """Accept only the observed size/time records and zero-filled leaf padding.

    This is a deliberately narrow Finder directory-cache profile. It does
    not interpret other Finder record types or unused allocator pages.
    """
    tags = (b"lg1Scomp", b"moDDblob", b"modDblob", b"ph1Scomp")
    if count % len(tags):
        return False
    position = 0
    names: set[str] = set()
    for _ in range(count // len(tags)):
        directory = None
        for tag in tags:
            units = int.from_bytes(body[position : position + 4], "big")
            position += 4
            if not 0 < units <= 255 or position + 2 * units + 16 > len(body):
                return False
            try:
                name = body[position : position + 2 * units].decode("utf-16-be")
            except UnicodeDecodeError:
                return False
            if directory is None:
                if name in names or name in {".", ".."} or "/" in name or not name.isprintable():
                    return False
                directory = name
                names.add(name)
            if name != directory:
                return False
            position += 2 * units
            if body[position : position + 8] != tag:
                return False
            position += 8
            if tag.endswith(b"blob"):
                if body[position : position + 4] != b"\x00\x00\x00\x08":
                    return False
                position += 4
            position += 8
            if position > len(body):
                return False
    return not any(body[position:])


def _is_finder_ds_store_file(repo_root: Path, relative: str) -> bool:
    """Validate a bounded Finder layout through a stable regular-file read."""
    observed = _repo_path_lstat(repo_root, relative)
    if observed is None:
        return False
    path, before = observed
    if (
        not stat.S_ISREG(before.st_mode)
        or not 2052 <= before.st_size <= 65540
        or before.st_nlink != 1
    ):
        return False
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return False
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return False
    try:
        opened = os.fstat(descriptor)
        identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        opened_identity = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        )
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or opened_identity != identity:
            return False
        data = os.read(descriptor, opened.st_size + 1)
        after = os.fstat(descriptor)
        after_identity = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        try:
            after_path = path.lstat()
        except OSError:
            return False
        after_path_identity = (
            after_path.st_dev,
            after_path.st_ino,
            after_path.st_size,
            after_path.st_mtime_ns,
            after_path.st_ctime_ns,
        )
        return (
            len(data) == opened.st_size
            and _finder_single_leaf_metadata(data)
            and after_identity == identity
            and after_path_identity == identity
        )
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _policy_design_case_inventory_non_gy_paths(
    repo_root: Path,
    *,
    gy_paths: set[str],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    inventory_path = repo_root / "architecture/policy_design_case/inventory.json"
    if not inventory_path.is_file():
        return set()
    try:
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return set()
    allowed: set[str] = set()
    for path in _collect_policy_design_case_paths(inventory):
        if not path or path in gy_paths:
            continue
        if _is_committed_artifact_scope_path(
            path,
            scope_exclusions=scope_exclusions,
        ) and not _artifact_has_gy_provenance(repo_root / path):
            allowed.add(path)
    return allowed


def _collect_policy_design_case_paths(value: object) -> set[str]:
    paths: set[str] = set()
    if isinstance(value, str):
        if value.startswith("architecture/policy_design_case/"):
            paths.add(value)
        return paths
    if isinstance(value, dict):
        for item in value.values():
            paths.update(_collect_policy_design_case_paths(item))
        return paths
    if isinstance(value, list):
        for item in value:
            paths.update(_collect_policy_design_case_paths(item))
    return paths


def _generated_artifact_non_gy_outputs(repo_root: Path, *, gy_paths: set[str]) -> set[str]:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return set()
    try:
        generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    allowed: set[str] = set()
    for family in generated.get("family", []):
        if not isinstance(family, dict) or _is_gy_lifecycle_family(family):
            continue
        for output in family.get("outputs") or []:
            path = str(output)
            if path and path not in gy_paths:
                allowed.add(path)
    return allowed


def _generated_artifact_gy_output_root_allowlist(
    repo_root: Path,
    *,
    gy_paths: set[str],
    issues: list[dict[str, Any]] | None,
    scope_exclusions: ScanExclusions,
) -> set[str]:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return set()
    try:
        generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    allowed: set[str] = set()
    allowed_directories: set[str] = set()
    for entry in generated.get("gy_output_root_allowlist", []):
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")
        for field in ("id", "owner", "rationale"):
            if not str(entry.get(field) or "").strip() and issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_output_root_allowlist_metadata_missing",
                        "entry_id": entry_id,
                        "field": field,
                    }
                )
        paths = {str(path) for path in entry.get("paths") or []}
        directories = {str(directory) for directory in entry.get("directories") or []}
        if not paths and not directories and issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_output_root_allowlist_empty",
                    "entry_id": entry_id,
                }
            )
        for path in sorted(paths):
            if _allowlisted_non_gy_path(
                repo_root,
                path,
                gy_paths=gy_paths,
                issues=issues,
                scope_exclusions=scope_exclusions,
            ):
                allowed.add(path)
        for directory in sorted(directories):
            normalized = _normalize_repo_relative_path(directory)
            if not normalized or _safe_repo_directory(repo_root, normalized) is None:
                if issues is not None:
                    issues.append(
                        {
                            "code": "layer3_gy_output_root_allowlist_directory_missing",
                            "entry_id": entry_id,
                            "path": directory,
                        }
                    )
                continue
            allowed_directories.add(normalized)
    for relative in _iter_repo_relative_output_files(
        repo_root,
        allowed_directories,
        issues=issues,
    ):
        if _allowlisted_non_gy_path(
            repo_root,
            relative,
            gy_paths=gy_paths,
            issues=issues,
            scope_exclusions=scope_exclusions,
        ):
            allowed.add(relative)
    return allowed


def _allowlisted_non_gy_path(
    repo_root: Path,
    path: str,
    *,
    gy_paths: set[str],
    issues: list[dict[str, Any]] | None,
    scope_exclusions: ScanExclusions,
) -> bool:
    if not _is_committed_artifact_scope_path(
        path,
        scope_exclusions=scope_exclusions,
    ):
        return False
    artifact = repo_root / path
    if not artifact.is_file():
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_output_root_allowlist_file_missing",
                    "path": path,
                }
            )
        return False
    if path in gy_paths or _artifact_has_gy_provenance(artifact):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_output_root_allowlist_claims_gy_artifact",
                    "path": path,
                }
            )
        return False
    return True


def _public_surface_contract_non_gy_paths(
    repo_root: Path,
    *,
    gy_paths: set[str],
) -> set[str]:
    contract_path = repo_root / "architecture/public_surface/contract.toml"
    if not contract_path.is_file():
        return set()
    try:
        contract = tomllib.loads(contract_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    allowed: set[str] = {
        "architecture/public_surface/contract.toml",
    }
    public_surface = contract.get("public_surface")
    if isinstance(public_surface, dict):
        for field in ("inventory", "last_mile_shim_caller_report"):
            value = str(public_surface.get(field) or "")
            if value:
                allowed.add(value)
    for package in contract.get("package", []):
        if not isinstance(package, dict):
            continue
        for field in ("readme", "reference_doc"):
            value = str(package.get(field) or "")
            if value:
                allowed.add(value)
    return {path for path in allowed if path not in gy_paths}


def _load_marker_scan_exclusions(
    repo_root: Path,
    issues: list[dict[str, Any]] | None = None,
) -> ScanExclusions:
    generated_path = repo_root / "architecture/generated_artifacts.toml"
    if not generated_path.is_file():
        return set(), set()
    try:
        generated = tomllib.loads(generated_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set(), set()
    return _marker_scan_exclusions_from_generated(generated, issues)


def _marker_scan_exclusions_from_generated(
    generated: dict[str, Any],
    issues: list[dict[str, Any]] | None = None,
) -> ScanExclusions:
    excluded_paths: set[str] = set()
    excluded_directories: set[str] = set()
    for entry in generated.get("gy_marker_scan_exclusion", []):
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")
        for field in ("id", "owner", "rationale"):
            if not str(entry.get(field) or "").strip() and issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_marker_scan_exclusion_metadata_missing",
                        "entry_id": entry_id,
                        "field": field,
                    }
                )
        raw_paths = entry.get("paths") or []
        raw_directories = entry.get("directories") or []
        paths = _normalize_exclusion_values(
            raw_paths,
            entry_id=entry_id,
            field="paths",
            issues=issues,
        )
        directories = _normalize_exclusion_values(
            raw_directories,
            entry_id=entry_id,
            field="directories",
            issues=issues,
        )
        if not paths and not directories and issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_marker_scan_exclusion_empty",
                    "entry_id": entry_id,
                }
            )
        excluded_paths.update(paths)
        excluded_directories.update(directories)
    return excluded_paths, excluded_directories


def _normalize_exclusion_values(
    values: object,
    *,
    entry_id: str,
    field: str,
    issues: list[dict[str, Any]] | None,
) -> set[str]:
    if not isinstance(values, list):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_marker_scan_exclusion_bad_type",
                    "entry_id": entry_id,
                    "field": field,
                }
            )
        return set()
    normalized: set[str] = set()
    for value in values:
        path = _normalize_repo_relative_path(str(value))
        if not path:
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_marker_scan_exclusion_bad_path",
                        "entry_id": entry_id,
                        "field": field,
                        "path": str(value),
                    }
                )
            continue
        normalized.add(path)
    return normalized


def _normalize_repo_relative_path(value: str) -> str:
    """Accept only exact, canonical POSIX repository-relative contract paths."""
    if (
        not value
        or value != value.strip()
        or "\\" in value
        or value.startswith("/")
        or Path(value).is_absolute()
        or re.match(r"^[A-Za-z]:", value)
    ):
        return ""
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return value


def _normalize_discovered_repo_relative_path(value: str) -> str:
    """Validate a path obtained from the POSIX worktree without rewriting names."""
    if not value or value.startswith("/") or Path(value).is_absolute():
        return ""
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return ""
    return value


def _path_is_marker_scan_excluded(
    relative: str,
    scope_exclusions: ScanExclusions,
) -> bool:
    excluded_paths, excluded_directories = scope_exclusions
    if relative in excluded_paths:
        return True
    return any(
        relative == directory or relative.startswith(f"{directory}/")
        for directory in excluded_directories
    )


def _is_committed_artifact_scope_path(
    relative: str,
    *,
    scope_exclusions: ScanExclusions,
) -> bool:
    normalized = _normalize_repo_relative_path(relative)
    if not normalized:
        return False
    if _path_is_marker_scan_excluded(normalized, scope_exclusions):
        return False
    return True


def _is_discovered_artifact_scope_path(
    relative: str,
    *,
    scope_exclusions: ScanExclusions,
) -> bool:
    normalized = _normalize_discovered_repo_relative_path(relative)
    if not normalized or _path_is_marker_scan_excluded(normalized, scope_exclusions):
        return False
    return True


def _artifact_has_gy_provenance(
    path: Path,
    *,
    schema_prefixes: Sequence[str] = GY_SCHEMA_PREFIXES,
) -> bool:
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return False
        return _contains_gy_provenance(payload, schema_prefixes=schema_prefixes)
    if suffix == ".md":
        return _markdown_has_gy_lifecycle_marker(path)
    if suffix == ".toml":
        return _toml_has_gy_lifecycle_marker(path)
    return False


def _contains_gy_provenance(
    value: object,
    *,
    schema_prefixes: Sequence[str] = GY_SCHEMA_PREFIXES,
) -> bool:
    return _contains_gy_provenance_field(
        value,
        provenance_field=False,
        schema_prefixes=schema_prefixes,
    )


def _contains_gy_provenance_field(
    value: object,
    *,
    provenance_field: bool,
    schema_prefixes: Sequence[str],
) -> bool:
    if isinstance(value, str):
        return provenance_field and _is_lifecycle_marker_value(value, schema_prefixes)
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            if key_text in {
                "schema_version",
                "rule_version",
                "producer",
                "generator",
                "proof_source",
                "benchmark_id",
            } and _contains_gy_provenance_field(
                item,
                provenance_field=True,
                schema_prefixes=schema_prefixes,
            ):
                return True
            if _contains_gy_provenance_field(
                item,
                provenance_field=False,
                schema_prefixes=schema_prefixes,
            ):
                return True
    if isinstance(value, list):
        return any(
            _contains_gy_provenance_field(
                item,
                provenance_field=provenance_field,
                schema_prefixes=schema_prefixes,
            )
            for item in value
        )
    return False


def _markdown_has_gy_lifecycle_marker(path: Path) -> bool:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == "---":
            return False
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition(":")
        if separator and key.strip() == GY_LIFECYCLE_MARKER_KEY:
            return _is_gy_marker_value(value.strip().strip("'\""))
    return False


def _toml_has_gy_lifecycle_marker(path: Path) -> bool:
    try:
        payload = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return False
    marker = payload.get(GY_LIFECYCLE_MARKER_KEY)
    return isinstance(marker, str) and _is_gy_marker_value(marker)


def _is_gy_marker_value(value: str) -> bool:
    return _is_lifecycle_marker_value(value, GY_SCHEMA_PREFIXES)


def _is_lifecycle_marker_value(value: str, schema_prefixes: Sequence[str]) -> bool:
    if tuple(schema_prefixes) == GY_SCHEMA_PREFIXES and _has_task_scoped_gy_namespace(value):
        # Discovery must survive removal of the entire family's registration.
        return True
    return any(value.startswith(prefix) for prefix in schema_prefixes)


def _producer_declared_gy_outputs(
    repo_root: Path,
    gy_families: list[dict[str, Any]],
    issues: list[dict[str, Any]] | None = None,
    *,
    scope_exclusions: ScanExclusions | None = None,
    schema_versions_by_family: dict[str, dict[str, str]] | None = None,
) -> dict[str, set[str]]:
    if scope_exclusions is None:
        scope_exclusions = _load_marker_scan_exclusions(repo_root, issues)
    outputs_by_family: dict[str, set[str]] = {}
    for family in gy_families:
        if family.get("lifecycle") != "generated_committed":
            continue
        family_id = str(family.get("id") or "")
        workflow = str(family.get("workflow") or "")
        if not workflow:
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_producer_workflow_missing",
                        "family_id": family_id,
                    }
                )
            continue
        workflow_path = repo_root / workflow
        if not workflow_path.is_file():
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_producer_workflow_missing",
                        "family_id": family_id,
                        "workflow": workflow,
                    }
                )
            continue
        declared, schemas = _load_producer_declared_outputs(
            repo_root,
            workflow_path,
            family_id,
            workflow,
            issues,
            scope_exclusions=scope_exclusions,
        )
        outputs_by_family[family_id] = declared
        if schema_versions_by_family is not None:
            schema_versions_by_family[family_id] = schemas
    return outputs_by_family


def _load_producer_declared_outputs(
    repo_root: Path,
    workflow_path: Path,
    family_id: str,
    workflow: str,
    issues: list[dict[str, Any]] | None,
    *,
    scope_exclusions: ScanExclusions,
) -> tuple[set[str], dict[str, str]]:
    if family_id == DEPTH_N_GENERATED_FAMILY or workflow == DEPTH_N_WORKFLOW:
        issue_sink = issues if issues is not None else []
        try:
            if (family_id, workflow) != (DEPTH_N_GENERATED_FAMILY, DEPTH_N_WORKFLOW):
                raise ValueError("Depth-N registration does not name its canonical workflow")
            snapshot = _snapshot_regular_repo_file(repo_root, workflow)
            if snapshot is None:
                raise ValueError("Depth-N workflow source is unreadable or not a regular file")
            declaration_source = workflow_path.read_bytes()
            if (
                hashlib.sha256(declaration_source).hexdigest() != snapshot[5]
                or _snapshot_regular_repo_file(repo_root, workflow) != snapshot
            ):
                raise ValueError("Depth-N workflow source changed during declaration read")
            path = read_depth_n_declared_output(ast.parse(declaration_source, filename=workflow))
        except (OSError, SyntaxError, ValueError) as exc:
            issue_sink.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_unloadable",
                    "family_id": family_id,
                    "workflow": workflow,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
            return set(), {}
        outputs = _validated_producer_output_paths(
            [path], family_id, workflow, issue_sink, scope_exclusions
        )
        return outputs, {}

    module_name = (
        "_policyos_gy_declared_outputs_"
        + hashlib.sha256(str(workflow_path).encode("utf-8")).hexdigest()
    )
    spec = importlib.util.spec_from_file_location(module_name, workflow_path)
    if spec is None or spec.loader is None:
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_unloadable",
                    "family_id": family_id,
                    "workflow": workflow,
                }
            )
        return set(), {}
    module = importlib.util.module_from_spec(spec)
    inserted_paths = _ensure_repo_import_paths(repo_root)
    previous_module = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # pragma: no cover - exercised by malformed probe modules.
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_unloadable",
                    "family_id": family_id,
                    "workflow": workflow,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
        return set(), {}
    finally:
        if previous_module is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous_module
        for path in reversed(inserted_paths):
            with contextlib.suppress(ValueError):
                sys.path.remove(path)

    declared_outputs = getattr(module, "declared_outputs", None)
    if not callable(declared_outputs):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_missing",
                    "family_id": family_id,
                    "workflow": workflow,
                }
            )
        return set(), {}
    try:
        raw_outputs = declared_outputs()
    except Exception as exc:  # pragma: no cover - exercised by malformed probe modules.
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_producer_declared_outputs_failed",
                    "family_id": family_id,
                    "workflow": workflow,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            )
        return set(), {}
    issue_sink = issues if issues is not None else []
    outputs = _validated_producer_output_paths(
        raw_outputs, family_id, workflow, issue_sink, scope_exclusions
    )
    schemas = _validated_declared_output_schemas(module, outputs, family_id, workflow, issue_sink)
    return outputs, schemas


def _validated_producer_output_paths(
    raw_outputs: object,
    family_id: str,
    workflow: str,
    issue_sink: list[dict[str, Any]],
    scope_exclusions: ScanExclusions,
) -> set[str]:
    declared_paths = _validated_declared_output_paths(
        raw_outputs,
        issue_sink,
        source="workflow.declared_outputs",
        present=True,
        family_id=family_id,
        workflow=workflow,
        bad_collection_code="layer3_gy_producer_declared_outputs_bad_type",
        bad_path_code="layer3_gy_producer_declared_output_bad_path",
        bad_item_type_code="layer3_gy_producer_declared_output_bad_type",
    )
    outputs: set[str] = set()
    for output in declared_paths:
        if not _is_committed_artifact_scope_path(
            output,
            scope_exclusions=scope_exclusions,
        ):
            issue_sink.append(
                {
                    "code": "layer3_gy_producer_declared_output_bad_path",
                    "family_id": family_id,
                    "workflow": workflow,
                    "path": output,
                }
            )
            continue
        outputs.add(output)
    return outputs


def _validated_declared_output_schemas(
    module: object,
    outputs: set[str],
    family_id: str,
    workflow: str,
    issues: list[dict[str, Any]],
) -> dict[str, str]:
    undeclared = object()
    declare = getattr(module, "declared_output_schema_versions", undeclared)
    if declare is undeclared:
        return {}
    try:
        schemas = declare()
    except Exception as exc:
        reason = type(exc).__name__
    else:
        if (
            isinstance(schemas, dict)
            and set(schemas) == outputs
            and all(
                PurePosixPath(output).suffix.lower() == ".json"
                and isinstance(version, str)
                and bool(version)
                and version == version.strip()
                for output, version in schemas.items()
            )
        ):
            return schemas
        reason = "expected_exact_schema_for_each_declared_json_output"
    issues.append(
        {
            "code": "layer3_gy_producer_output_schemas_invalid",
            "family_id": family_id,
            "workflow": workflow,
            "reason": reason,
        }
    )
    return {}


def _ensure_repo_import_paths(repo_root: Path) -> list[str]:
    inserted: list[str] = []
    for path in (repo_root, repo_root / "src"):
        value = str(path)
        if value not in sys.path:
            sys.path.insert(0, value)
            inserted.append(value)
    return inserted


def _validate_producer_output_provenance(
    repo_root: Path,
    family: dict[str, Any],
    output: str,
    issues: list[dict[str, Any]],
    *,
    expected_schema_version: str | None = None,
) -> None:
    family_id = str(family.get("id") or "")
    path = repo_root / output
    if not path.exists():
        return
    issue = {
        "code": "layer3_gy_producer_output_provenance_missing",
        "family_id": family_id,
        "path": output,
    }
    if expected_schema_version is None:
        if not _artifact_has_gy_provenance(
            path, schema_prefixes=_family_lifecycle_schema_prefixes(family)
        ):
            issues.append(issue)
        return

    observed_schema_version = None
    try:
        raw_output = path.read_bytes()
        issue["artifact_sha256"] = hashlib.sha256(raw_output).hexdigest()
        payload = json.loads(raw_output.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        reason = "json_output_unreadable"
    else:
        schema_version = payload.get("schema_version") if isinstance(payload, dict) else None
        if isinstance(schema_version, str):
            observed_schema_version = schema_version
        if observed_schema_version == expected_schema_version:
            return
        reason = (
            "top_level_schema_version_missing"
            if observed_schema_version is None
            else "schema_version_mismatch"
        )
    issues.append(
        {
            **issue,
            "reason": reason,
            "expected_schema_version": expected_schema_version,
            "observed_schema_version": observed_schema_version,
        }
    )


def _family_lifecycle_schema_prefixes(
    family: dict[str, Any],
    issues: list[dict[str, Any]] | None = None,
) -> tuple[str, ...]:
    family_id = str(family.get("id") or "")
    raw_prefixes = family.get("lifecycle_schema_prefixes")
    if raw_prefixes is None:
        return GY_SCHEMA_PREFIXES
    if not isinstance(raw_prefixes, list):
        if issues is not None:
            issues.append(
                {
                    "code": "layer3_gy_family_lifecycle_schema_prefixes_bad_type",
                    "family_id": family_id,
                }
            )
        return ()
    prefixes: list[str] = []
    for raw_prefix in raw_prefixes:
        prefix = str(raw_prefix).strip()
        if not _is_bounded_family_lifecycle_schema_prefix(prefix):
            if issues is not None:
                issues.append(
                    {
                        "code": "layer3_gy_family_lifecycle_schema_prefix_unbounded",
                        "family_id": family_id,
                        "prefix": prefix,
                    }
                )
            continue
        prefixes.append(prefix)
    return tuple(dict.fromkeys(prefixes))


def _is_bounded_family_lifecycle_schema_prefix(prefix: str) -> bool:
    if not prefix or prefix.endswith(".") or ".." in prefix:
        return False
    segments = prefix.split(".")
    if len(segments) < FAMILY_LIFECYCLE_SCHEMA_PREFIX_MIN_SEGMENTS:
        return False
    if _has_task_scoped_gy_namespace(prefix):
        return True
    namespace = tuple(segments[: len(FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE)])
    if namespace != FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE:
        return False
    layer3_segment = segments[len(FAMILY_LIFECYCLE_SCHEMA_PREFIX_NAMESPACE)]
    return (
        layer3_segment.startswith(FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR)
        and layer3_segment != FAMILY_LIFECYCLE_SCHEMA_PREFIX_LAYER3_FLOOR
    )


def _has_task_scoped_gy_namespace(value: str) -> bool:
    """Recognize the existing GY producer grammar without a registry dependency."""
    segments = value.split(".")
    if segments[:3] == ["policyos", "layer3", "gy"]:
        return len(segments) >= 4 and re.fullmatch(r"[a-z][a-z0-9]*", segments[3]) is not None
    if len(segments) < 3 or segments[0] != "policyos":
        return False
    if re.fullmatch(r"gy_[a-z][a-z0-9]*", segments[1]):
        return True
    return (
        segments[1] == "policy_design_case"
        and re.fullmatch(r"gy_[a-z][a-z0-9]*", segments[2]) is not None
    )


def _validate_source_integrity(
    repo_root: Path,
    family: dict[str, Any],
    outputs: list[str],
    issues: list[dict[str, Any]],
) -> None:
    family_id = str(family.get("id") or "")
    integrity = family.get("source_integrity_sha256")
    if not isinstance(integrity, dict):
        return
    for output in outputs:
        expected = str(integrity.get(output) or "")
        if not expected:
            issues.append(
                {
                    "code": "layer3_gy_source_integrity_digest_missing",
                    "family_id": family_id,
                    "path": output,
                }
            )
            continue
        path = repo_root / output
        if not path.is_file():
            issues.append(
                {
                    "code": "layer3_gy_source_output_missing",
                    "family_id": family_id,
                    "path": output,
                }
            )
            continue
        actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            issues.append(
                {
                    "code": "layer3_gy_source_output_integrity_drift",
                    "family_id": family_id,
                    "path": output,
                    "expected": expected,
                    "actual": actual,
                }
            )


def _load_toml(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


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
